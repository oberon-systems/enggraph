"""Retrieve, expand, deduplicate and budget one question into a packet."""

from __future__ import annotations

import logging
import math
import re
from typing import Any

from enggraph.core import db, jsjson
from enggraph.mcp import commits
from enggraph.mcp.deadline import (
    Deadline,
    DeadlineHit,
    Statement,
    Stopwatch,
    bounded_queries,
    bounded_query,
)
from enggraph.mcp.knowledge import knowledge_for, ref_fields
from enggraph.mcp.links import (
    IN_NETWORK,
    LINKS_AROUND,
    ROOT_ID,
    ancestor_ids,
    linked_projects,
    links_params,
)
from enggraph.mcp.rerank import (
    TEST_PENALTY,
    TEST_WORDS,
    UNIT,
    bare_name,
    graph_enabled,
    identifiers,
    is_prose,
    is_test,
    is_vendored,
    rerank,
)
from enggraph.mcp.routes import served_at
from enggraph.mcp.search import hybrid_search, semantic_note
from enggraph.mcp.worker import read_ranges

LOG = logging.getLogger(__name__)

DEFAULT_TOKEN_BUDGET = 12000
MAX_TOKEN_BUDGET = 60000
MIN_TOKEN_BUDGET = 200
DEFAULT_SEEDS = 8
MAX_SEEDS = 25
MAX_HOPS = 2
# What one seed may pull in per round. A hub node has hundreds of edges and
# none of them are worth the whole budget.
NEIGHBOURS_PER_SEED = 40
# And what one seed may keep per tier: the packet wants a map of a module,
# not its whole index.
PER_SEED_CAP = {
    "caller": 8,
    "test": 4,
    "defines": 8,
    "callee": 8,
    "import": 3,
    "container": 2,
    "ancestor": 16,
    "linked": 3,
}
# Only the best hits cross into other projects: the tail of a search is not
# what the question is about.
LINKED_SEEDS = 3
# Importers share the caller tier but not its budget, and decay like imports.
IMPORTER_CAP = PER_SEED_CAP["import"]
MAX_ANCESTOR_DEPTH = 16
# Below this budget source text cannot fit beside a map, so `auto` picks one.
SUMMARY_BUDGET = 3000
# A summary packet spends source text on this many of its best seeds only.
SUMMARY_CHUNK_SEEDS = 2
# An estimate on purpose: the server holds no tokenizer, and a token is
# roughly four characters of text.
CHARS_PER_TOKEN = 4

DEFAULT_EXPAND = {
    "caller": 1,
    "callee": 1,
    "test": 1,
    "import": 1,
    "defines": 1,
    "linked": 1,
}

# The order tiers are spent in: what depends on this explains it better than
# what it depends on, and a test explains it better than an import.
TIER_ORDER = [
    "caller",
    "test",
    "defines",
    "callee",
    "import",
    "container",
    "ancestor",
    "linked",
]

# A broad question is answered by the map first: where a hit sits, then what
# sits beside it, and only then what calls it.
SUMMARY_TIER_ORDER = [
    "ancestor",
    "defines",
    "container",
    "caller",
    "test",
    "callee",
    "import",
    "linked",
]

# The vocabulary is open, so this set names the dependency edges that are
# known and everything else is placed by its direction alone.
IMPORT_RELATIONS = {
    "imports",
    "imports_from",
    "depends_on",
    "includes",
    "extends",
    "requires",
}

TEST_PATH = re.compile(
    r"(^|/)(tests?|spec|specs)/|(^|/)test_[^/]*\Z|[._-](test|spec)\.[^/]+\Z"
    r"|_test\.[^/]+\Z|(^|/)tests?\.rs\Z",
    re.IGNORECASE,
)
NAMES_CODE = re.compile(r"[\w-]+/[\w.-]+|\w\(\)", re.ASCII)
LINE_IN_ID = re.compile(r"@L([0-9]+)\Z")
LEADING_DOTS = re.compile(r"\A\.+")

# The next calls a packet names, after its knowledge and before its links.
MAX_FOLLOW_UPS = 3
SYMBOL_TYPES = {"function", "method", "class"}
ROUTER_TYPE = "router"

# An import ties a caller less than a call does.
IMPORT_SHARE = 0.5
CALLER_WORDS = set(
    "affect affected affects break breaks call called caller callers calls "
    "depend dependents depends impact invoke invoked invokes reference "
    "referenced references use used user users uses using".split()
)
QUERY_WORD = re.compile(r"[a-z]+")
# A question in these words is about routes: a router's do not decay with rank.
# HTTP alone may be a client's, so it counts beside a word of serving.
ROUTE_WORDS = set(
    "endpoint endpoints route router routers routes routing url urls".split()
)
HTTP_WORDS = {"http", "https"}
SERVING_WORDS = set(
    "expose exposed exposes listen listens path paths serve served serves".split()
)
# A network shared with another project answers only a question about networks.
NETWORK_WORDS = set(
    "address addresses admit admits cidr cidrs egress firewall firewalls ingress "
    "ip ips ipv4 ipv6 netmask network networks subnet subnets vlan vpc".split()
)
ADDRESS = re.compile(
    r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,}\b"
)
# The rows that lift their neighbours, whatever the limit of the call.
HITS = 10
# A symbol is the subject of the tests found once this many of them call it.
SUBJECT_SEEDS = 2

Entry = dict[str, Any]
Candidate = dict[str, Any]
Key = tuple[str, str]


def estimate_tokens(text: str) -> int:
    """Estimate what a text costs, counting characters as JavaScript does."""
    units = len(text.encode("utf-16-le")) // 2
    return -(-units // CHARS_PER_TOKEN)


def is_test_path(path: str | None) -> bool:
    """Say whether a path is a test."""
    return path is not None and bool(TEST_PATH.search(path))


def is_test_hit(hit: dict[str, Any]) -> bool:
    """Say whether a node is a test: by its path, or as its extractor marked it."""
    return bool(hit.get("test")) or is_test_path(hit.get("file_path"))


def classify(
    relation_type: str, direction: str, file_path: str | None, test: bool = False
) -> str:
    """Return which tier an edge puts a neighbour in.

    A search hit is usually a file, so what the file defines is the substance
    of the hit, and being imported is this graph's nearest thing to a caller.
    """
    if relation_type == "contains":
        return "container" if direction == "incoming" else "defines"
    if test or is_test_path(file_path):
        return "test"
    if relation_type in IMPORT_RELATIONS:
        return "caller" if direction == "incoming" else "import"
    return "caller" if direction == "incoming" else "callee"


def is_importer(relation_type: str, direction: str) -> bool:
    """Say whether an edge reached a caller only by importing the hit's file."""
    return direction == "incoming" and relation_type in IMPORT_RELATIONS


def cap_for(tier: str, seed_order: int, importer: bool = False) -> int:
    """Return what a hit at rank `seed_order` may keep in a tier.

    The bulk tiers decay with the rank: a map of the best hit's file is
    context, the same map of the eighth hit is a table of contents.
    """
    if importer:
        return max(IMPORTER_CAP - seed_order, 0)
    if tier == "defines":
        return max(PER_SEED_CAP[tier] - seed_order * 2, 0)
    if tier == "import":
        return max(PER_SEED_CAP[tier] - seed_order, 0)
    return PER_SEED_CAP[tier]


def hops_for(tier: str, expand: dict[str, int]) -> int:
    """Return how many hops a tier follows."""
    return 1 if tier in ("container", "ancestor") else expand[tier]


def resolve_detail(detail: str, query: str, token_budget: int) -> str:
    """Settle `auto`: a question naming code gets source, one in words a map."""
    if detail != "auto":
        return detail
    if token_budget < SUMMARY_BUDGET:
        return "summary"
    named = any(identifiers(query).values()) or bool(NAMES_CODE.search(query))
    return "source" if named else "summary"


def line_from_id(node_id: str) -> int | None:
    """Return the line a symbol node carries in its id (`path::Name@L70`)."""
    found = LINE_IN_ID.search(node_id)
    return None if found is None else int(found.group(1))


def shorten(node_id: str) -> str:
    """Name a seed by the tail of its id: the entry beside it has the path."""
    cut = node_id.find("::")
    path = node_id if cut == -1 else node_id[:cut]
    # A directory id ends with the slash, which its name keeps.
    slash = path.rfind("/", 0, -1)
    return (path if slash == -1 else path[slash + 1 :]) + node_id[len(path) :]


def why(tier: str, relation_type: str, seed_name: str) -> str:
    """Say why an expanded entry is in the packet."""
    what = {
        "ancestor": "holds",
        "container": "contained in",
        "defines": "defined in",
        "test": "test near",
        "caller": f"{relation_type} into",
    }.get(tier, f"{relation_type} from")
    return f"{what} {seed_name}"


ANCESTORS = """WITH RECURSIVE up AS (
       SELECT s.project, s.id AS seed_id, s.id AS node_id, 0 AS depth
         FROM UNNEST($1::text[], $2::text[]) AS s(project, id)
       UNION
       SELECT u.project, u.seed_id, e.source_id, u.depth + 1
         FROM up AS u
         JOIN edges AS e
           ON e.project = u.project AND e.target_id = u.node_id
          AND e.relation_type = 'contains'
        WHERE u.depth < $3
     )
     SELECT u.project, p.type AS project_type, u.seed_id, u.node_id,
            u.depth, n.name, n.type, n.file_path, n.summary,
            n.metadata ->> 'summary_source' AS summary_source
       FROM up AS u
       JOIN nodes AS n ON n.project = u.project AND n.id = u.node_id
       JOIN projects AS p ON p.name = u.project
      WHERE u.depth > 0 AND NOT starts_with(n.type, 'external_')
      ORDER BY u.project, u.seed_id, u.depth, u.node_id"""

# The project is carried through the CTE rather than joined on a scope: two
# members of an organization hold the same node id.
NEIGHBOURS = """WITH seed AS (
       SELECT * FROM UNNEST($1::text[], $2::text[]) AS s(project, id)
     ),
     links AS (
       SELECT e.project, e.source_id AS seed_id, e.target_id AS node_id,
              e.relation_type, 'outgoing' AS direction
         FROM edges AS e
         JOIN seed AS s ON s.project = e.project AND s.id = e.source_id
       UNION
       SELECT e.project, e.target_id AS seed_id, e.source_id AS node_id,
              e.relation_type, 'incoming' AS direction
         FROM edges AS e
         JOIN seed AS s ON s.project = e.project AND s.id = e.target_id
     ),
     joined AS (
       SELECT l.project, l.seed_id, l.node_id, l.relation_type, l.direction,
              n.name, n.type, n.file_path, n.summary,
              n.metadata ->> 'summary_source' AS summary_source,
              COALESCE((n.metadata ->> 'test') = 'true', false) AS test
         FROM links AS l
         JOIN nodes AS n
           ON n.project = l.project AND n.id = l.node_id
        WHERE NOT starts_with(n.type, 'external_')
     ),
     capped AS (
       SELECT j.*, ROW_NUMBER() OVER (
                PARTITION BY j.project, j.seed_id
                -- A described node first: a summary is what makes an entry
                -- worth its tokens, and a hub file has more children than
                -- any packet can hold.
                ORDER BY (j.summary IS NULL), j.relation_type, j.node_id
              ) AS rn
         FROM joined AS j
     )
     SELECT c.project, p.type AS project_type, c.seed_id, c.node_id,
            c.relation_type, c.direction, c.name, c.type, c.file_path,
            c.summary, c.summary_source, c.test, chunk.start_line, chunk.end_line,
            NULL::text AS chunk
       FROM capped AS c
       JOIN projects AS p ON p.name = c.project
       LEFT JOIN LATERAL (
         SELECT e.start_line, e.end_line
           FROM chunks AS e
          WHERE e.project = c.project AND e.node_id = c.node_id
            AND e.kind = 'source'
          ORDER BY e.chunk_index
          LIMIT 1
       ) AS chunk ON TRUE
      WHERE c.rn <= $3
      -- rn, not the id: the caps downstream count in this order.
      ORDER BY c.project, c.seed_id, c.rn"""


ROUTE_PATHS = """SELECT r.project, r.node_id, r.method, r.full_path, r.mounted
                  FROM UNNEST($1::text[], $2::text[]) AS s (project, id)
                  JOIN route_paths AS r
                    ON r.project = s.project AND r.node_id = s.id
                 ORDER BY r.project, r.node_id, r.full_path, r.method"""


def with_route_paths(candidates: list[Candidate], deadline: Deadline) -> None:
    """Give every route among the candidates the paths it is served at."""
    routes = {
        one["key"]: one["entry"]
        for one in candidates
        if one["entry"].get("type") == "route"
    }
    if not routes:
        return
    found: dict[Key, list[db.Row]] = {}
    for row in bounded_query(
        ROUTE_PATHS,
        [[key[0] for key in routes], [key[1] for key in routes]],
        deadline,
        "routes",
    ):
        found.setdefault((row["project"], row["node_id"]), []).append(row)
    for key, rows in found.items():
        routes[key].update(served_at(rows))


def fetch_ancestors(
    frontier: list[dict[str, str]], deadline: Deadline | None = None
) -> list[db.Row]:
    """Climb `contains` from each seed: its file, then every directory above."""
    if not frontier:
        return []
    params = [
        [seed["project"] for seed in frontier],
        [seed["id"] for seed in frontier],
        MAX_ANCESTOR_DEPTH,
    ]
    if deadline is None:
        return db.query(ANCESTORS, params)
    return bounded_query(ANCESTORS, params, deadline, "ancestors")


def with_chunks(rows: list[db.Row], deadline: Deadline | None = None) -> list[db.Row]:
    """Read each neighbour's first chunk from its tree."""
    wanted = [
        {
            "project": row["project"],
            "path": row["file_path"],
            "start": row["start_line"],
            "end": row["end_line"],
        }
        if row["file_path"] is not None
        and row["start_line"] is not None
        and row["end_line"] is not None
        else None
        for row in rows
    ]
    texts = iter(read_ranges([one for one in wanted if one is not None], deadline))
    return [
        row if one is None else {**row, "chunk": next(texts)}
        for row, one in zip(rows, wanted, strict=True)
    ]


def fetch_neighbours(
    frontier: list[dict[str, str]],
    deadline: Deadline | None = None,
    stage: str = "hop1",
) -> list[db.Row]:
    """Return what the frontier's edges reach, a described node first."""
    if not frontier:
        return []
    params = [
        [seed["project"] for seed in frontier],
        [seed["id"] for seed in frontier],
        NEIGHBOURS_PER_SEED,
    ]
    if deadline is None:
        return db.query(NEIGHBOURS, params)
    return bounded_query(NEIGHBOURS, params, deadline, stage)


def fetch_first_hop(
    frontier: list[dict[str, str]],
    near: list[dict[str, str]],
    per_node: int,
    deadline: Deadline,
) -> tuple[list[db.Row], list[db.Row]]:
    """Return the first hop and the links around the hits, in one transaction."""
    if not near:
        return fetch_neighbours(frontier, deadline, "hop1"), []
    neighbours = [
        [seed["project"] for seed in frontier],
        [seed["id"] for seed in frontier],
        NEIGHBOURS_PER_SEED,
    ]
    rows, crossing = bounded_queries(
        [
            Statement(NEIGHBOURS, neighbours, "hop1"),
            Statement(
                LINKS_AROUND, links_params(near, per_node), "crossing", "links_around"
            ),
        ],
        deadline,
    )
    return rows, crossing


def near_nodes(rows: list[db.Row]) -> dict[Key, tuple[int, int, Key]]:
    """Map each node a hit's links may start at to its hit: order, depth, key.

    A hit, its file and the directory that holds it; never the root, as a name
    it provides would bring every project that takes it.
    """
    near: dict[Key, tuple[int, int, Key]] = {}
    for order, row in enumerate(rows):
        seed = (row["project"], row["id"])
        file = row["file_path"]
        ids = [row["id"], *([] if file is None else [file])]
        ids += ancestor_ids(file or row["id"])[:1]
        kept = [one for one in dict.fromkeys(ids) if one != ROOT_ID]
        for depth, one in enumerate(kept):
            near.setdefault((row["project"], one), (order, depth, seed))
    return near


def linked_candidate(link: db.Row, seed_order: int, place: int) -> Candidate:
    """Turn a link from a hit into another project into a candidate."""
    way = "from" if link["direction"] == "outgoing" else "into"
    return {
        "key": (link["far_project"], link["far_id"]),
        "tier": "linked",
        "chunk": None,
        "seedOrder": seed_order,
        "place": place,
        "entry": {
            "project": link["far_project"],
            "project_type": link["project_type"],
            "id": link["far_id"],
            "name": link["far_name"] or link["far_id"],
            "type": link["far_type"] or "link",
            "file_path": link["far_file"],
            "start_line": line_from_id(link["far_id"]),
            "end_line": None,
            "origin": "expansion",
            "why": f"{link['relation_type']} {way} {link['near_id']}",
            "summary": link["far_summary"],
            "summary_source": link["summary_source"],
        },
    }


def seed_candidate(row: db.Row, score: float, seed_order: int) -> Candidate:
    """Turn one ranked search row into a candidate for the packet."""
    if row["lexical_rank"] is not None and row["vector_rank"] is not None:
        reason = "lexical and semantic hit"
    elif row["vector_rank"] is not None:
        reason = "semantic hit"
    else:
        reason = "lexical hit"
    return {
        "key": (row["project"], row["id"]),
        "tier": None,
        "score": score,
        "chunk": row["snippet"],
        "seedOrder": seed_order,
        "place": 0,
        "entry": {
            "project": row["project"],
            "project_type": row["project_type"],
            "id": row["id"],
            "name": row["name"],
            "type": row["type"],
            "file_path": row["file_path"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "origin": "search",
            "why": reason,
            "score": jsjson.fixed(score, 5),
            "summary": row["summary"],
            "summary_source": row.get("summary_source"),
        },
    }


def subject_candidate(link: db.Row, seed_order: int) -> Candidate:
    """Turn the symbol the tests found call into a candidate for the packet."""
    start_line = link["start_line"]
    return {
        "key": (link["project"], link["node_id"]),
        "tier": "subject",
        "chunk": None,
        "seedOrder": seed_order,
        "place": 0,
        "row": link,
        "entry": {
            "project": link["project"],
            "project_type": link["project_type"],
            "id": link["node_id"],
            "name": link["name"],
            "type": link["type"],
            "file_path": link["file_path"],
            "start_line": line_from_id(link["node_id"])
            if start_line is None
            else start_line,
            "end_line": link["end_line"],
            "origin": "expansion",
            "why": "called by the tests the search found",
            "summary": link["summary"],
            "summary_source": link.get("summary_source"),
        },
    }


def asked_about(query: str, seeds: list[Candidate]) -> tuple[str | None, set[Key]]:
    """Return the tier a question is about, and the hits that lift it.

    Words like `call` and `use` have other meanings, so only a question that
    names a symbol among the hits is about its callers. The hits in that
    symbol's file lift them.
    """
    words = set(QUERY_WORD.findall(query.lower()))
    if words & TEST_WORDS:
        return "test", {seed["key"] for seed in seeds}
    if not words & CALLER_WORDS:
        return None, set()
    named = identifiers(query)
    files = {
        (seed["key"][0], seed["entry"]["file_path"])
        for seed in seeds
        if seed["entry"]["type"] in SYMBOL_TYPES
        and bare_name(seed["entry"]["name"]) in named
    }
    if not files:
        return None, set()
    return "caller", {
        seed["key"]
        for seed in seeds
        if (seed["key"][0], seed["entry"]["file_path"]) in files
    }


def asks_routes(query: str) -> bool:
    """Say whether a question is about the routes a service serves."""
    words = set(QUERY_WORD.findall(query.lower()))
    return bool(words & ROUTE_WORDS) or bool(
        words & HTTP_WORDS and words & SERVING_WORDS
    )


def asks_networks(query: str) -> bool:
    """Say whether a question is about networks or addresses."""
    lower = query.lower()
    return bool(set(QUERY_WORD.findall(lower)) & NETWORK_WORDS) or bool(
        ADDRESS.search(lower)
    )


def tie(ties: dict[Key, dict[Key, float]], link: db.Row, tier: str) -> None:
    """Tie a neighbour to the hit its edge comes from."""
    # A test is tied to what it covers by the import alone.
    whole = tier == "test" or link["relation_type"] not in IMPORT_RELATIONS
    tied = ties.setdefault((link["project"], link["seed_id"]), {})
    node = (link["project"], link["node_id"])
    tied[node] = max(tied.get(node, 0), 1.0 if whole else IMPORT_SHARE)


def lifts(
    ties: dict[Key, dict[Key, float]], scores: dict[Key, float]
) -> dict[Key, float]:
    """Return what each neighbour gains from the hits it is tied to.

    The more neighbours a hit has, the less it passes on to each, so a hub
    lifts none of them far.
    """
    gained: dict[Key, float] = {}
    for seed, tied in ties.items():
        passed = scores[seed] / math.sqrt(len(tied))
        for key, share in tied.items():
            gained[key] = gained.get(key, 0) + passed * share
    return gained


TEST_CALLERS = """SELECT e.project, e.target_id AS node_id, n.file_path,
                         COALESCE((n.metadata ->> 'test') = 'true', false) AS test,
                         COUNT(DISTINCT e.source_id)::int AS callers
                    FROM UNNEST($1::text[], $2::text[]) AS s (project, id)
                    JOIN edges AS e
                      ON e.project = s.project AND e.target_id = s.id
                    JOIN nodes AS n
                      ON n.project = e.project AND n.id = e.source_id
                   WHERE e.relation_type <> 'contains'
                     AND e.relation_type <> ALL($3::text[])
                   GROUP BY e.project, e.target_id, n.file_path, 4"""


def key_of(row: db.Row) -> Key:
    """Return what tells a row from the rows of other projects."""
    return (row["project"], row["id"])


def tests_calling(keys: list[Key], deadline: Deadline | None = None) -> dict[Key, int]:
    """Count, per symbol, the tests anywhere in its project that call it."""
    params = [
        [project for project, _ in keys],
        [node for _, node in keys],
        sorted(IMPORT_RELATIONS),
    ]
    found = (
        db.query(TEST_CALLERS, params)
        if deadline is None
        else bounded_query(TEST_CALLERS, params, deadline, "links")
    )
    counts: dict[Key, int] = {}
    for row in found:
        if is_test_hit(row):
            key = (row["project"], row["node_id"])
            counts[key] = counts.get(key, 0) + row["callers"]
    return counts


def evidence(one: dict[str, Any]) -> float:
    """Return a test seed's score without the penalty that ranks it below code.

    The penalty is for a test as an answer; as a witness to its subject it
    counts whole.
    """
    path = one["row"]["file_path"]
    penalised = (
        path is not None
        and not is_vendored(path)
        and (is_test(path) or bool(one["row"].get("test")))
    )
    return one["score"] - (TEST_PENALTY * UNIT if penalised else 0.0)


def subject_gains(
    seeds: list[dict[str, Any]], links: list[db.Row], deadline: Deadline | None
) -> dict[Key, float]:
    """Return what each symbol two or more of the test seeds call gains.

    A share of its tests the search found: two of three name the subject, two of
    a hundred share a fixture.
    """
    called: dict[Key, set[str]] = {}
    for link in links:
        tier = classify(
            link["relation_type"],
            link["direction"],
            link["file_path"],
            bool(link.get("test")),
        )
        if tier == "callee":
            called.setdefault((link["project"], link["node_id"]), set()).add(
                link["seed_id"]
            )
    shared = {key: by for key, by in called.items() if len(by) >= SUBJECT_SEEDS}
    if not shared:
        return {}
    ties: dict[Key, dict[Key, float]] = {}
    for key, by in shared.items():
        for seed in by:
            ties.setdefault((key[0], seed), {})[key] = 1.0
    gained = lifts(ties, {key_of(one["row"]): evidence(one) for one in seeds})
    tested = tests_calling(list(shared), deadline)
    return {
        key: gain
        * math.sqrt(len(shared[key]) / max(tested.get(key, 0), len(shared[key])))
        for key, gain in gained.items()
    }


def subject_seeds(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the tests among the reranked rows that witness what they call.

    A test the vector half ranked high counts even when the reranker put it
    lower: its name says what the code does in the words a question uses.
    """
    return [
        one
        for place, one in enumerate(items)
        if (place < HITS or (one["row"]["vector_rank"] or HITS + 1) <= HITS)
        and one["row"]["type"] in SYMBOL_TYPES
        and is_test_hit(one["row"])
    ]


def subject_lift(
    seeds: list[dict[str, Any]], deadline: Deadline | None
) -> tuple[list[db.Row], dict[Key, float]]:
    """Return the edges of the test seeds, and what their subject gains."""
    links = fetch_neighbours(
        [{"project": one["row"]["project"], "id": one["row"]["id"]} for one in seeds],
        deadline,
        "links",
    )
    return links, subject_gains(seeds, links, deadline)


def joined(
    seeds: list[Candidate], expanded: list[Candidate], gained: dict[Key, float]
) -> list[Candidate]:
    """Put the hits, and the neighbours that outrank one of them, in one order.

    Projects stay interleaved, as the search put them.
    """
    total = {seed["key"]: seed["score"] + gained.get(seed["key"], 0) for seed in seeds}
    least: dict[str, float] = {}
    for (project, _), score in total.items():
        least[project] = min(score, least.get(project, math.inf))
    rivals = [
        one
        for one in expanded
        if gained.get(one["key"], 0) > least.get(one["key"][0], math.inf)
    ]
    total.update({one["key"]: gained[one["key"]] for one in rivals})
    ranked = sorted([*seeds, *rivals], key=lambda one: -total[one["key"]])
    seen: dict[str, int] = {}
    placed = []
    for one in ranked:
        project = one["key"][0]
        seen[project] = seen.get(project, 0) + 1
        placed.append((seen[project], one))
    placed.sort(key=lambda pair: pair[0])
    return [one for _, one in placed]


def overlaps(kept: list[Entry], entry: Entry) -> bool:
    """Say whether an entry's lines are already covered by a kept entry."""
    start = entry["start_line"]
    end = entry["end_line"]
    if entry["file_path"] is None or start is None or end is None:
        return False
    for other in kept:
        if (
            other.get("project") != entry.get("project")
            or other["file_path"] != entry["file_path"]
            or other["start_line"] is None
            or other["end_line"] is None
        ):
            continue
        if other["start_line"] <= end and start <= other["end_line"]:
            return True
    return False


def cost(entry: Entry) -> int:
    """Return what an entry costs in the packet."""
    return estimate_tokens(jsjson.dumps(entry))


def assemble(
    seeds: list[Candidate],
    expanded: list[Candidate],
    budget: int,
    include_chunks: bool,
    tier_order: list[str] | None = None,
    upgrade_chunks: bool = True,
    gained: dict[Key, float] | None = None,
) -> dict[str, Any]:
    """Fill the budget: the search hits first, then the tiers in order.

    An expanded node brings its summary; its chunk is an upgrade spent only
    once everything that fits has been placed. A neighbour that `gained` more
    than a hit scores comes before it.
    """
    entries: list[Entry] = []
    upgradable: list[Candidate] = []
    used = 0
    truncated = False
    first = joined(seeds, expanded, gained) if gained else seeds
    hits = [seed["entry"] for seed in seeds]
    lifted = {one["key"] for one in first if one["tier"] is not None}

    def add(candidate: Candidate) -> None:
        nonlocal used, truncated
        if overlaps(entries, candidate["entry"]) or (
            lifted and overlaps(hits, candidate["entry"])
        ):
            return
        price = cost(candidate["entry"])
        if used + price > budget:
            truncated = True
            return
        used += price
        entries.append(candidate["entry"])
        if include_chunks and upgrade_chunks and candidate["chunk"] is not None:
            upgradable.append(candidate)

    for candidate in first:
        if candidate["tier"] is not None:
            add(candidate)
            continue
        entry = dict(candidate["entry"])
        if include_chunks and candidate["chunk"] is not None:
            entry["chunk"] = candidate["chunk"]
        price = cost(entry)
        if used + price > budget:
            # The reference alone is worth keeping when the text is not.
            bare = dict(candidate["entry"])
            truncated = True
            if used + cost(bare) > budget:
                continue
            used += cost(bare)
            entries.append(bare)
            continue
        used += price
        entries.append(entry)

    for tier in tier_order or TIER_ORDER:
        in_tier = sorted(
            (candidate for candidate in expanded if candidate["tier"] == tier),
            key=lambda one: (one["place"], one["seedOrder"], one["entry"]["id"]),
        )
        for candidate in in_tier:
            if candidate["key"] not in lifted:
                add(candidate)

    for candidate in upgradable:
        entry = next(
            (
                kept
                for kept in entries
                if kept["id"] == candidate["entry"]["id"]
                and kept.get("project") == candidate["entry"].get("project")
            ),
            None,
        )
        if entry is None or candidate["chunk"] is None:
            continue
        price = estimate_tokens(candidate["chunk"])
        if used + price > budget:
            truncated = True
            break
        used += price
        entry["chunk"] = candidate["chunk"]

    return {"entries": entries, "used": used, "truncated": truncated}


def build_context(
    query: str,
    named: str | None,
    kind: str | None,
    seeds: int,
    token_budget: int,
    expand: dict[str, int],
    include_chunks: bool,
    rerank_enabled: bool,
    detail: str = "auto",
    deadline: Deadline | None = None,
    watch: Stopwatch | None = None,
) -> dict[str, Any]:
    """Retrieve, expand, deduplicate and budget one question into a packet.

    Deterministic end to end: the reranked order decides the seeds, the tier
    order decides the expansion, and nothing is sampled anywhere. Past the
    deadline the stages left are skipped, and the packet says where it was cut.
    A `watch` given by the caller is the one the stages are lapped on.
    """
    watch = watch if watch is not None else Stopwatch()
    deadline = deadline or Deadline()
    detail = resolve_detail(detail, query, token_budget)
    try:
        found = hybrid_search(
            named,
            kind,
            query,
            seeds,
            detail == "summary",
            watch=watch,
            deadline=deadline,
        )
    except DeadlineHit as hit:
        watch.lap("sql")
        return cut_packet(
            query, named, kind, detail, token_budget, deadline, hit.stage, watch
        )
    cut_at: str | None = "snippets" if deadline.expired() else None
    items = rerank(found["rows"], query, len(found["rows"]), rerank_enabled)
    ranked = items[:seeds]
    watch.lap("rerank")
    seed_list: list[Candidate] = []
    for index, item in enumerate(ranked):
        seed = seed_candidate(item["row"], item["score"], index)
        # The summary is in the entry already, and a map keeps source for its best.
        if item["row"].get("matched") == "summary" or (
            detail == "summary" and index >= SUMMARY_CHUNK_SEEDS
        ):
            seed["chunk"] = None
        seed_list.append(seed)

    taken = {seed["key"] for seed in seed_list}
    expanded: list[Candidate] = []
    relationships: list[dict[str, Any]] = []
    # Which seed a node was reached from, and how much that seed has already
    # spent on the tier: what keeps one hub file from filling the packet.
    order = {seed["key"]: at for at, seed in enumerate(seed_list)}
    # A heading in a code project is a pointer into a document: the document,
    # its other headings and the folders above say nothing about the code.
    prose = {
        (item["row"]["project"], item["row"]["id"])
        for item in ranked
        if is_prose(item["row"])
    }
    tier_spend: dict[tuple[str, str, str], int] = {}
    frontier = [
        {"project": item["row"]["project"], "id": item["row"]["id"]} for item in ranked
    ]
    reached: dict[tuple[str, str], str] = {}
    # A router stands between a file and its routes: it is passed through.
    routers: set[Key] = set()
    routes_asked = asks_routes(query)
    chunk_reads = 0
    asked, sources = (
        asked_about(query, seed_list) if graph_enabled() else (None, set[Key]())
    )
    ties: dict[Key, dict[Key, float]] = {}

    near: dict[Key, tuple[int, int, Key]] = {}
    if expand.get("linked", 0) > 0:
        best = [item["row"] for item in ranked[:LINKED_SEEDS]]
        linked = linked_projects() if best else frozenset()
        near = near_nodes([row for row in best if row["project"] in linked])
    crossing: list[db.Row] = []

    hop = 1
    while hop <= MAX_HOPS and frontier and cut_at is None:
        try:
            if hop == 1:
                rows, crossing = fetch_first_hop(
                    frontier,
                    [{"project": key[0], "id": key[1]} for key in near],
                    PER_SEED_CAP["linked"],
                    deadline,
                )
            else:
                rows = fetch_neighbours(frontier, deadline, f"hop{hop}")
        except DeadlineHit as hit:
            watch.lap(f"hop{hop}")
            cut_at = hit.stage
            break
        watch.lap(f"hop{hop}")
        kept: list[db.Row] = []
        following: list[dict[str, str]] = []
        for row in rows:
            tier = classify(
                row["relation_type"],
                row["direction"],
                row["file_path"],
                bool(row.get("test")),
            )
            # A source packet leaves directories out; a summary one takes them
            # through the ancestor tier, which it spends first.
            if tier == "container" and row["type"] == "directory":
                continue
            seed_key = (row["project"], row["seed_id"])
            if tier == "container" and seed_key in prose:
                continue
            if tier == "defines" and is_prose(row):
                continue
            if hop == 1 and tier == asked and seed_key in sources:
                tie(ties, row, tier)
            # A second hop stays in the tier that reached it: the caller of a
            # caller is still what calls this code, an import of a caller is not.
            if hop > 1 and reached.get(seed_key) != tier:
                continue
            through = tier == "defines" and seed_key in routers
            if hop > hops_for(tier, expand) and not through:
                continue
            importer = tier == "caller" and is_importer(
                row["relation_type"], row["direction"]
            )
            routed = (
                routes_asked
                and tier == "defines"
                and (through or row["type"] == ROUTER_TYPE)
            )
            group = (
                *seed_key,
                "importer" if importer else ROUTER_TYPE if routed else tier,
            )
            place = tier_spend.get(group, 0)
            seed_order = order.get(seed_key, len(seed_list))
            cap = PER_SEED_CAP[tier] if routed else cap_for(tier, seed_order, importer)
            if place >= cap:
                continue
            relationships.append(
                {
                    "project": row["project"],
                    "from": row["seed_id"],
                    "relation": row["relation_type"],
                    "to": row["node_id"],
                    "direction": row["direction"],
                }
            )
            key = (row["project"], row["node_id"])
            if key in taken:
                continue
            taken.add(key)
            reached[key] = tier
            tier_spend[group] = place + 1
            order[key] = seed_order
            start_line = row["start_line"]
            if start_line is None:
                start_line = line_from_id(row["node_id"])
            reason = why(tier, row["relation_type"], shorten(row["seed_id"]))
            kept.append(row)
            expanded.append(
                {
                    "key": key,
                    "tier": tier,
                    "chunk": row["chunk"],
                    "seedOrder": seed_order,
                    "place": place,
                    "entry": {
                        "project": row["project"],
                        "project_type": row["project_type"],
                        "id": row["node_id"],
                        "name": row["name"],
                        "type": row["type"],
                        "file_path": row["file_path"],
                        "start_line": start_line,
                        "end_line": row["end_line"],
                        "origin": "expansion",
                        "why": ("indirect " if hop > 1 else "") + reason,
                        "summary": row["summary"],
                        "summary_source": row.get("summary_source"),
                    },
                }
            )
            if tier == "defines" and row["type"] == ROUTER_TYPE:
                routers.add(key)
            if hop < hops_for(tier, expand) or key in routers:
                following.append({"project": row["project"], "id": row["node_id"]})
        if include_chunks and kept:
            # Only what the caps let through is read from the trees.
            held = expanded[len(expanded) - len(kept) :]
            for candidate, row in zip(held, with_chunks(kept, deadline), strict=True):
                candidate["chunk"] = row["chunk"]
            chunk_reads += len(kept)
            if deadline.expired():
                cut_at = f"chunks{hop}"
        watch.lap(f"chunks{hop}")
        frontier = following
        hop += 1

    if detail == "summary" and cut_at is None:
        try:
            ancestors = fetch_ancestors(
                [
                    {"project": item["row"]["project"], "id": item["row"]["id"]}
                    for item in ranked
                    if (item["row"]["project"], item["row"]["id"]) not in prose
                ],
                deadline,
            )
        except DeadlineHit as hit:
            cut_at = hit.stage
            ancestors = []
        for row in ancestors:
            key = (row["project"], row["node_id"])
            if key in taken:
                continue
            taken.add(key)
            expanded.append(
                {
                    "key": key,
                    "tier": "ancestor",
                    "chunk": None,
                    "seedOrder": order.get((row["project"], row["seed_id"]), 0),
                    "place": row["depth"],
                    "entry": {
                        "project": row["project"],
                        "project_type": row["project_type"],
                        "id": row["node_id"],
                        "name": row["name"],
                        "type": row["type"],
                        "file_path": row["file_path"],
                        "start_line": line_from_id(row["node_id"]),
                        "end_line": None,
                        "origin": "expansion",
                        "why": why("ancestor", "contains", shorten(row["seed_id"])),
                        "summary": row["summary"],
                        "summary_source": row.get("summary_source"),
                    },
                }
            )
        watch.lap("ancestors")

    if crossing and not asks_networks(query):
        crossing = [one for one in crossing if one["relation_type"] != IN_NETWORK]
    if crossing:
        cap = PER_SEED_CAP["linked"]
        crossing.sort(key=lambda one: near[(one["near_project"], one["near_id"])][:2])
        for link in crossing:
            seed_order, _, seed_key = near[(link["near_project"], link["near_id"])]
            group = (*seed_key, "linked")
            place = tier_spend.get(group, 0)
            key = (link["far_project"], link["far_id"])
            if place >= cap or key in taken:
                continue
            taken.add(key)
            tier_spend[group] = place + 1
            expanded.append(linked_candidate(link, seed_order, place))
            relationships.append(
                {
                    "project": link["near_project"],
                    "from": link["near_id"],
                    "relation": link["relation_type"],
                    "to": link["far_id"],
                    "to_project": link["far_project"],
                    "direction": link["direction"],
                }
            )

    if cut_at is None:
        try:
            with_route_paths([*seed_list, *expanded], deadline)
        except DeadlineHit as hit:
            cut_at = hit.stage
        watch.lap("routes")

    scores = {seed["key"]: seed["score"] for seed in seed_list}
    gained = lifts(ties, scores)
    witnesses = (
        subject_seeds(items)
        if asked is None and rerank_enabled and graph_enabled() and cut_at is None
        else []
    )
    if len(witnesses) >= SUBJECT_SEEDS:
        try:
            links, subject = subject_lift(witnesses, deadline)
        except DeadlineHit as hit:
            cut_at = hit.stage
            links, subject = [], {}
        gained.update(subject)
        fresh: dict[Key, Candidate] = {}
        for link in links:
            key = (link["project"], link["node_id"])
            if key in subject and key not in taken:
                fresh[key] = subject_candidate(link, len(seed_list))
        rivals = [
            one
            for one in joined(seed_list, list(fresh.values()), gained)
            if one["tier"] == "subject"
        ]
        if include_chunks and detail == "source" and rivals:
            read = with_chunks([one["row"] for one in rivals], deadline)
            for one, row in zip(rivals, read, strict=True):
                one["chunk"] = row["chunk"]
        for one in rivals:
            taken.add(one["key"])
            expanded.append(one)
        watch.lap("links")

    # Before the budget is spent, so a commit is paid for like the rest.
    known = (
        {}
        if deadline.expired()
        else commits.look(one["key"] for one in [*seed_list, *expanded])
    )
    for one in [*seed_list, *expanded]:
        commit = commits.shown(known, one["key"])
        if commit is not None:
            one["entry"]["commit"] = commit

    # A slice of the budget is held back for the links: a packet of entries
    # that never says how they connect is half an answer.
    reserve = token_budget // 8
    packed = assemble(
        seed_list,
        expanded,
        max(token_budget - reserve, 0),
        include_chunks,
        SUMMARY_TIER_ORDER if detail == "summary" else TIER_ORDER,
        detail == "source",
        gained,
    )
    entries: list[Entry] = packed["entries"]
    commits.owe(known, [(entry["project"], entry["id"]) for entry in entries])
    watch.lap("assemble")

    # What was written about the hits is spent first from the held-back slice:
    # a decision about the code outranks how two of its entries connect.
    spent: int = packed["used"]
    links_cut = False
    knowledge: list[dict[str, Any]] = []
    # Both keep the order of the search, whatever the graph moved.
    found_entries = [entry for entry in entries if entry["origin"] == "search"]
    if gained:
        found_entries.sort(key=lambda one: order[(one["project"], one["id"])])
    hits = [
        {"project": entry["project"], "node_id": entry["id"]}
        for entry in found_entries
        if entry.get("project")
    ]
    if cut_at is None and deadline.expired():
        cut_at = "knowledge"
    for record in [] if deadline.expired() else knowledge_for(hits):
        item = {
            "record": record["record_id"],
            "type": record["record_type"],
            "title": record["title"],
            "summary": record["summary"],
            "status": record["status"],
            "project": record["project"],
            "attached_to": record["node_id"],
            "for": record["via"],
            **ref_fields(record),
        }
        price = estimate_tokens(jsjson.dumps(item))
        if spent + price > token_budget:
            links_cut = True
            break
        spent += price
        knowledge.append(item)
    watch.lap("knowledge")

    follow_up: list[dict[str, Any]] = []
    for call in follow_ups(
        query,
        named,
        kind,
        detail,
        token_budget,
        found_entries,
        packed["truncated"],
        cut_at,
    ):
        price = estimate_tokens(jsjson.dumps(call))
        if spent + price > token_budget:
            links_cut = True
            break
        spent += price
        follow_up.append(call)

    # A relation to something the budget left out explains nothing, so the
    # links are cut to the entries that survived, and then to what is left.
    kept = {(entry.get("project") or "", entry["id"]) for entry in entries}
    links: list[dict[str, Any]] = []
    by_weight = [
        *[link for link in relationships if link["relation"] != "contains"],
        *[link for link in relationships if link["relation"] == "contains"],
    ]
    for link in by_weight:
        scope = link.get("project") or ""
        far = link.get("to_project", scope)
        if (scope, link["from"]) not in kept or (far, link["to"]) not in kept:
            continue
        price = estimate_tokens(jsjson.dumps(link))
        if spent + price > token_budget:
            links_cut = True
            break
        spent += price
        links.append(link)

    # The project columns are noise when every row carries the same two values.
    projects = sorted(
        name
        for name in dict.fromkeys(entry.get("project") or "" for entry in entries)
        if name != ""
    )
    if named is not None and len(projects) <= 1:
        for entry in entries:
            entry.pop("project", None)
            entry.pop("project_type", None)
        for link in links:
            link.pop("project", None)

    notes: list[str] = []
    if detail == "summary":
        notes.append(
            "Summary packet: the entries are where the hits sit and what they "
            "hold, with source for the best hits only. Ask with "
            'detail: "source" for the code, or drill down with get_overview.'
        )
    semantic = semantic_note(found)
    if semantic is not None:
        notes.append(semantic)
    if not entries:
        notes.append(
            "Nothing matched: no node of this scope answered the query. Ask it in "
            'other words, widen the scope with project: "*", or check that '
            "the project has been indexed."
        )
    elif (
        include_chunks
        and detail == "source"
        and cut_at is None
        and all("chunk" not in entry for entry in entries)
    ):
        notes.append(
            "No source text in this packet: either the projects it reached hold "
            "no chunks yet - switch embedding on for them in the dashboard "
            "settings - or the worker API that reads the trees did not "
            "answer, so the entries are references and summaries."
        )
    truncated = bool(packed["truncated"]) or links_cut
    if truncated:
        notes.append(
            "Budget spent: entries or relations were left out. Raise "
            "token_budget, narrow the query, or switch a tier off through expand."
        )
    if cut_at is not None:
        notes.append(deadline.note(cut_at, "the packet holds what was ready"))

    watch.lap("rest")
    LOG.info(
        "get_context scope=%s detail=%s total=%dms %s seeds=%d candidates=%d "
        "chunk_reads=%d entries=%d cut_at=%s",
        named or f"type:{kind or '*'}",
        detail,
        watch.total(),
        watch.line(),
        len(seed_list),
        len(expanded),
        chunk_reads,
        len(entries),
        cut_at or "-",
    )

    packet: dict[str, Any] = {
        "query": query,
        "detail": detail,
        "projects": projects,
        "budget": {"limit": token_budget, "used": spent, "truncated": truncated},
        "entries": entries,
        "knowledge": knowledge,
    }
    if follow_up:
        packet["follow_up"] = follow_up
    packet["relationships"] = links
    packet["notes"] = notes
    if cut_at is not None:
        packet["partial"] = True
        packet["cut_at"] = cut_at
    return packet


def cut_packet(
    query: str,
    named: str | None,
    kind: str | None,
    detail: str,
    token_budget: int,
    deadline: Deadline,
    stage: str,
    watch: Stopwatch,
) -> dict[str, Any]:
    """Answer a call whose search ran out of time with an empty packet."""
    LOG.info("get_context total=%dms %s cut_at=%s", watch.total(), watch.line(), stage)
    retry = follow_ups(query, named, kind, detail, token_budget, [], False, stage)
    price = estimate_tokens(jsjson.dumps(retry))
    packet: dict[str, Any] = {
        "query": query,
        "detail": detail,
        "projects": [],
        "budget": {
            "limit": token_budget,
            "used": price if price <= token_budget else 0,
            "truncated": False,
        },
        "entries": [],
        "knowledge": [],
    }
    if price <= token_budget:
        packet["follow_up"] = retry
    packet["relationships"] = []
    packet["notes"] = [deadline.note(stage, "no search answered in time")]
    packet["partial"] = True
    packet["cut_at"] = stage
    return packet


def scope_arguments(named: str | None, kind: str | None) -> dict[str, str]:
    """Name the scope of this call the way the tools take it."""
    if named is not None:
        return {"project": named}
    if kind is not None:
        return {"project_type": kind}
    return {"project": "*"}


def project_of(entry: Entry, scope: dict[str, str]) -> dict[str, str]:
    """Name the one project an entry is in, for a tool that reads one."""
    if entry.get("project"):
        return {"project": entry["project"]}
    if scope.get("project", "*") != "*":
        return {"project": scope["project"]}
    return {}


def directory_of(entry: Entry) -> str | None:
    """Return the directory node that holds an entry, the root as "./"."""
    if entry["type"] == "directory":
        return str(entry["id"])
    path = entry.get("file_path")
    if not path:
        return None
    parent = str(path).rpartition("/")[0]
    return f"{parent}/" if parent else "./"


def follow_ups(
    query: str,
    named: str | None,
    kind: str | None,
    detail: str,
    token_budget: int,
    entries: list[Entry],
    truncated: bool,
    cut_at: str | None,
) -> list[dict[str, Any]]:
    """Name the calls that carry on from a packet, most needed first.

    A cut packet is asked again first; then the best symbol hit, the
    directory of a summary packet's best hit, and a larger budget.
    """
    scope = scope_arguments(named, kind)
    calls: list[dict[str, Any]] = []
    if cut_at is not None:
        again: dict[str, Any] = {
            "query": query,
            **scope,
            "detail": detail,
            "token_budget": token_budget,
        }
        if cut_at.startswith(("hop", "chunks")):
            again["include_chunks"] = False
        calls.append(
            {
                "tool": "get_context",
                "arguments": again,
                "why": f"cut at {cut_at}: the same question again, as the reads "
                "already done are usually cached by then",
            }
        )
    hits = [entry for entry in entries if entry["origin"] == "search"]
    symbol = next(
        (
            entry
            for entry in hits
            if entry["type"] in SYMBOL_TYPES and entry.get("file_path")
        ),
        None,
    )
    if symbol is not None:
        name = LEADING_DOTS.sub("", str(symbol["name"])).removesuffix("()")
        where = {
            "symbol": name,
            "file_path": symbol["file_path"],
            **project_of(symbol, scope),
        }
        if symbol["type"] != "class":
            calls.append(
                {
                    "tool": "find_callers",
                    "arguments": where,
                    "why": f"who calls {name}, the best symbol hit",
                }
            )
        calls.append(
            {
                "tool": "impact_analysis",
                "arguments": dict(where),
                "why": f"what a change to {name} reaches",
            }
        )
    if detail == "summary" and hits:
        path = directory_of(hits[0])
        if path is not None:
            calls.append(
                {
                    "tool": "get_overview",
                    "arguments": {"path": path, **project_of(hits[0], scope)},
                    "why": f"what {path} holds, a level at a time",
                }
            )
        calls.append(
            {
                "tool": "get_context",
                "arguments": {"query": query, **scope, "detail": "source"},
                "why": "the code itself rather than the summaries",
            }
        )
    if truncated and cut_at is None and token_budget < MAX_TOKEN_BUDGET:
        calls.append(
            {
                "tool": "get_context",
                "arguments": {
                    "query": query,
                    **scope,
                    "detail": detail,
                    "token_budget": min(token_budget * 2, MAX_TOKEN_BUDGET),
                },
                "why": "the budget left entries out",
            }
        )
    return calls[:MAX_FOLLOW_UPS]

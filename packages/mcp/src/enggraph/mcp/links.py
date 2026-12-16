"""Links between projects: names one provides and another takes."""

from __future__ import annotations

import ipaddress
import re
import threading
import time
from typing import Any

from enggraph.core import db
from enggraph.mcp.caller import held_list, held_projects
from enggraph.mcp.tools import REFS_PROJECT

DEFAULT_LINK_DEPTH = 1
MAX_LINK_DEPTH = 3
SAMPLES_PER_EDGE = 5
NAMES_PER_KIND = 10
MAX_EDGES = 200
MAX_ROWS = 200
ROOT_ID = "./"

LINK_KINDS = [
    "image",
    "role",
    "npm",
    "composer",
    "pypi",
    "go",
    "cargo",
    "cmake",
    "vcpkg",
    "deploy-role",
    "deploy-module",
    "host",
    "tfmodule",
    "package",
    "bucket",
    "metric",
]
LINK_DIRECTIONS = ["both", "outgoing", "incoming"]
NETWORK_KIND = "network"
IN_NETWORK = "in_network"
FOUND_KINDS = [*LINK_KINDS, NETWORK_KIND]

IMAGE_REGISTRY_DEFAULTS = ["docker.io/", "library/"]
PEP508_NAME = re.compile(r"\A\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
SOURCE_GETTER = re.compile(r"\A[a-z0-9]+::")
SOURCE_SCHEME = re.compile(r"\A[a-z0-9+]+://")
SOURCE_USER = re.compile(r"\A[^@/]+@")
NAME_LENGTH = 255
TRAILING_SLASHES = re.compile(r"/+\Z")


def normalize_name(kind: str, raw: str) -> str:
    """Return the name two projects are matched on; the indexer's rule, in step."""
    name = raw.strip()
    if name == "" or "$" in name:
        return ""
    if kind == "image":
        name = name.split("@", 1)[0]
        slash = name.rfind("/")
        head = "" if slash < 0 else name[:slash]
        last = name[slash + 1 :].split(":", 1)[0]
        name = last if head == "" else f"{head}/{last}"
        for prefix in IMAGE_REGISTRY_DEFAULTS:
            name = name.removeprefix(prefix)
    elif kind == "pypi":
        match = PEP508_NAME.match(name)
        name = "" if match is None else re.sub(r"[-_.]+", "-", match.group(1)).lower()
    elif kind == "role":
        name = TRAILING_SLASHES.sub("", name).split("/")[-1]
    elif kind == "host":
        name = re.sub(r"\.+\Z", "", name).lower()
    elif kind == "tfmodule":
        name = module_source(name)
    elif kind in ("bucket", "metric"):
        name = name.lower()
    elif kind == "package" and "%" in name:
        return ""
    return name[:NAME_LENGTH]


def module_source(raw: str) -> str:
    """Return a remote module source without getter, scheme, user or ref."""
    name = SOURCE_GETTER.sub("", raw.lower()).split("?", 1)[0]
    name = SOURCE_USER.sub("", SOURCE_SCHEME.sub("", name))
    colon = name.find(":")
    if colon >= 0:
        host = name[:colon]
        rest = name[colon + 1 :]
        # git@example.com:alpha/infra.git is example.com/alpha/infra.
        if "/" not in host and not re.match(r"[0-9]", rest):
            name = f"{host}/{rest}"
    name = re.sub(r"\.git\Z", "", name.replace(".git//", "//"))
    return TRAILING_SLASHES.sub("", name)


def network_holders(rows: str) -> str:
    """Return, for the network_names rows given, who holds the narrowest network.

    A network only listed, as a firewall or bogon list does, links nothing.
    Each row meets the narrowest network of another project containing it, one
    line per project holding that network, counted so a caller can tell a
    single holder, a single declarer, or several of either.
    """
    return f"""WITH nearest AS (
       SELECT DISTINCT ON (r.project, r.cidr, r.source_id)
              r.project, r.cidr, r.source_id, n.cidr AS network
         FROM {rows} AS r
         JOIN network_names AS n
           ON n.cidr >>= r.cidr AND n.project <> r.project AND n.role <> 'lists'
        WHERE r.role <> 'lists'
        ORDER BY r.project, r.cidr, r.source_id, masklen(n.cidr) DESC
     ),
     holders AS (
       SELECT b.project, b.cidr, b.source_id, b.network,
              n.project AS target_project,
              coalesce(min(n.source_id) FILTER (WHERE n.role = 'declares'),
                       min(n.source_id)) AS target_id,
              bool_or(n.role = 'declares') AS declares
         FROM nearest AS b
         JOIN network_names AS n
           ON n.cidr = b.network AND n.project <> b.project AND n.role <> 'lists'
        GROUP BY b.project, b.cidr, b.source_id, b.network, n.project
     )
     SELECT h.*,
            CASE WHEN masklen(h.cidr) = CASE family(h.cidr) WHEN 4 THEN 32
                                                              ELSE 128 END
                 THEN host(h.cidr) ELSE text(h.cidr) END AS name,
            count(*) OVER held AS holding,
            count(*) FILTER (WHERE h.declares) OVER held AS declaring
       FROM holders AS h
     WINDOW held AS (PARTITION BY h.project, h.cidr, h.source_id)"""


def network_links(rows: str = "network_names") -> str:
    """Return the links of the rows given, shaped as the rows of project_links."""
    return f"""(SELECT c.project AS source_project, c.source_id,
            c.target_project, c.target_id,
            '{IN_NETWORK}'::VARCHAR AS relation_type,
            '{NETWORK_KIND}'::VARCHAR AS kind, c.name::VARCHAR AS name,
            'matched' AS origin, text(c.network) AS note
       FROM ({network_holders(rows)}) AS c
      WHERE c.holding = 1 OR (c.declaring = 1 AND c.declares))"""


# Every link between projects: the names one provides and another takes, the
# relations declared by hand, and the networks they share.
ALL_LINKS = f"""(SELECT * FROM project_links
     UNION ALL
     SELECT * FROM {network_links()} AS w)"""


def ancestor_ids(node_id: str) -> list[str]:
    """Return every directory above a node, nearest first, up to the root."""
    path = TRAILING_SLASHES.sub("", node_id.split("::", 1)[0])
    parts = [part for part in path.split("/") if part not in ("", ".")]
    ancestors = [f"{'/'.join(parts[:end])}/" for end in range(len(parts) - 1, 0, -1)]
    if node_id != ROOT_ID:
        ancestors.append(ROOT_ID)
    return ancestors


def edges_along_walk(
    edges: list[db.Row], hops: dict[str, int], direction: str
) -> list[db.Row]:
    """Keep the edges one step apart in the walk, the way it went."""
    kept = []
    for edge in edges:
        start = hops.get(edge["from"])
        end = hops.get(edge["to"])
        if start is None or end is None:
            continue
        # Two starts are two members of one organization: their link is inside it.
        if start == 0 and end == 0:
            near = True
        elif direction == "outgoing":
            near = end == start + 1
        elif direction == "incoming":
            near = start == end + 1
        else:
            near = abs(start - end) == 1
        if near:
            kept.append(edge)
    return kept


def project_links(
    projects: list[str],
    direction: str,
    depth: int,
    relation: str | None,
    node_id: str | None,
) -> dict[str, Any]:
    """Return the projects around the ones named, and the links between them."""
    depth = depth if node_id is None else 1
    # A project the caller may not read ends the walk: it is named, not entered.
    held = held_list()
    reach = db.query(
        f"""WITH RECURSIVE pairs AS (
       SELECT DISTINCT l.source_project, l.target_project
         FROM {ALL_LINKS} AS l
        WHERE ($3::text IS NULL OR l.relation_type = $3)
          AND ($4::text IS NULL
               OR (l.source_project = ANY ($1::text[]) AND l.source_id = $4)
               OR (l.target_project = ANY ($1::text[]) AND l.target_id = $4))
     ), walk (project, hop) AS (
       SELECT start, 0 FROM unnest($1::text[]) AS start
       UNION
       SELECT CASE WHEN p.source_project = w.project
                   THEN p.target_project ELSE p.source_project END,
              w.hop + 1
         FROM walk AS w
         JOIN pairs AS p
           ON ($2 <> 'incoming' AND p.source_project = w.project)
           OR ($2 <> 'outgoing' AND p.target_project = w.project)
        WHERE w.hop < $5
          AND ($6::text[] IS NULL OR w.project = ANY ($6::text[]))
     )
     SELECT project, min(hop)::int AS hop FROM walk GROUP BY project""",
        [projects, direction, relation, node_id, depth, held],
    )
    hops = {row["project"]: row["hop"] for row in reach}
    reached = list(hops)

    grouped = db.query(
        f"""SELECT l.source_project AS "from", l.target_project AS "to",
            l.relation_type AS relation, l.kind, l.origin,
            count(*)::int AS count,
            (array_agg(json_build_object('source_id', l.source_id,
                                         'target_id', l.target_id,
                                         'name', l.name)
                       ORDER BY l.source_id, l.target_id))[1:$4] AS samples
       FROM {ALL_LINKS} AS l
      WHERE l.source_project = ANY ($1::text[])
        AND l.target_project = ANY ($1::text[])
        AND ($2::text IS NULL OR l.relation_type = $2)
        AND ($3::text IS NULL
             OR (l.source_project = ANY ($5::text[]) AND l.source_id = $3)
             OR (l.target_project = ANY ($5::text[]) AND l.target_id = $3))
        AND ($7::text[] IS NULL
             OR l.source_project = ANY ($7::text[])
             OR l.target_project = ANY ($7::text[]))
      GROUP BY l.source_project, l.target_project, l.relation_type, l.kind,
               l.origin
      ORDER BY l.source_project, l.target_project, l.relation_type, l.kind
      LIMIT $6""",
        [reached, relation, node_id, SAMPLES_PER_EDGE, projects, MAX_EDGES, held],
    )

    provides = db.query(
        """SELECT project, kind, name, node_id, origin
       FROM provided_names
      WHERE project = ANY ($1::text[])
      ORDER BY project, kind, name
      LIMIT $2""",
        [projects, MAX_ROWS],
    )
    unprovided = db.query(
        """SELECT i.project, i.kind, count(DISTINCT i.name)::int AS count,
            (array_agg(DISTINCT i.name ORDER BY i.name))[1:$2] AS names
       FROM taken_names AS i
      WHERE i.project = ANY ($1::text[])
        AND i.relation_type <> 'mentions'
        AND NOT EXISTS (
              SELECT 1 FROM provided_names AS e
               WHERE e.kind = i.kind AND e.name = i.name)
      GROUP BY i.project, i.kind
      ORDER BY i.project, i.kind""",
        [projects, NAMES_PER_KIND],
    )
    ambiguous = db.query(
        """SELECT i.project, i.kind, i.name,
            array_agg(DISTINCT e.project ORDER BY e.project) AS candidates
       FROM taken_names AS i
       JOIN provided_names AS e ON e.kind = i.kind AND e.name = i.name
      WHERE i.project = ANY ($1::text[])
      GROUP BY i.project, i.kind, i.name
     HAVING count(DISTINCT e.project) > 1 AND NOT bool_or(e.project = i.project)
      ORDER BY i.project, i.kind, i.name
      LIMIT $2""",
        [projects, MAX_ROWS],
    )
    own = "(SELECT * FROM network_names WHERE project = ANY ($1::text[]))"
    ambiguous += db.query(
        f"""SELECT c.project, '{NETWORK_KIND}' AS kind, c.name,
            array_agg(DISTINCT c.target_project ORDER BY c.target_project)
              AS candidates
       FROM ({network_holders(own)}) AS c
      WHERE c.holding > 1 AND c.declaring <> 1
      GROUP BY c.project, c.name
      ORDER BY c.project, c.name
      LIMIT $2""",
        [projects, MAX_ROWS],
    )
    if held is not None:
        for row in ambiguous:
            row["candidates"] = [one for one in row["candidates"] if one in held]

    return {
        "projects": hops,
        "edges": edges_along_walk(grouped, hops, direction),
        "provides": provides,
        "unprovided": unprovided,
        "ambiguous": ambiguous,
    }


def link_summary(projects: list[str]) -> dict[str, Any]:
    """Return one step around a project, rolled up, for describe_project."""
    rows = db.query(
        f"""SELECT 'uses' AS way, l.target_project AS project,
            l.relation_type AS relation, count(*)::int AS count
       FROM {ALL_LINKS} AS l
      WHERE l.source_project = ANY ($1::text[])
      GROUP BY l.target_project, l.relation_type
     UNION ALL
     SELECT 'used_by', l.source_project, l.relation_type, count(*)::int
       FROM {ALL_LINKS} AS l
      WHERE l.target_project = ANY ($1::text[])
      GROUP BY l.source_project, l.relation_type
      ORDER BY 1, 2, 3""",
        [projects],
    )
    provided = db.query(
        """SELECT count(*)::int AS count FROM provided_names
      WHERE project = ANY ($1::text[])""",
        [projects],
    )

    def pick(way: str) -> list[dict[str, Any]]:
        return [
            {
                "project": row["project"],
                "relation": row["relation"],
                "count": row["count"],
            }
            for row in rows
            if row["way"] == way
        ]

    return {
        "uses": pick("uses"),
        "used_by": pick("used_by"),
        "provides": provided[0]["count"] if provided else 0,
    }


def name_key(raw: str) -> str:
    """Return a name as its letters and digits: alpha_web_01 is alpha-web.01."""
    return re.sub(r"[^a-z0-9]+", "", raw.lower())


# The SQL twin of name_key, applied to the whole name, to a host's first label
# and to the last path segment of an image or a module.
NAME_MATCHES = """(
  regexp_replace(lower(name), '[^a-z0-9]+', '', 'g') = $1
  OR regexp_replace(
       lower(CASE WHEN kind = 'host' THEN split_part(name, '.', 1) END),
       '[^a-z0-9]+', '', 'g') = $1
  OR regexp_replace(
       lower(CASE WHEN name LIKE '%/%'
                  THEN regexp_replace(name, '^.*/', '') END),
       '[^a-z0-9]+', '', 'g') = $1
)"""

NAME_SCOPE = """
  project IN (
    SELECT p.name FROM projects AS p
     WHERE ($2::text IS NULL
            OR p.name = $2
            OR EXISTS (
                 SELECT 1 FROM org_members AS m
                  WHERE m.organization = $2 AND m.project = p.name
               ))
       AND ($3::text IS NULL OR p.type = $3)
  )
  AND ($4::text IS NULL OR kind = $4)"""


def as_network(raw: str) -> str | None:
    """Return an address or a network as PostgreSQL spells a cidr, or None."""
    try:
        return str(ipaddress.ip_network(raw.strip(), strict=False))
    except ValueError:
        return None


NETWORK_SCOPE = NAME_SCOPE.replace(
    "AND ($4::text IS NULL OR kind = $4)",
    f"AND ($4::text IS NULL OR $4 = '{NETWORK_KIND}')",
)


def find_network(
    network: str, named: str | None, project_type: str | None, kind: str | None
) -> dict[str, list[db.Row]]:
    """Return who declares, mentions or lists a network, around or inside it.

    `relation` says how each row stands to the one asked for: it contains it,
    it is the same network, or it lies inside it.
    """
    rows = db.query(
        f"""SELECT project, '{NETWORK_KIND}' AS kind,
            CASE WHEN masklen(cidr) = CASE family(cidr) WHEN 4 THEN 32
                                                         ELSE 128 END
                 THEN host(cidr) ELSE text(cidr) END AS name,
            source_id AS node_id, role,
            CASE WHEN cidr = $1::cidr THEN 'same'
                 WHEN cidr >> $1::cidr THEN 'contains'
                 ELSE 'inside' END AS relation,
            'auto' AS origin
       FROM network_names
      WHERE (cidr >>= $1::cidr OR cidr << $1::cidr) AND {NETWORK_SCOPE}
      ORDER BY cidr >>= $1::cidr DESC, masklen(cidr) DESC, cidr, project,
               source_id
      LIMIT $5""",
        [network, named, project_type, kind, MAX_ROWS],
    )
    found: dict[str, list[db.Row]] = {"provides": [], "takes": []}
    for row in rows:
        found["provides" if row["role"] == "declares" else "takes"].append(row)
    return with_references(found, NETWORK_MATCHES, network, named, kind)


def find_name(
    raw: str, named: str | None, project_type: str | None, kind: str | None
) -> dict[str, list[db.Row]]:
    """Return who provides and who takes a name, across the projects in scope.

    A host, an image or a package is no node of any graph; it is a name the
    link tables hold on both sides, and this is the way in from it. The
    external references naming it come under `references`, when there are any.
    """
    network = as_network(raw)
    if network is not None:
        return find_network(network, named, project_type, kind)
    key = name_key(raw)
    if key == "":
        return {"provides": [], "takes": []}
    args = [key, named, project_type, kind, MAX_ROWS]
    provides = db.query(
        f"""SELECT project, kind, name, node_id, NULL::text AS relation, origin
       FROM provided_names
      WHERE {NAME_MATCHES} AND {NAME_SCOPE}
      ORDER BY kind, name, project, node_id
      LIMIT $5""",
        args,
    )
    takes = db.query(
        f"""SELECT project, kind, name, source_id AS node_id,
            relation_type AS relation, NULL::text AS origin
       FROM taken_names
      WHERE {NAME_MATCHES} AND {NAME_SCOPE}
      ORDER BY kind, name, project, source_id
      LIMIT $5""",
        args,
    )
    found = {"provides": provides, "takes": takes}
    return with_references(found, NAME_MATCHES, key, named, kind)


# A record name of kind network is a cidr; CASE keeps the cast off the others.
NETWORK_MATCHES = f"""CASE WHEN kind = '{NETWORK_KIND}'
  THEN name::cidr >>= $1::cidr OR name::cidr << $1::cidr
  ELSE false END"""


def with_references(
    found: dict[str, list[db.Row]],
    matches: str,
    key: str,
    named: str | None,
    kind: str | None,
) -> dict[str, list[db.Row]]:
    """Add the external references naming the name, when there are any.

    A reference about no project is in every scope; `project_type` does not
    narrow them, as they belong to no tree.
    """
    rows = db.query(
        f"""WITH matched AS (
           SELECT record_id, kind, name FROM record_names
            WHERE record_project = $5
              AND ($3::text IS NULL OR kind = $3)
              AND {matches}
         )
         SELECT n.id, n.name AS title,
                n.metadata ->> 'system' AS system,
                n.metadata ->> 'url' AS url,
                n.metadata ->> 'relation' AS relation,
                n.metadata ->> 'about' AS about,
                m.kind, m.name
           FROM matched AS m
           JOIN nodes AS n ON n.project = $5 AND n.id = m.record_id
          WHERE (n.metadata ->> 'about' IS NULL
                 OR $2::text IS NULL
                 OR n.metadata ->> 'about' = $2
                 OR n.metadata ->> 'about' IN (
                      SELECT project FROM org_members WHERE organization = $2
                    ))
            AND ($4::text[] IS NULL
                 OR n.metadata ->> 'about' IS NULL
                 OR n.metadata ->> 'about' = ANY ($4::text[]))
          ORDER BY m.kind, m.name, n.id
          LIMIT $6""",
        [key, named, kind, held_list(), REFS_PROJECT, MAX_ROWS],
    )
    if rows:
        found["references"] = rows
    return found


def node_links(projects: list[str], node_id: str) -> list[db.Row]:
    """Return the links leaving or reaching one node of the projects named."""
    return db.query(
        f"""SELECT source_project, source_id, target_project, target_id,
            relation_type, kind, name, origin, note
       FROM {ALL_LINKS} AS l
      WHERE (source_project = ANY ($1::text[]) AND source_id = $2)
         OR (target_project = ANY ($1::text[]) AND target_id = $2)
      ORDER BY source_project, source_id, target_project, target_id
      LIMIT $3""",
        [projects, node_id, MAX_ROWS],
    )


def links_into(targets: list[dict[str, str]]) -> list[db.Row]:
    """Return the links whose target is one of the (project, id) pairs given."""
    if not targets:
        return []
    held = held_projects()
    rows = db.query(
        f"""SELECT l.source_project, l.source_id, l.target_project, l.target_id,
            l.relation_type, l.kind, l.name, l.origin, l.note,
            n.name AS node_name, n.type AS node_type, n.file_path
       FROM {ALL_LINKS} AS l
       JOIN unnest($1::text[], $2::text[]) AS t (project, id)
         ON t.project = l.target_project AND t.id = l.target_id
       LEFT JOIN nodes AS n
         ON n.project = l.source_project AND n.id = l.source_id
      ORDER BY l.source_project, l.source_id
      LIMIT $3""",
        [[t["project"] for t in targets], [t["id"] for t in targets], MAX_ROWS],
    )
    for row in rows:
        # The far end is named; what it is called and where it lives is its own.
        if held is not None and row["source_project"] not in held:
            row.update(node_name=None, node_type=None, file_path=None)
    return rows


# Read from the tables rather than through project_links, which the planner
# builds whole before joining: the near nodes drive every lookup here.
# A network is held by a file, so a symbol near the question reaches it too.
NEAR_FILE = "split_part(t.id, '::', 1)"
NEAR_NETWORKS = f"""(SELECT DISTINCT r.* FROM network_names AS r
       JOIN near AS t ON t.project = r.project AND {NEAR_FILE} = r.source_id)"""
INSIDE_NEAR_NETWORKS = f"""(SELECT DISTINCT r.* FROM network_names AS r
       JOIN network_names AS x ON x.cidr >>= r.cidr AND x.project <> r.project
                                AND x.role <> 'lists'
       JOIN near AS t ON t.project = x.project AND {NEAR_FILE} = x.source_id)"""
LINKS_AROUND = f"""WITH near AS (
       SELECT * FROM unnest($1::text[], $2::text[]) AS t (project, id)
     ),
     crossing AS (
       SELECT t.project AS near_project, t.id AS near_id,
              e.project AS far_project, e.node_id AS far_id,
              i.relation_type, 'outgoing' AS direction
         FROM near AS t
         JOIN taken_names AS i ON i.project = t.project AND i.source_id = t.id
         JOIN provided_names AS e
           ON e.kind = i.kind AND e.name = i.name AND e.project <> i.project
        WHERE NOT EXISTS (
                SELECT 1 FROM provided_names AS x
                 WHERE x.kind = i.kind AND x.name = i.name
                   AND x.project <> e.project
              )
       UNION ALL
       SELECT t.project, t.id, i.project, i.source_id, i.relation_type, 'incoming'
         FROM near AS t
         JOIN provided_names AS e ON e.project = t.project AND e.node_id = t.id
         JOIN taken_names AS i
           ON i.kind = e.kind AND i.name = e.name AND i.project <> e.project
        WHERE NOT EXISTS (
                SELECT 1 FROM provided_names AS x
                 WHERE x.kind = e.kind AND x.name = e.name
                   AND x.project <> e.project
              )
       UNION ALL
       SELECT t.project, t.id, r.target_project, r.target_id, r.relation_type,
              'outgoing'
         FROM near AS t
         JOIN declared_links AS r
           ON r.source_project = t.project AND r.source_id = t.id
       UNION ALL
       SELECT t.project, t.id, r.source_project, r.source_id, r.relation_type,
              'incoming'
         FROM near AS t
         JOIN declared_links AS r
           ON r.target_project = t.project AND r.target_id = t.id
       UNION ALL
       SELECT t.project, t.id, w.target_project, w.target_id, w.relation_type,
              'outgoing'
         FROM near AS t
         JOIN {network_links(NEAR_NETWORKS)} AS w
           ON w.source_project = t.project AND w.source_id = {NEAR_FILE}
       UNION ALL
       SELECT t.project, t.id, w.source_project, w.source_id, w.relation_type,
              'incoming'
         FROM near AS t
         JOIN {network_links(INSIDE_NEAR_NETWORKS)} AS w
           ON w.target_project = t.project AND w.target_id = {NEAR_FILE}
     ),
     ranked AS (
       SELECT c.*, ROW_NUMBER() OVER (
                PARTITION BY c.near_project, c.near_id
                ORDER BY c.relation_type, c.far_project, c.far_id
              ) AS rn
         FROM crossing AS c
        WHERE $3::text[] IS NULL OR c.far_project = ANY ($3::text[])
     )
     SELECT r.near_project, r.near_id, r.far_project, r.far_id, r.relation_type,
            r.direction, p.type AS project_type, n.name AS far_name,
            n.type AS far_type, n.file_path AS far_file, n.summary AS far_summary,
            n.summary_source
       FROM ranked AS r
       JOIN projects AS p ON p.name = r.far_project
       LEFT JOIN LATERAL (
         SELECT m.name, m.type, m.file_path, m.summary,
                m.metadata ->> 'summary_source' AS summary_source
           FROM nodes AS m
          WHERE m.project = r.far_project AND m.id = r.far_id
       ) AS n ON TRUE
      WHERE r.rn <= $4
      ORDER BY r.near_project, r.near_id, r.rn"""


LINKED_PROJECTS = f"""SELECT source_project AS project FROM {ALL_LINKS} AS l
     UNION
     SELECT target_project FROM {ALL_LINKS} AS l"""
# How long the set of linked projects is trusted: a link written since is
# missed by get_context for at most this long.
LINKED_TTL_S = 60.0

_linked_lock = threading.Lock()
_linked: tuple[float, frozenset[str]] | None = None


def linked_projects() -> frozenset[str]:
    """Return the projects at either end of any link, read again once a minute."""
    global _linked
    with _linked_lock:
        now = time.monotonic()
        if _linked is None or now - _linked[0] > LINKED_TTL_S:
            rows = db.query(LINKED_PROJECTS)
            _linked = (now, frozenset(row["project"] for row in rows))
        return _linked[1]


def links_params(near: list[dict[str, str]], per_node: int) -> list[Any]:
    """Return the parameters of LINKS_AROUND for the (project, id) pairs given."""
    return [
        [one["project"] for one in near],
        [one["id"] for one in near],
        held_list(),
        per_node,
    ]


def node_exists(project: str, node_id: str) -> bool:
    """Say whether a project holds a node."""
    rows = db.query(
        "SELECT 1 FROM nodes WHERE project = $1 AND id = $2", [project, node_id]
    )
    return len(rows) > 0


def _key(relation: dict[str, str]) -> list[str]:
    return [
        relation["source_project"],
        relation["source_id"],
        relation["target_project"],
        relation["target_id"],
        relation["relation"],
    ]


def save_relation(relation: dict[str, str], note: str | None) -> None:
    """Write a link between two projects, or the note of one already there."""
    db.query(
        """INSERT INTO declared_links (
       source_project, source_id, target_project, target_id, relation_type,
       note
     )
     VALUES ($1, $2, $3, $4, $5, $6)
     ON CONFLICT ON CONSTRAINT declared_links_once
     DO UPDATE SET note = EXCLUDED.note""",
        [*_key(relation), note],
    )


def drop_relation(relation: dict[str, str]) -> int:
    """Delete a declared link and say how many rows went."""
    return db.run(
        """DELETE FROM declared_links
      WHERE source_project = $1 AND source_id = $2
        AND target_project = $3 AND target_id = $4
        AND relation_type = $5""",
        _key(relation),
    )[1]


def save_export(project: str, kind: str, name: str, node_id: str) -> None:
    """Write a name a project provides, by hand."""
    db.query(
        """INSERT INTO provided_names (project, kind, name, node_id, origin)
     VALUES ($1, $2, $3, $4, 'manual')
     ON CONFLICT (project, kind, name)
     DO UPDATE SET node_id = EXCLUDED.node_id, origin = 'manual'""",
        [project, kind, name, node_id],
    )


def drop_export(project: str, kind: str, name: str) -> str:
    """Drop an export written by hand; one a run found comes back with the next."""
    dropped = db.query(
        """DELETE FROM provided_names
      WHERE project = $1 AND kind = $2 AND name = $3 AND origin = 'manual'
     RETURNING origin""",
        [project, kind, name],
    )
    if dropped:
        return "dropped"
    left = db.query(
        """SELECT 1 FROM provided_names
      WHERE project = $1 AND kind = $2 AND name = $3""",
        [project, kind, name],
    )
    return "auto" if left else "missing"

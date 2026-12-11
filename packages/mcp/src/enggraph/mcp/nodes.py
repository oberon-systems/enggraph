"""What search_code_nodes finds: whole matches first, and text when no name is."""

from __future__ import annotations

from typing import Any

from enggraph.core import db
from enggraph.core.config import LOCKED_PACKAGE_TYPE
from enggraph.mcp import collate
from enggraph.mcp.deadline import Deadline, DeadlineHit
from enggraph.mcp.rerank import rerank
from enggraph.mcp.routes import served_at
from enggraph.mcp.scope import unknown_project
from enggraph.mcp.search import hybrid_search

# The longest extension, its dot included, a file name still is whole without.
EXTENSION = 12
# What parts a name into words; each becomes a slash on both sides of a test.
SEPARATORS = "-_./():@ "
WORDS = str.maketrans(dict.fromkeys(SEPARATORS, "/"))

ABOUT = """SELECT p.type,
                  EXISTS (
                    SELECT 1 FROM org_members AS m WHERE m.organization = p.name
                  ) AS spans
             FROM projects AS p
            WHERE p.name = $1"""

SCOPE = """scope AS (
             SELECT p.name, p.type FROM projects AS p
              WHERE ($1::text IS NULL
                     OR p.name = $1
                     OR EXISTS (
                          SELECT 1 FROM org_members AS m
                           WHERE m.organization = $1 AND m.project = p.name
                        ))
                AND ($2::text IS NULL OR p.type = $2)
           )"""

# The routes served at a path the pattern matches, past the nodes named so.
ROUTED = f"""WITH {SCOPE}
           SELECT DISTINCT s.name AS project, s.type AS project_type, n.id,
                  n.name, n.type, n.file_path, n.summary,
                  n.metadata ->> 'summary_source' AS summary_source
             FROM scope AS s
             JOIN route_paths AS r ON r.project = s.name
             JOIN nodes AS n ON n.project = r.project AND n.id = r.node_id
            WHERE r.full_path ILIKE $3
            ORDER BY 1, 3
            LIMIT $4"""

PATHS = """SELECT node_id, method, full_path, mounted
             FROM route_paths
            WHERE project = $1 AND node_id = ANY($2::text[])
            ORDER BY node_id, full_path, method"""

# What a lock file pins is found by name, after everything else.
PINNED_LAST = f"(n.type = '{LOCKED_PACKAGE_TYPE}')"

# Round robin: each project's first hit, then each one's second. Past its
# first $4 by id, no row of a project can be answered, so none is read.
SEVERAL = f"""WITH {SCOPE},
           hits AS (
             SELECT s.name AS project, s.type AS project_type, h.id, h.rn
               FROM scope AS s
              CROSS JOIN LATERAL (
                SELECT f.id, ROW_NUMBER() OVER (ORDER BY f.pinned, f.id) AS rn
                  FROM (
                    SELECT n.id, {PINNED_LAST} AS pinned
                      FROM nodes AS n
                     WHERE n.project = s.name
                       AND (n.name ILIKE $3 OR n.id ILIKE $3)
                     ORDER BY 2, n.id
                     LIMIT $4
                  ) AS f
              ) AS h
           ),
           cut AS (
             SELECT * FROM hits ORDER BY rn, project, id LIMIT $4
           )
           SELECT c.project, c.project_type, n.id, n.name, n.type,
                  n.file_path, n.summary, n.summary_source
             FROM cut AS c
            CROSS JOIN LATERAL (
              SELECT n.id, n.name, n.type, n.file_path, n.summary,
                     n.metadata ->> 'summary_source' AS summary_source
                FROM nodes AS n
               WHERE n.project = c.project AND n.id = c.id
              OFFSET 0
            ) AS n
            ORDER BY c.rn, c.project, c.id"""


def about(project: str) -> db.Row:
    """Return the type of a project and whether it holds others."""
    rows = db.query(ABOUT, [project])
    if not rows:
        raise unknown_project(project)
    return rows[0]


def whole_name(query: str) -> str:
    """Return a query as a whole name or path segment is compared with it."""
    return query.strip().lower().rstrip("/()").strip("/").replace("-", "_")


def as_words(text: str) -> str:
    """Return a text as its words are compared: each between two slashes."""
    return f"/{text.translate(WORDS)}/"


def grade(row: db.Row, wanted: str) -> int:
    """Say how whole a match is: name 0, word of the name 1, segment 2, part 3."""
    name = row["name"].lower().replace("-", "_")
    if name.rstrip("/()") == wanted:
        return 0
    extension = name.removeprefix(wanted)
    if (
        row["type"] == "file"
        and extension != name
        and 2 <= len(extension) <= EXTENSION
        and extension.rfind(".") == 0
    ):
        return 0
    if any(char.isalnum() for char in wanted) and as_words(wanted) in as_words(name):
        return 1
    path = row["id"].lower().replace("-", "_")
    return 2 if f"/{wanted}/" in f"/{path}/" else 3


def one_project(query: str) -> tuple[str, list[str]]:
    """Build the search of one project, and its parameters after the limit.

    It takes the project as $1, the pattern as $2 and the limit as $3. Only
    the rows answered are kept sorted, however many nodes match.
    """
    wanted = whole_name(query)
    params: list[str] = []
    ranks: list[str] = []
    if "-" in query:
        params.append(f"%{query}%")
        ranks.append("(n.name ILIKE $4 OR n.id ILIKE $4) DESC")
    if wanted:
        params.append(wanted)
        at = f"${len(params) + 3}"
        # ASCII needs no rules of a language, and is cheaper to lower without.
        cast = ' COLLATE "C"' if wanted.isascii() else ""

        def plain(column: str) -> str:
            lower = f"lower({column}{cast})"
            return f"translate({lower}, '-', '_')" if "_" in wanted else lower

        word = ""
        if any(char.isalnum() for char in wanted):
            params.append(as_words(wanted))
            slashes = "/" * len(SEPARATORS)
            spaced = f"translate(lower(n.name{cast}), '{SEPARATORS}', '{slashes}')"
            word = f"""
                WHEN strpos('/' || {spaced} || '/', ${len(params) + 3}) > 0 THEN 1"""

        ranks.append(f"""CASE
                WHEN length(n.name) BETWEEN length({at}) AND length({at}) + 3
                 AND rtrim({plain("n.name")}, '/()') = {at} THEN 0
                WHEN n.type = 'file'
                 AND length(n.name) BETWEEN length({at}) + 2
                                        AND length({at}) + {EXTENSION}
                 AND starts_with({plain("n.name")}, {at} || '.')
                 AND strpos(substr(n.name, length({at}) + 2), '.') = 0 THEN 0{word}
                WHEN strpos('/' || {plain("n.id")} || '/',
                            '/' || {at} || '/') > 0 THEN 2
                ELSE 3 END""")
    return (
        f"""SELECT n.id, n.name, n.type, n.file_path, n.summary,
                  n.metadata ->> 'summary_source' AS summary_source
             FROM nodes AS n
            WHERE n.project = $1 AND (n.name ILIKE $2 OR n.id ILIKE $2)
            ORDER BY {", ".join([PINNED_LAST, *ranks, "n.id"])}
            LIMIT $3""",
        params,
    )


def named_in_one(project: str, query: str, limit: int) -> list[db.Row]:
    """Return the nodes of one project a query names, the whole matches first.

    `_` is the one-character wildcard, so writing - as it finds both spellings.
    """
    sql, params = one_project(query)
    return db.query(sql, [project, f"%{query.replace('-', '_')}%", limit, *params])


def named_in_several(
    named: str | None, kind: str | None, query: str, limit: int
) -> list[db.Row]:
    """Return the nodes a query names across projects, grouped by project.

    The statement takes each project's first nodes by id. Ranking all of them
    there slows a search of many projects, so only the rows it returns are.
    """
    found = db.query(SEVERAL, [named, kind, f"%{query}%", limit])
    wanted = whole_name(query)
    found.sort(
        key=lambda row: (
            collate.key(str(row["project"])),
            row["type"] == LOCKED_PACKAGE_TYPE,
            grade(row, wanted) if wanted else 0,
            collate.key(str(row["id"])),
        )
    )
    if named is not None and len({row["project"] for row in found}) <= 1:
        return [without_project(row) for row in found]
    return found


def without_project(row: db.Row) -> db.Row:
    """Drop the two columns every row of one project repeats."""
    return {
        key: value
        for key, value in row.items()
        if key not in {"project", "project_type"}
    }


def by_text(
    named: str | None, kind: str | None, query: str, limit: int
) -> list[db.Row]:
    """Return the nodes whose text or summary answers a query, the best first.

    Past the deadline there are none, which is what no match by name answers.
    """
    try:
        found = hybrid_search(
            named,
            kind,
            query,
            limit,
            mode="lexical",
            deadline=Deadline(),
            snippets=False,
        )
    except DeadlineHit:
        return []
    rows = [
        {
            "project": row["project"],
            "project_type": row["project_type"],
            "id": row["id"],
            "name": row["name"],
            "type": row["type"],
            "file_path": row["file_path"],
            "summary": row["summary"],
            "summary_source": row.get("summary_source"),
            "matched": "text",
        }
        for row in (
            item["row"] for item in rerank(found["rows"], query, limit, enabled=True)
        )
    ]
    if named is not None and len({row["project"] for row in rows}) <= 1:
        return [without_project(row) for row in rows]
    return rows


def routed(
    named: str | None,
    kind: str | None,
    query: str,
    limit: int,
    held: list[db.Row],
    one: bool,
) -> list[db.Row]:
    """Add the routes served at a path the query names to what was found.

    They come after the nodes found by name, so they fill a short answer only.
    """
    if limit <= len(held):
        return held
    seen = {(row.get("project", named), row["id"]) for row in held}
    more = [
        row
        for row in db.query(ROUTED, [named, kind, f"%{query}%", limit])
        if (row["project"], row["id"]) not in seen
    ]
    if not more:
        return held
    if one or (held and "project" not in held[0]):
        more = [without_project(row) for row in more]
    return [*held, *more][:limit]


def with_paths(named: str | None, rows: list[db.Row]) -> list[db.Row]:
    """Say the paths each route among the rows is served at."""
    by_project: dict[str, list[str]] = {}
    for row in rows:
        if row["type"] == "route":
            by_project.setdefault(str(row.get("project", named)), []).append(row["id"])
    found: dict[tuple[str, str], list[db.Row]] = {}
    for project, ids in by_project.items():
        for one in db.query(PATHS, [project, ids]):
            found.setdefault((project, one["node_id"]), []).append(one)
    return [
        {**row, **served_at(found[key])}
        if (key := (str(row.get("project", named)), row["id"])) in found
        else row
        for row in rows
    ]


def find_nodes(
    named: str | None, kind: str | None, query: str, limit: int
) -> list[dict[str, Any]]:
    """Find nodes by name or id, and by text when no name matches.

    Without a match one word stays an empty answer outside docs projects: it
    says that nothing bears the name.
    """
    one = False
    if named is None:
        found, all_of = named_in_several(None, kind, query, limit), kind
    else:
        held = about(named)
        if held["spans"]:
            found, all_of = named_in_several(named, kind, query, limit), None
        else:
            found, all_of = named_in_one(named, query, limit), held["type"]
            one = True
    if "/" in query:
        found = routed(named, kind, query, limit, found, one)
    if not found and (len(query.split()) > 1 or all_of == "docs"):
        return by_text(named, kind, query, limit)
    return with_paths(named, found)

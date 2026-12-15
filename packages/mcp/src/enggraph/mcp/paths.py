"""The files and directories whose name or path search_text finds a pattern in."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from enggraph.core import db
from enggraph.core.config import CONTENT_DENIED_NAMES, MAX_NODE_ID_LENGTH
from enggraph.core.hierarchy import ROOT_ID
from enggraph.mcp import collate

MAX_PATHS = 20
MAX_GLOB = 4096
SOME_NOTE = (
    f"Over {MAX_PATHS} names or paths hold the pattern: only the whole matches are "
    "listed. Narrow the search with project, path or a longer part of the path"
)
MANY_NOTE = (
    f"Over {MAX_PATHS} names or paths match, so none is listed. Narrow the search "
    "with project, path or a longer part of the path"
)

WORD = re.compile(r"[A-Za-z0-9]+")
GAP = "[^[:alnum:]]*"
CLASS = re.compile(r"\[([!^]?)(\]?[^\]]*)\]")

# $1 is a project or an organization, $2 a type of projects.
SCOPE = """SELECT p.name FROM projects AS p
            WHERE p.type NOT IN ('organization', 'memory', 'suggestions',
                                 'issues', 'refs', 'plans')
              AND ($1::text IS NULL
                   OR p.name = $1
                   OR EXISTS (
                        SELECT 1 FROM org_members AS m
                         WHERE m.organization = $1 AND m.project = p.name
                      ))
              AND ($2::text IS NULL OR p.type = $2)"""


def glob_regex(glob: str) -> str:
    """Turn a glob into a regex the way the agent's globset crate reads it."""
    if glob == "**":
        return ".*"
    out: list[str] = []
    at = depth = 0
    while at < len(glob):
        char, starts = glob[at], at == 0 or glob[at - 1] in "/{,"
        step = 1
        if starts and glob.startswith("**/", at):
            out.append("(?:.*/)?")
            step = 3
        elif glob.startswith("/**/", at):
            out.append("/(?:.*/)?")
            step = 4
        elif glob.startswith("/**", at) and glob[at + 3 : at + 4] in ("", ",", "}"):
            out.append("/.*")
            step = 3
        elif char == "*":
            out.append("[^/]*")
            step = len(glob) - at - len(glob[at:].lstrip("*"))
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            found = CLASS.match(glob, at)
            if found is None:
                raise ValueError("unclosed class")
            body = re.sub(r"([\\\[\]^])", r"\\\1", found[2])
            out.append(f"[{'^' if found[1] else ''}{body}]")
            step = len(found[0])
        elif char == "{":
            out.append("(?:")
            depth += 1
        elif char == "}":
            out.append(")")
            depth -= 1
        elif char == "," and depth:
            out.append("|")
        elif char == "\\":
            if at + 1 == len(glob):
                raise ValueError("nothing is escaped")
            out.append(re.escape(glob[at + 1]))
            step = 2
        else:
            out.append(re.escape(char))
        if depth < 0:
            raise ValueError("unopened alternates")
        at += step
    if depth:
        raise ValueError("unclosed alternates")
    return "".join(out)


def glob_rule(glob: str) -> tuple[str, str] | None:
    """Return the operator and the regex a path is kept by, None to keep no file.

    The rules are those of one gitignore line, as the agent narrows its files:
    a glob without a slash matches at any depth, and `!` keeps all the others.
    """
    line = glob.rstrip()
    if not line or line.startswith("#"):
        return "~", ""
    others = rooted = False
    if line.startswith(("\\!", "\\#")):
        line = line[1:]
    else:
        others, line = line.startswith("!"), line.removeprefix("!")
        rooted, line = line.startswith("/"), line.removeprefix("/")
    directory = line.endswith("/")
    if directory:
        line = line.removesuffix("/").removesuffix("\\")
    if not rooted and "/" not in line and line != "**":
        line = f"**/{line}"
    if line.endswith("/**"):
        line += "/*"
    try:
        regex = glob_regex(line)
        re.compile(regex)
    except (ValueError, re.error):
        return None
    if others:
        return "!~", f"^(?:{regex}){'/.*' if directory else '(?:/.*)?'}$"
    return None if directory else ("~", f"^(?:{regex})$")


def denied_regex() -> str:
    """Return a regex of the paths with a name the agent never opens."""
    names = "|".join(glob_regex(name) for name in CONTENT_DENIED_NAMES)
    return f"(^|/)(?:{names})(/|$)"


DENIED = denied_regex()


def like(text: str) -> str:
    """Escape the wildcards of LIKE, so that a text matches only itself."""
    return re.sub(r"([\\%_])", r"\\\1", text)


@dataclass
class Wanted:
    """What a name or a path must hold, as conditions on `nodes AS n`.

    The parameters follow the two of the scope.
    """

    kept: str = ""
    some: str = ""
    whole: str = ""
    narrow: str = ""
    params: list[str] = field(default_factory=list)

    def bind(self, value: str) -> str:
        """Add a parameter and return its placeholder."""
        self.params.append(value)
        return f"${len(self.params) + 2}"


def wanted(pattern: str, loose: bool, glob: str) -> Wanted | None:
    """Return the conditions of a search, or None when no path can match.

    With a slash the pattern is part of a path, without one of a name. It is
    whole when the path ends with it, or when it is the name, the extension
    of a file aside.
    """
    words = WORD.findall(pattern) if loose else []
    core = pattern.strip("/")
    if not core or len(pattern) > MAX_NODE_ID_LENGTH or (loose and not words):
        return None
    rule = glob_rule(glob) if glob and len(glob) <= MAX_GLOB else None
    if glob and rule is None:
        return None
    by_path = "/" in pattern
    column = "COALESCE(n.file_path, n.id)" if by_path else "n.name"
    asked = Wanted()
    if loose:
        asked.some = f"{column} ILIKE {asked.bind('%' + '%'.join(words) + '%')}"
        regex = GAP.join(words)
        asked.some += f" AND {column} ~* {asked.bind(regex)}"
        start = "(^|/)" if by_path else f"^{GAP}"
        end = "/?$" if by_path else rf"(\.[^./]+|{GAP})$"
        asked.whole = f"{column} ~* {asked.bind(start + regex + end)}"
    else:
        text = like(core)
        asked.some = f"{column} ILIKE {asked.bind(f'%{like(pattern)}%')}"
        ends = [text, f"{text}/"]
        ends += [f"%/{text}", f"%/{text}/"] if by_path else []
        tests = [f"{column} ILIKE {asked.bind(one)}" for one in ends]
        if by_path:
            # The node of a path ending with the pattern is found by its name;
            # lower() keeps the planner off the index of paths, which holds far more.
            last = like(core.rsplit("/", 1)[-1])
            named = " OR ".join(
                f"n.name ILIKE {asked.bind(one)}" for one in (last, f"{last}/")
            )
            lowered = [f"lower({column}) LIKE lower({asked.bind(one)})" for one in ends]
            held = f"lower({column}) LIKE lower({asked.bind(f'%{like(pattern)}%')})"
            asked.narrow = f"({named}) AND {held} AND ({' OR '.join(lowered)})"
        else:
            tests.append(
                f"(n.type = 'file' AND n.name ILIKE {asked.bind(f'{text}.%')}"
                f" AND n.name NOT ILIKE {asked.bind(f'{text}.%.%')})"
            )
        asked.whole = f"({' OR '.join(tests)})"
    # The condition and the path expression are those of the indexes of 0013.
    asked.kept = (
        "n.type IN ('file', 'directory')"
        f" AND n.id <> {asked.bind(ROOT_ID)} AND n.id !~* {asked.bind(DENIED)}"
    )
    if rule is not None:
        operator, regex = rule
        asked.kept += f" AND n.type = 'file' AND n.id {operator} {asked.bind(regex)}"
    return asked


def statement(asked: Wanted, test: str) -> str:
    """Build the search of a scope: its projects, and one row past the limit."""
    return f"""WITH scope AS ({SCOPE}),
           hits AS (
             SELECT s.name AS project, f.*
               FROM scope AS s
              CROSS JOIN LATERAL (
                SELECT n.type, n.id, COALESCE(n.file_path, n.id) AS path,
                       n.summary,
                       n.metadata ->> 'summary_source' AS summary_source,
                       {asked.whole} AS whole
                  FROM nodes AS n
                 WHERE n.project = s.name AND {test} AND {asked.kept}
                 LIMIT {MAX_PATHS + 1}
              ) AS f
              LIMIT {MAX_PATHS + 1}
           )
           SELECT ARRAY(SELECT s.name::text FROM scope AS s ORDER BY s.name)
                    AS projects,
                  COALESCE((SELECT json_agg(h) FROM hits AS h), '[]'::json)
                    AS hits"""


def shown(hit: db.Row) -> db.Row:
    """Return a hit as it is answered, without an empty summary."""
    row = {key: hit[key] for key in ("project", "type", "id", "path")}
    if hit["summary"]:
        row["summary"] = hit["summary"]
        row["summary_source"] = hit["summary_source"]
    return row


def look(
    named: str | None, kind: str | None, asked: Wanted | None
) -> tuple[list[str], dict[str, Any]]:
    """Return the projects of a scope, and what its names and paths hold.

    No list is cut: past the limit only the whole matches are answered, and
    none when those are too many as well.
    """
    if asked is None:
        rows = db.query(f"{SCOPE} ORDER BY p.name", [named, kind])
        return [row["name"] for row in rows], {"paths": []}
    params = [named, kind, *asked.params]
    found = db.query(statement(asked, asked.some), params)[0]
    hits, note = found["hits"], None
    if len(hits) > MAX_PATHS:
        test = asked.narrow or f"{asked.some} AND {asked.whole}"
        hits, note = db.query(statement(asked, test), params)[0]["hits"], SOME_NOTE
        if not 1 <= len(hits) <= MAX_PATHS:
            hits, note = [], MANY_NOTE
    hits.sort(
        key=lambda hit: (
            not hit["whole"],
            collate.key(hit["project"]),
            collate.key(hit["path"]),
        )
    )
    answer: dict[str, Any] = {"paths": [shown(hit) for hit in hits]}
    if note is not None:
        answer["paths_note"] = note
    return found["projects"], answer

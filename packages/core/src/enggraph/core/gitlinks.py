"""The newest commit of each node, read lazily through the host agent's git.

A lookup shows what `node_git_links` holds while it is still valid and asks for
the rest; nothing waits for git. A row is valid while its file keeps the hash it
was read at and its project keeps the HEAD. The queues live in Valkey, which may
lose them: a lost one costs a later lookup asking again, never a wrong hash.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from typing import Any, NamedTuple

import psycopg2
import valkey

from enggraph.core import db, queue
from enggraph.core.storage import VALUE_TYPES

LOG = logging.getLogger(__name__)

COMMIT_CHARS = 12
UNCOMMITTED = "uncommitted"
COMMITTED = "committed"
UNTRACKED = "untracked"
FAILED = "failed"
# Valkey keeps a string per key: this one stands for a HEAD before the first commit.
UNBORN = "-"
# A tree whose agent or host cannot run git is not asked again for this long.
OFF_SECONDS = 3600
# A repository git refuses, one of dubious ownership, is asked again sooner:
# trusting it on the host takes effect without a restart.
REFUSED_SECONDS = 600
# Past the last line of any file: the agent cuts a range to the file it reads.
FILE_END = 2**31 - 1
FILE_TYPE = "file"
WARN_SECONDS = 60.0
# Asked of the agent itself, not of a file: nothing can be said of the file.
TREE_CODES = frozenset({"unknown_op", "not_a_repo", "git_unavailable"})

LOOKUP_SQL = """
SELECT n.id, n.file_path, l.state, l.hash, l.head,
       COALESCE(l.file_hash = f.hash, FALSE) AS fresh
  FROM nodes AS n
  JOIN indexed_files AS f ON f.project = n.project AND f.file_path = n.file_path
  LEFT JOIN node_git_links AS l ON l.project = n.project AND l.node_id = n.id
 WHERE n.project = $1 AND n.id = ANY($2::text[])
"""

SPANS_SQL = """
SELECT n.id, n.type,
       COALESCE(SUBSTRING(n.id FROM '@L([0-9]+)$')::int,
                (n.metadata ->> 'line')::int) AS line,
       (n.metadata ->> 'end_line')::int AS end_line,
       c.first_line, c.last_line,
       f.hash AS file_hash
  FROM nodes AS n
  JOIN indexed_files AS f ON f.project = n.project AND f.file_path = n.file_path
  LEFT JOIN LATERAL (
       SELECT MIN(start_line) AS first_line, MAX(end_line) AS last_line
         FROM chunks
        WHERE project = n.project AND node_id = n.id AND kind <> 'summary'
  ) AS c ON TRUE
 WHERE n.project = $1 AND n.file_path = $2
"""

LOCK_SQL = """
SELECT id FROM nodes WHERE project = $1 AND id = ANY($2::text[]) FOR KEY SHARE
"""

WRITE_SQL = """
INSERT INTO node_git_links (project, node_id, state, hash, file_hash, head, checked_at)
SELECT $1, s.node_id, s.state, s.hash, $5, $6, now()
  FROM UNNEST($2::text[], $3::text[], $4::text[]) AS s (node_id, state, hash)
ON CONFLICT (project, node_id) DO UPDATE
   SET state = EXCLUDED.state, hash = EXCLUDED.hash,
       file_hash = EXCLUDED.file_hash, head = EXCLUDED.head,
       checked_at = EXCLUDED.checked_at
"""

PROJECTS_KEY = queue.key("git", "projects")
HEADS_KEY = queue.key("git", "heads")


def head_key(project: str) -> str:
    """Return the key holding the HEAD a project's rows are valid for."""
    return queue.key("git", "head", project)


def files_key(project: str) -> str:
    """Return the key holding the files of a project owed a blame."""
    return queue.key("git", "files", project)


def off_key(project: str) -> str:
    """Return the key that says a project's tree cannot be asked about git."""
    return queue.key("git", "off", project)


def shown(state: str | None, commit: str | None) -> str | None:
    """Return what an answer says of a node: a short hash, uncommitted or nothing."""
    if state == COMMITTED and commit:
        return commit[:COMMIT_CHARS]
    if state == UNCOMMITTED:
        return UNCOMMITTED
    return None


_warned_at = 0.0


def quiet_warning(text: str, *args: object) -> None:
    """Warn once a minute at most: a stack without Valkey fails every lookup."""
    global _warned_at  # noqa: PLW0603 - one clock per process, by design
    if time.monotonic() - _warned_at >= WARN_SECONDS:
        _warned_at = time.monotonic()
        LOG.warning(text, *args)


class Spans(NamedTuple):
    """A file's hash, the lines each node spans, and the nodes with no line."""

    file_hash: str | None
    nodes: list[tuple[str, int, int]]
    bare: list[str]


class Found(NamedTuple):
    """What a lookup found: commits to show, files owed by node, the HEAD unknown."""

    shown: dict[str, str]
    owed: dict[str, str]
    head_unknown: bool


NOTHING = Found({}, {}, False)


def lookup(project: str, node_ids: Iterable[str]) -> Found:
    """Return the commit each node shows now and the file of each one that has none.

    Never raises and never waits: a database or Valkey that does not answer
    leaves the answer without commits.
    """
    wanted = sorted(set(node_ids))
    if not wanted:
        return NOTHING
    try:
        client = queue.client()
        if client.exists(off_key(project)):
            return NOTHING
        rows = db.query(LOOKUP_SQL, (project, wanted))
        head = client.get(head_key(project))
    except (psycopg2.Error, valkey.ValkeyError, OSError) as error:
        quiet_warning("No commits for %s: %s", project, error)
        return NOTHING
    # Only a node of an indexed file can be blamed, so only one owes the HEAD.
    found = Found({}, {}, head is None and bool(rows))
    for row in rows:
        valid = (
            row["fresh"]
            and row["state"] is not None
            and head is not None
            and (row["head"] or UNBORN) == head
        )
        if not valid:
            found.owed[str(row["id"])] = str(row["file_path"])
            continue
        commit = shown(row["state"], row["hash"])
        if commit is not None:
            found.shown[str(row["id"])] = commit
    return found


def owe(project: str, paths: Iterable[str], head: bool) -> None:
    """Owe a blame of each file, and a read of the HEAD; never raises."""
    try:
        ask(queue.client(), project, set(paths), head)
    except (valkey.ValkeyError, OSError) as error:
        quiet_warning("No commits owed for %s: %s", project, error)


def commits(project: str, node_ids: Iterable[str]) -> dict[str, str]:
    """Return the commit each node shows now, and ask for the ones not known."""
    found = lookup(project, node_ids)
    owe(project, found.owed.values(), found.head_unknown)
    return found.shown


def ask(client: valkey.Valkey, project: str, paths: set[str], head: bool) -> None:
    """Owe a blame of each file, and a read of the HEAD when it is not known."""
    if not paths and not head:
        return
    pipe = client.pipeline(transaction=False)
    if paths:
        pipe.sadd(files_key(project), *sorted(paths))
        pipe.sadd(PROJECTS_KEY, project)
    if head:
        pipe.sadd(HEADS_KEY, project)
    pipe.execute()


def moved(project: str) -> None:
    """Forget a project's HEAD and its turn off; the next lookup reads it again."""
    # A reconnected agent may be a newer binary, or run on a host given git since.
    queue.client().delete(head_key(project), off_key(project))


def keep_head(project: str, head: str | None) -> None:
    """Note the HEAD the agent answered at."""
    queue.client().set(head_key(project), head or UNBORN)


def known_head(project: str) -> str | None:
    """Return the HEAD kept for a project, None for one unborn or not known."""
    head = queue.client().get(head_key(project))
    return None if head in (None, UNBORN) else str(head)


def turn_off(project: str, seconds: int = OFF_SECONDS) -> None:
    """Stop asking a tree whose agent or host cannot run git, for a while."""
    pipe = queue.client().pipeline(transaction=False)
    pipe.set(off_key(project), "1", ex=seconds)
    pipe.delete(files_key(project))
    pipe.srem(PROJECTS_KEY, project)
    pipe.execute()


def spans(project: str, file_path: str) -> Spans:
    """Return a file's hash, the lines of each of its nodes, and those without.

    An entity spans the lines its parser gave, else up to the next entity, as
    a summary reads it; a constant or a field its own line; the file all. A
    node with no line of its own, a heading or a key, spans its chunks.
    """
    rows = db.query(SPANS_SQL, (project, file_path))
    if not rows:
        return Spans(None, [], [])
    file_hash = str(rows[0]["file_hash"])
    found = [(str(row["id"]), 1, FILE_END) for row in rows if row["type"] == FILE_TYPE]
    placed = [row for row in rows if row["type"] != FILE_TYPE and row["line"]]
    entities = sorted(
        (int(row["line"]), str(row["id"]), row["end_line"])
        for row in placed
        if row["type"] not in VALUE_TYPES
    )
    starts = [line for line, _, _ in entities]
    for at, (line, node_id, end) in enumerate(entities):
        following = [start for start in starts[at + 1 :] if start > line]
        last = following[0] - 1 if following else FILE_END
        found.append((node_id, line, max(line, int(end) if end else last)))
    for row in placed:
        if row["type"] in VALUE_TYPES:
            line = int(row["line"])
            found.append((str(row["id"]), line, max(line, int(row["end_line"] or 0))))
    bare: list[str] = []
    for row in rows:
        if row["type"] == FILE_TYPE or row["line"]:
            continue
        if row.get("first_line"):
            first = int(row["first_line"])
            found.append((str(row["id"]), first, max(first, int(row["last_line"]))))
        else:
            bare.append(str(row["id"]))
    return Spans(file_hash, found, bare)


def write(
    project: str,
    file_hash: str,
    head: str | None,
    states: list[tuple[str, str, str | None]],
) -> int:
    """Keep (node id, state, hash) for nodes still in the graph; count them."""
    if not states:
        return 0
    with db.transaction() as lent:
        held = {
            str(row["id"])
            for row in lent.query(LOCK_SQL, (project, [one[0] for one in states]))
        }
        kept = [one for one in states if one[0] in held]
        if kept:
            lent.run(
                WRITE_SQL,
                (
                    project,
                    [one[0] for one in kept],
                    [one[1] for one in kept],
                    [one[2] for one in kept],
                    file_hash,
                    head,
                ),
            )
    return len(kept)


def states_of(
    nodes: list[tuple[str, int, int]], answer: dict[str, Any]
) -> list[tuple[str, str, str | None]]:
    """Read the agent's answer into (node id, state, hash), in the order asked."""
    if answer.get("state") == UNTRACKED:
        return [(node_id, UNTRACKED, None) for node_id, _, _ in nodes]
    found = answer.get("commits")
    if not isinstance(found, list) or len(found) != len(nodes):
        return [(node_id, FAILED, None) for node_id, _, _ in nodes]
    states: list[tuple[str, str, str | None]] = []
    for (node_id, _, _), commit in zip(nodes, found, strict=True):
        if commit == UNCOMMITTED:
            states.append((node_id, UNCOMMITTED, None))
        elif isinstance(commit, str) and len(commit) == 40:
            states.append((node_id, COMMITTED, commit))
        else:
            states.append((node_id, FAILED, None))
    return states

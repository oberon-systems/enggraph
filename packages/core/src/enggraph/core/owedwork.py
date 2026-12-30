"""What each project still owes its queues, kept in the table `owed_work`.

A row is written in the transaction that makes work, by an index run or a
written summary, whether or not a server is there to take it. It goes once a
reader has seen the work done, so no queue looks for work in the graph.

An item is a path, a directory id ending in a slash, or a node id. A path
stands for the file and every entity it holds.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import NamedTuple

from psycopg2.extensions import cursor as Cursor

SUMMARY = "summary"
FILE_VECTORS = "embed"
SUMMARY_VECTORS = "vector"


class Row(NamedTuple):
    """One item owed, and when it was marked."""

    item: str
    content_hash: str
    marked_at: datetime


def mark(cursor: Cursor, project: str, queue: str, items: Iterable[str]) -> None:
    """Record that these items are owed, again if they already were."""
    # Sorted, so two writers marking the same items cannot deadlock.
    wanted = sorted({item for item in items if item})
    if not wanted:
        return
    cursor.execute(
        """
        INSERT INTO owed_work (project, queue, item, marked_at)
        SELECT %s, %s, u.item, CLOCK_TIMESTAMP()
          FROM UNNEST(%s::text[]) AS u (item)
        ON CONFLICT (project, queue, item) DO UPDATE SET
            marked_at = EXCLUDED.marked_at;
        """,
        (project, queue, wanted),
    )


def mark_files(cursor: Cursor, project: str, files: list[tuple[str, str]]) -> None:
    """Record (path, hash) of files whose text is owed vectors."""
    if not files:
        return
    ordered = sorted(dict(files).items())
    cursor.execute(
        """
        INSERT INTO owed_work (project, queue, item, content_hash, marked_at)
        SELECT %s, %s, u.item, u.hash, CLOCK_TIMESTAMP()
          FROM UNNEST(%s::text[], %s::text[]) AS u (item, hash)
        ON CONFLICT (project, queue, item) DO UPDATE SET
            content_hash = EXCLUDED.content_hash,
            marked_at = EXCLUDED.marked_at;
        """,
        (
            project,
            FILE_VECTORS,
            [path for path, _ in ordered],
            [digest for _, digest in ordered],
        ),
    )


def owed(
    cursor: Cursor, project: str, queue: str, limit: int | None = None
) -> list[Row]:
    """Return the items a queue owes, in order, leaving out the postponed ones."""
    cursor.execute(
        """
        SELECT item, content_hash, marked_at FROM owed_work
         WHERE project = %s AND queue = %s AND marked_at <= CLOCK_TIMESTAMP()
         ORDER BY item
         LIMIT %s;
        """,
        (project, queue, limit),
    )
    return [Row(str(row[0]), str(row[1]), row[2]) for row in cursor.fetchall()]


def owes(cursor: Cursor, project: str, queue: str) -> bool:
    """Say whether a project owes a queue anything."""
    return bool(owed(cursor, project, queue, 1))


def settle(
    cursor: Cursor, project: str, queue: str, seen: list[tuple[str, datetime]]
) -> None:
    """Drop items found done, unless one was marked again since it was read."""
    if not seen:
        return
    cursor.execute(
        """
        DELETE FROM owed_work AS o
         USING UNNEST(%s::text[], %s::timestamptz[]) AS u (item, marked_at)
         WHERE o.project = %s AND o.queue = %s
           AND o.item = u.item AND o.marked_at = u.marked_at;
        """,
        ([item for item, _ in seen], [at for _, at in seen], project, queue),
    )


def drop(cursor: Cursor, project: str, queue: str, items: list[str]) -> None:
    """Drop items nobody can do: given up on, or gone from the graph."""
    cursor.execute(
        "DELETE FROM owed_work WHERE project = %s AND queue = %s AND item = ANY(%s);",
        (project, queue, items),
    )


def file_embedded(cursor: Cursor, project: str, path: str, digest: str) -> None:
    """Drop a file embedded at this hash; at another one it is still owed."""
    cursor.execute(
        "DELETE FROM owed_work WHERE project = %s AND queue = %s"
        " AND item = %s AND content_hash = %s;",
        (project, FILE_VECTORS, path, digest),
    )


def postpone(
    cursor: Cursor, project: str, queue: str, items: list[str], seconds: int
) -> None:
    """Leave items alone for `seconds`, unless they are marked again."""
    cursor.execute(
        """
        UPDATE owed_work
           SET marked_at = CLOCK_TIMESTAMP() + MAKE_INTERVAL(secs => %s)
         WHERE project = %s AND queue = %s AND item = ANY(%s);
        """,
        (seconds, project, queue, items),
    )


def filled(cursor: Cursor, project: str, queue: str, version: str) -> bool:
    """Say whether what a project owed before its marks is recorded.

    The version names what the work has to be done by: another one owes the
    whole project again.
    """
    cursor.execute(
        "SELECT version FROM owed_work_filled WHERE project = %s AND queue = %s;",
        (project, queue),
    )
    row = cursor.fetchone()
    return row is not None and row[0] == version


def start_fill(cursor: Cursor, project: str) -> bool:
    """Hold the project's row while its queue is filled; False once it is gone."""
    cursor.execute("SELECT 1 FROM projects WHERE name = %s FOR KEY SHARE;", (project,))
    return cursor.fetchone() is not None


def finish_fill(cursor: Cursor, project: str, queue: str, version: str) -> None:
    """Record that everything a project owed is in the table."""
    cursor.execute(
        """
        INSERT INTO owed_work_filled (project, queue, version)
        VALUES (%s, %s, %s)
        ON CONFLICT (project, queue) DO UPDATE SET
            version = EXCLUDED.version,
            filled_at = CURRENT_TIMESTAMP;
        """,
        (project, queue, version),
    )

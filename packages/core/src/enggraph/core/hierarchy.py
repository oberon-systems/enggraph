"""Directory nodes above the files, and the summaries they start with.

Built from the file node ids already in the graph, never from a tree on disk,
so the ladder repository -> directory -> file needs no tree to exist.
"""

from __future__ import annotations

import posixpath

from psycopg2.extensions import cursor as Cursor

from enggraph.core import owedwork
from enggraph.core.config import (
    MAX_NAME_LENGTH,
    MAX_SUMMARY_LENGTH,
    SUMMARY_ENTITY_LIMIT,
)
from enggraph.core.identifiers import ROOT_ID, parent_of, truncate
from enggraph.core.storage import EDGE_SOURCE, drop_dependents

DIRECTORY = "directory"
LANDING_STEMS = ("readme", "__init__", "index")


def depth_of(node_id: str) -> int:
    """Count the path segments of a directory id; the root is zero."""
    return 0 if node_id == ROOT_ID else node_id.rstrip("/").count("/") + 1


def display_name(node_id: str) -> str:
    """Name a child the way a listing reads it: directories end in a slash."""
    base = posixpath.basename(node_id.rstrip("/"))
    return f"{base}/" if node_id.endswith("/") else base


def plan_tree(file_ids: list[str]) -> dict[str, list[str]]:
    """Map every directory id to its children, directories first, sorted."""
    tree: dict[str, set[str]] = {}
    for file_id in file_ids:
        child = file_id
        while True:
            parent = parent_of(child)
            tree.setdefault(parent, set()).add(child)
            if parent == ROOT_ID:
                break
            child = parent
    return {
        directory: sorted(children, key=lambda c: (not c.endswith("/"), c))
        for directory, children in tree.items()
    }


def is_landing(node_id: str) -> bool:
    """Report whether a file is one its directory's summary is taken from."""
    name = display_name(node_id).lower()
    return not node_id.endswith("/") and name.split(".", 1)[0] in LANDING_STEMS


def landing_summary(children: list[str], summaries: dict[str, str]) -> str:
    """Return the summary of the README, __init__ or index file of a directory."""
    for stem in LANDING_STEMS:
        for child in children:
            name = display_name(child).lower()
            if is_landing(child) and name.split(".", 1)[0] == stem:
                summary = summaries.get(child) or ""
                if summary:
                    return summary
    return ""


def listing_summary(children: list[str]) -> str:
    """Say how much a directory holds and name the first of it."""
    directories = sum(1 for child in children if child.endswith("/"))
    files = len(children) - directories
    counts = []
    if files:
        counts.append(f"{files} file{'' if files == 1 else 's'}")
    if directories:
        counts.append(f"{directories} director{'y' if directories == 1 else 'ies'}")
    listed = ", ".join(display_name(child) for child in children[:SUMMARY_ENTITY_LIMIT])
    if len(children) > SUMMARY_ENTITY_LIMIT:
        listed += f", +{len(children) - SUMMARY_ENTITY_LIMIT} more"
    return truncate(f"Holds {' and '.join(counts)}: {listed}", MAX_SUMMARY_LENGTH)


def auto_summary(
    directory: str,
    children: list[str],
    summaries: dict[str, str],
    description: str = "",
) -> str:
    """Summarize a directory without a model."""
    if directory == ROOT_ID and description:
        return truncate(description, MAX_SUMMARY_LENGTH)
    return landing_summary(children, summaries) or listing_summary(children)


def refresh_landings(cursor: Cursor, project: str, file_ids: list[str]) -> int:
    """Rewrite the summary of each directory one of these files is the landing of.

    For a run that read files again and added or removed none: the directories
    and their listings are unchanged, and only a README, `__init__` or index
    file carries its summary up. Returns the directories rewritten.
    """
    parents = sorted({parent_of(one) for one in file_ids if is_landing(one)})
    if not parents:
        return 0
    cursor.execute(
        """
        SELECT e.source_id, e.target_id, COALESCE(n.summary, '')
          FROM edges AS e
          LEFT JOIN nodes AS n
            ON n.project = e.project AND n.id = e.target_id AND n.type = 'file'
         WHERE e.project = %s AND e.source_id = ANY(%s)
           AND e.metadata ->> 'source' = %s;
        """,
        (project, parents, EDGE_SOURCE),
    )
    children: dict[str, list[str]] = {}
    summaries: dict[str, str] = {}
    for directory, child, summary in cursor.fetchall():
        children.setdefault(str(directory), []).append(str(child))
        summaries[str(child)] = str(summary)
    cursor.execute(
        "SELECT COALESCE(description, '') FROM projects WHERE name = %s;",
        (project,),
    )
    row = cursor.fetchone()
    description = str(row[0]) if row else ""
    found = sorted(children)
    cursor.execute(
        """
        UPDATE nodes AS n SET summary = u.summary
          FROM UNNEST(%s::text[], %s::text[]) AS u (id, summary)
         WHERE n.project = %s AND n.id = u.id AND n.type = %s
           AND COALESCE(n.metadata ->> 'summary_source', 'auto') = 'auto'
           AND n.summary IS DISTINCT FROM u.summary
        RETURNING n.id;
        """,
        (
            found,
            [
                auto_summary(
                    one,
                    sorted(children[one], key=lambda c: (not c.endswith("/"), c)),
                    summaries,
                    description,
                )
                for one in found
            ],
            project,
            DIRECTORY,
        ),
    )
    mark_described(cursor, project, [str(row[0]) for row in cursor.fetchall()])
    return len(found)


def mark_described(cursor: Cursor, project: str, directories: list[str]) -> None:
    """Owe what a new summary of these directories changes: vectors and listings."""
    above = {parent_of(one) for one in directories if one != ROOT_ID}
    owedwork.mark(cursor, project, owedwork.SUMMARY, {*directories, *above})
    owedwork.mark(cursor, project, owedwork.SUMMARY_VECTORS, directories)


def rebuild(cursor: Cursor, project: str) -> int:
    """Rewrite a project's directory nodes and their edges. Returns the count."""
    cursor.execute(
        """
        SELECT id, COALESCE(summary, '') FROM nodes
         WHERE project = %s AND type = 'file' AND file_path IS NOT NULL;
        """,
        (project,),
    )
    summaries = {str(node_id): str(summary) for node_id, summary in cursor.fetchall()}
    tree = plan_tree(list(summaries))

    cursor.execute(
        "SELECT COALESCE(description, '') FROM projects WHERE name = %s;",
        (project,),
    )
    row = cursor.fetchone()
    description = str(row[0]) if row else ""

    cursor.execute(
        "DELETE FROM nodes WHERE project = %s AND type = %s "
        "AND NOT (id = ANY(%s)) RETURNING id;",
        (project, DIRECTORY, list(tree)),
    )
    drop_dependents(cursor, project)
    directories = list(tree)
    pairs = [(parent, child) for parent in directories for child in tree[parent]]
    sources = [pair[0] for pair in pairs]
    targets = [pair[1] for pair in pairs]
    # Only the edges the tree no longer has: a run that moved no file keeps them.
    cursor.execute(
        """
        DELETE FROM edges AS e
         WHERE e.project = %s AND e.metadata ->> 'source' = %s
           AND NOT EXISTS (
                 SELECT 1
                   FROM UNNEST(%s::text[], %s::text[]) AS u (source_id, target_id)
                  WHERE u.source_id = e.source_id AND u.target_id = e.target_id
               )
        RETURNING e.source_id;
        """,
        (project, EDGE_SOURCE, sources, targets),
    )
    relisted = {str(row[0]) for row in cursor.fetchall()}
    if not tree:
        return 0

    cursor.execute(
        """
        INSERT INTO nodes (project, id, name, type, summary, metadata)
        SELECT %s, u.id, u.name, 'directory', u.summary,
               JSONB_BUILD_OBJECT('summary_source', 'auto', 'source', 'hierarchy')
          FROM UNNEST(%s::text[], %s::text[], %s::text[]) AS u (id, name, summary)
        ON CONFLICT (project, id) DO UPDATE SET
            name = EXCLUDED.name,
            type = EXCLUDED.type,
            summary = CASE
                WHEN COALESCE(nodes.metadata ->> 'summary_source', 'auto')
                     = 'auto'
                THEN EXCLUDED.summary
                ELSE nodes.summary
            END
        WHERE nodes.name IS DISTINCT FROM EXCLUDED.name
           OR nodes.type IS DISTINCT FROM EXCLUDED.type
           OR (COALESCE(nodes.metadata ->> 'summary_source', 'auto') = 'auto'
               AND nodes.summary IS DISTINCT FROM EXCLUDED.summary)
        RETURNING id;
        """,
        (
            project,
            directories,
            [
                truncate(
                    project if directory == ROOT_ID else display_name(directory),
                    MAX_NAME_LENGTH,
                )
                for directory in directories
            ],
            [
                auto_summary(directory, tree[directory], summaries, description)
                for directory in directories
            ],
        ),
    )
    described = [str(row[0]) for row in cursor.fetchall()]
    cursor.execute(
        """
        INSERT INTO edges (
            project, source_id, target_id, relation_type, metadata
        )
        SELECT %s, u.source_id, u.target_id, 'contains',
               '{"source": "hierarchy"}'::JSONB
          FROM UNNEST(%s::text[], %s::text[]) AS u (source_id, target_id)
        ON CONFLICT DO NOTHING
        RETURNING source_id;
        """,
        (project, sources, targets),
    )
    relisted |= {str(row[0]) for row in cursor.fetchall()}
    owedwork.mark(cursor, project, owedwork.SUMMARY, relisted)
    mark_described(cursor, project, described)
    return len(directories)

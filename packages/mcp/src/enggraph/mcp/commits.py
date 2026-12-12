"""The newest commit a node shows in an answer, read from what is kept.

A node without a valid one is owed to the loop that asks its agent, and the
answer goes out without waiting: the next lookup shows it.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from enggraph.core import gitlinks

Key = tuple[str, str]


def look(keys: Iterable[Key]) -> dict[str, gitlinks.Found]:
    """Look up every (project, node id), one query per project."""
    by_project: dict[str, list[str]] = {}
    for project, node_id in keys:
        by_project.setdefault(project, []).append(node_id)
    return {
        project: gitlinks.lookup(project, node_ids)
        for project, node_ids in by_project.items()
    }


def shown(found: dict[str, gitlinks.Found], key: Key) -> str | None:
    """Return the commit one node shows, or None."""
    one = found.get(key[0])
    return None if one is None else one.shown.get(key[1])


def owe(found: dict[str, gitlinks.Found], keys: Iterable[Key]) -> None:
    """Owe the files of the nodes an answer carries that showed no commit."""
    by_project: dict[str, set[str]] = {}
    for project, node_id in keys:
        one = found.get(project)
        if one is None:
            continue
        paths = by_project.setdefault(project, set())
        if node_id in one.owed:
            paths.add(one.owed[node_id])
    for project, paths in by_project.items():
        gitlinks.owe(project, paths, found[project].head_unknown)


def key_of(row: dict[str, Any], project: str | None, id_key: str) -> Key | None:
    """Return a row's (project, node id), or None when it names no node."""
    node_id = row.get(id_key)
    owner = row.get("project") or project
    if isinstance(owner, str) and isinstance(node_id, str):
        return owner, node_id
    return None


def annotate(
    rows: Iterable[dict[str, Any]], project: str | None, id_key: str = "id"
) -> None:
    """Give every row naming a node its commit, and owe the ones that have none."""
    listed = [(row, key_of(row, project, id_key)) for row in rows]
    keys = [key for _, key in listed if key is not None]
    if not keys:
        return
    found = look(keys)
    for row, key in listed:
        commit = None if key is None else shown(found, key)
        if commit is not None:
            row["commit"] = commit
    owe(found, keys)

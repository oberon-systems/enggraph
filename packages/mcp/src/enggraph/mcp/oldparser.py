"""Say which files of an answer an older parser read, and have them read again.

A parser that changed reads nothing by itself: a file is queued the first time
an answer is built from it, and that answer says it still shows the old reading.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from enggraph.core import jsjson
from enggraph.core.identifiers import owner_path
from enggraph.mcp import provenance, worker

LOG = logging.getLogger(__name__)

MAX_FILES = 200
KEYS = ("file_path", "id", "node_id", "source_id", "target_id")
QUEUED = (
    "An older parser read these files, so what this answer says of them may be "
    "incomplete. They are queued to be read again: repeat the call in a minute "
    "for the current reading."
)
NOT_QUEUED = (
    "An older parser read these files, so what this answer says of them may be "
    "incomplete. Indexing is switched off for the project, so they were not "
    "queued to be read again."
)


def collect(value: Any, project: str | None, found: dict[str, set[str]]) -> None:  # noqa: ANN401
    """Gather the files an answer names, under the project each belongs to."""
    if isinstance(value, list):
        for one in value:
            collect(one, project, found)
        return
    if not isinstance(value, dict):
        return
    own = value.get("project")
    project = own if isinstance(own, str) else project
    if project is not None:
        for key in KEYS:
            named = value.get(key)
            if isinstance(named, str) and named and not named.endswith("/"):
                found.setdefault(project, set()).add(owner_path(named))
    for one in value.values():
        collect(one, project, found)


def asked(found: dict[str, set[str]]) -> dict[str, list[str]]:
    """Cut what is asked about to MAX_FILES over every project."""
    left = MAX_FILES
    files: dict[str, list[str]] = {}
    for project, paths in sorted(found.items()):
        if left <= 0:
            break
        files[project] = sorted(paths)[:left]
        left -= len(files[project])
    return files


def mark(result: dict[str, Any], project: str | None) -> dict[str, Any]:
    """Add a note to an answer built from files an older parser read.

    Never raises: an answer without the note is still the answer.
    """
    if result.get("isError") or not worker.worker_configured():
        return result
    try:
        found: dict[str, set[str]] = {}
        for one in result["content"]:
            text = one["text"]
            if text[:1] in ("{", "["):
                collect(json.loads(text), project, found)
        files = asked(found)
        old = worker.outdated_files(files) if files else {}
    except Exception as error:  # noqa: BLE001 - see above
        LOG.info("Could not ask which files an older parser read: %s", error)
        return result
    if not old:
        return result
    notes = [
        {
            "project": name,
            "files": held["files"],
            "note": QUEUED if held.get("queued") else NOT_QUEUED,
        }
        for name, held in sorted(old.items())
    ]
    text = jsjson.dumps(provenance.stamp({"old_parser": notes}), 2)
    return {**result, "content": [*result["content"], {"type": "text", "text": text}]}

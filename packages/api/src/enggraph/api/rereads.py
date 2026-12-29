"""Files an older parser read, read again once somebody asks for them.

A parser that changed queues nothing by itself: most of a tree is never asked
about, and reading all of it again costs hours. The MCP server names the files
an answer was built from, the ones an older parser read are queued here, and
one thread reads them a few at a time.
"""

from __future__ import annotations

import logging
import posixpath
import threading

import valkey
from psycopg2.extensions import cursor as Cursor

from enggraph.api import indexjobs, schedule
from enggraph.core import features, queue, trees
from enggraph.core.config import FEATURE_INDEXING, INDEX_LOCK_SECONDS
from enggraph.core.storage import (
    get_db_connection,
    get_link_revision,
    parsed_revisions,
)

LOG = logging.getLogger(__name__)

TICK_SECONDS = 5
FILES_PER_BATCH = 50
# No index job has this id: the lock is held, and no run is listed as going.
LOCK_ID = 0


def asked_key(project: str) -> str:
    """Return the key of the files of a project waiting to be read again."""
    return queue.key("index", "asked", project)


def outdated(cursor: Cursor, project: str, rel_paths: list[str]) -> list[str]:
    """Return which of these files an older parser read."""
    # Imported here: this pulls in the whole tree-sitter stack.
    from enggraph.indexer import codegraph
    from enggraph.indexer.discovery import parse_name

    stored = parsed_revisions(cursor, project, rel_paths)
    if not stored:
        return []
    linked_by = get_link_revision(cursor, project)
    tree = trees.of(project)
    served = tree.available()
    old: list[str] = []
    for rel_path, revision in sorted(stored.items()):
        # What a script without an extension is read as, only its tree can say.
        if not served and not posixpath.splitext(rel_path)[1]:
            continue
        parse_as = parse_name(tree, rel_path) if served else rel_path
        if codegraph.outdated(parse_as, revision, linked_by):
            old.append(rel_path)
    return old


def ask(cursor: Cursor, project: str, rel_paths: list[str]) -> bool:
    """Queue files to be read again, unless the project is not to be indexed."""
    if not rel_paths:
        return False
    if not features.resolve(cursor, project, FEATURE_INDEXING).enabled:
        return False
    if schedule.resolve(cursor, project).mode == "off":
        return False
    try:
        queue.client().sadd(asked_key(project), *rel_paths)
        queue.client().sadd(queue.key("index", "asked"), project)
    except valkey.ValkeyError:
        LOG.warning("Could not queue %d file(s) of %s", len(rel_paths), project)
        return False
    return True


def take(project: str) -> list[str]:
    """Read one batch of a project's queued files again; return those that were."""
    from enggraph.indexer.indexer import reread_files

    client = queue.client()
    lock = indexjobs.lock_key(project)
    if not client.set(lock, LOCK_ID, nx=True, ex=INDEX_LOCK_SECONDS):
        return []
    finished = threading.Event()
    threading.Thread(
        target=indexjobs.keep_lock,
        args=(project, LOCK_ID, finished),
        name=f"reread-lock-{project}",
        daemon=True,
    ).start()
    try:
        paths = sorted(client.spop(asked_key(project), FILES_PER_BATCH) or [])
        if not paths:
            client.srem(queue.key("index", "asked"), project)
            return []
        done = reread_files(project, paths)
        LOG.info(
            "%s: %d of %d file(s) an older parser read are read again",
            project,
            len(done),
            len(paths),
        )
        return done
    finally:
        finished.set()
        indexjobs.renew_lock(project, LOCK_ID, 0)


class RereadLoop:
    """The tick loop over the projects with files waiting."""

    def __init__(self) -> None:
        """Start stopped."""
        self._stop = threading.Event()

    def start(self) -> None:
        """Run the loop on a thread of its own."""
        threading.Thread(target=self.run, name="reread-loop", daemon=True).start()

    def stop(self) -> None:
        """Ask the loop to finish."""
        self._stop.set()

    def tick(self) -> None:
        """Read one batch of each project whose tree can be read."""
        for project in sorted(queue.client().smembers(queue.key("index", "asked"))):
            if self._stop.is_set():
                return
            try:
                if trees.of(project).available():
                    take(project)
            except Exception:  # noqa: BLE001 - one project, not all of them
                LOG.exception("Reading files of %s again failed", project)

    def run(self) -> None:
        """Tick until stopped. Nothing here is fatal, as in the scheduler."""
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad tick must not end the loop
                LOG.exception("Reading files again failed")


def check(files: dict[str, list[str]]) -> dict[str, dict[str, object]]:
    """Name the files an older parser read, by project, and queue them."""
    found: dict[str, dict[str, object]] = {}
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            for project, rel_paths in sorted(files.items()):
                old = outdated(cursor, project, rel_paths)
                if old:
                    queued = ask(cursor, project, old)
                    found[project] = {"files": old, "queued": queued}
        conn.commit()
    finally:
        conn.close()
    return found

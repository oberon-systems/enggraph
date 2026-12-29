"""The Valkey the queues live in: one client per process, and the key names.

Memory only, with LRU eviction: any key here may be gone on the next read. The
graph is what says which work is owed, so a lost queue costs one sweep, never
a result - results are written to Postgres.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import valkey

from enggraph.core.config import VALKEY_URL

PREFIX = "eg"

LOG = logging.getLogger(__name__)

# A step slower than this is logged with what it was, so a queue that stands
# still says where rather than going quiet.
SLOW_SECONDS = 10.0

_client: valkey.Valkey | None = None
_lock = threading.Lock()


def client() -> valkey.Valkey:
    """Return the process-wide client, connecting on first use."""
    global _client
    with _lock:
        if _client is None:
            _client = valkey.Valkey.from_url(VALKEY_URL, decode_responses=True)
        return _client


def use(replacement: valkey.Valkey | None) -> None:
    """Swap the client, for the suite's in-process server."""
    global _client
    with _lock:
        _client = replacement


def now() -> float:
    """Wall-clock seconds, the unit every lease and deadline is kept in."""
    return time.time()


def key(*parts: object) -> str:
    """Join a key under the common prefix."""
    return ":".join((PREFIX, *(str(part) for part in parts)))


def scan(pattern: str) -> Iterator[str]:
    """Yield every key matching a pattern, without blocking the server."""
    yield from client().scan_iter(match=pattern, count=500)


def forget_project(project: str) -> int:
    """Drop every queue key of one project. Returns how many went."""
    names = [
        *scan(key("embed", project, "*")),
        *scan(key("stats", "*", project)),
        *scan(key("cov", project)),
        key("sum", "opened", project),
        key("sum", "idle", project),
        *scan(key("cleared", "*", project)),
        key("index", "running", project),
        key("index", "asked", project),
        *(key("git", part, project) for part in ("head", "files", "off")),
    ]
    client().srem(key("git", "projects"), project)
    client().srem(key("git", "heads"), project)
    client().srem(key("index", "asked"), project)
    client().hdel(key("index", "dirty"), project)
    running = client().hget(key("sum", "running"), project)
    if running:
        names.extend(scan(key("sum", "job", running) + "*"))
        client().hdel(key("sum", "running"), project)
    return int(client().delete(*names)) if names else 0


def projects_with_keys() -> set[str]:
    """Return the projects any embedding key or gauge is kept for."""
    found: set[str] = set()
    for name in scan(key("embed", "*")):
        parts = name.split(":")
        if len(parts) >= 4:
            found.add(parts[2])
    return found


def recount(project: str | None) -> None:
    """Ask the stats loop to recount one project's gauges, or every project's."""
    try:
        if project is None:
            client().set(key("recount", "all"), 1)
        else:
            client().sadd(key("recount"), project)
    except valkey.ValkeyError:
        LOG.warning("Could not ask for a recount of %s", project or "every project")


def summaries_changed(project: str) -> None:
    """Tell the embedding loop that any summary of a project may have changed."""
    try:
        client().sadd(key("summaries"), project)
    except valkey.ValkeyError:
        LOG.warning("Could not mark the summaries of %s as changed", project)


def summary_changed(project: str, node_id: str) -> None:
    """Tell the embedding loop that one node's summary changed.

    The listings of the directories above it changed with it, so the project
    has something to describe again.
    """
    try:
        client().sadd(key("embed", project, "summaries"), node_id)
    except valkey.ValkeyError:
        LOG.warning("Could not mark the summary of %s in %s", node_id, project)
    wake_summaries(project)


def nodes_changed(project: str, node_ids: list[str]) -> None:
    """Tell the embedding loop alone that these nodes' summaries changed."""
    if not node_ids:
        return
    try:
        client().sadd(key("embed", project, "summaries"), *node_ids)
    except valkey.ValkeyError:
        LOG.warning("Could not mark %d summaries of %s", len(node_ids), project)


def standing(name: str) -> tuple[str, int] | None:
    """Return a mark's value and the seconds it still holds, None once it is gone."""
    pipe = client().pipeline()
    pipe.get(name)
    pipe.ttl(name)
    value, left = pipe.execute()
    return None if value is None else (str(value), max(0, int(left)))


def producer_cleared(project: str, source: str) -> bool:
    """Report whether what a removed producer wrote was dropped from a project."""
    try:
        return bool(client().exists(key("cleared", source, project)))
    except valkey.ValkeyError:
        LOG.warning("Could not read whether %s was cleared of %s", project, source)
        return False


def mark_producer_cleared(project: str, source: str) -> None:
    """Remember that a project holds nothing of a removed producer any more."""
    try:
        client().set(key("cleared", source, project), 1)
    except valkey.ValkeyError:
        LOG.warning("Could not mark %s as cleared of %s", project, source)


def summaries_idle(project: str) -> bool:
    """Report whether the last look at a project found nothing to describe."""
    try:
        return bool(client().exists(key("sum", "idle", project)))
    except valkey.ValkeyError:
        LOG.warning("Could not read whether %s has anything to describe", project)
        return False


def mark_summaries_idle(project: str, seconds: int) -> None:
    """Remember that a project has nothing to describe, for at most `seconds`."""
    try:
        client().set(key("sum", "idle", project), 1, ex=max(1, seconds))
    except valkey.ValkeyError:
        LOG.warning("Could not mark %s as having nothing to describe", project)


def wake_summaries(project: str | None = None) -> None:
    """Forget that a project, or every project, had nothing to describe."""
    try:
        names = (
            [key("sum", "idle", project)]
            if project is not None
            else list(scan(key("sum", "idle", "*")))
        )
        if names:
            client().delete(*names)
    except valkey.ValkeyError:
        LOG.warning("Could not wake the summaries of %s", project or "every project")


def take_summary_changes(project: str, limit: int) -> set[str]:
    """Take up to `limit` nodes of a project whose summaries changed."""
    try:
        taken = client().spop(key("embed", project, "summaries"), limit)
    except valkey.ValkeyError:
        LOG.warning("Could not read which summaries of %s changed", project)
        return set()
    return set(taken or [])


def take_summaries_changed() -> set[str]:
    """Take the projects whose summaries changed since the last take."""
    pipe = client().pipeline()
    pipe.smembers(key("summaries"))
    pipe.delete(key("summaries"))
    projects, _ = pipe.execute()
    return set(projects)


def owed_recounts() -> tuple[set[str], bool]:
    """Take the projects owed a recount, and whether every one is."""
    pipe = client().pipeline()
    pipe.smembers(key("recount"))
    pipe.get(key("recount", "all"))
    pipe.delete(key("recount"), key("recount", "all"))
    projects, everything, _ = pipe.execute()
    return set(projects), bool(everything)


@contextmanager
def slow(what: str) -> Iterator[None]:
    """Log `what` when it takes longer than SLOW_SECONDS."""
    started = time.monotonic()
    try:
        yield
    finally:
        spent = time.monotonic() - started
        if spent >= SLOW_SECONDS:
            LOG.info("Slow: %s took %.1fs", what, spent)

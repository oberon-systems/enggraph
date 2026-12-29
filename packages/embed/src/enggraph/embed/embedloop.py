"""Drain the embedding queue, slowly, for as long as something answers.

A thread of the worker API, beside the index scheduler, and for the same
reason: the tree is read through here, so this is the process that can read the
file a chunk is cut from.

Everything about this loop is deliberately unhurried. It takes a handful of
files a tick, it stops the moment the feature is switched off, and a server
that is not there is not an error - the files go back in the queue with their
attempt returned and the tick says nothing until something changes.
"""

from __future__ import annotations

import logging
import posixpath
import threading
import time
from typing import NamedTuple

import valkey
from psycopg2.extensions import connection as Connection
from psycopg2.extensions import cursor as Cursor

from enggraph.core import embedjobs, failures, features, queue, trees
from enggraph.core.config import (
    EMBED_BATCH,
    EMBED_CHUNK_CHARS,
    EMBED_CHUNK_OVERLAP_LINES,
    EMBED_LEASE_SECONDS,
    EMBED_MAX_ATTEMPTS,
    EMBED_MODEL,
    EMBED_TASKS_PER_TICK,
    EMBED_TICK_BUDGET_SECONDS,
    EMBED_TICK_SECONDS,
    FEATURE_EMBEDDING,
    LOCK_FILE_NAMES,
    MAX_NODE_ID_LENGTH,
    SETTINGS_PROJECT,
)
from enggraph.core.embedder import Embedder, EmbedError, EmbedRejected, EmbedTimeout
from enggraph.core.identifiers import truncate
from enggraph.core.storage import (
    NodeGone,
    entity_starts,
    existing_nodes,
    get_db_connection,
    list_readable_projects,
    replace_file_embeddings,
    replace_summary_embedding,
    summaries_owed,
)
from enggraph.embed.chunks import Chunk, split

LOG = logging.getLogger(__name__)
# What a file that gave up is stored with; the real text is in the log.
EMBED_FAILED = "embedding the file failed"
EMBED_SLOW = "the embedding server timed out on the file"
EMBED_REJECTED = "the embedding server rejected the file"

# How long a sweep of a project for work nobody enqueued holds. It reads every
# chunk, and an index run enqueues what it changed, so this catches the rest: a
# project switched on late, other chunk settings. Kept across restarts.
SWEEP_EVERY_SECONDS = 21600
# A sweep the database refused is tried again after this long.
SWEEP_RETRY_SECONDS = 300
FORGET_EVERY_SECONDS = 300
# Summaries owed are read this many at a time. A project that owes none is
# asked again once a writer marks it, or after this long in case one did not.
SUMMARY_PREFETCH = 512
SUMMARY_RECHECK_SECONDS = 21600
# A pass reads every summary of the project, so a mark waits this long after
# the last pass: an index run marks a whole project.
SUMMARY_PASS_GAP_SECONDS = 60
# A node marked before its summary committed is asked once more this much later.
SUMMARY_SETTLE_SECONDS = 10


def embed_text(rel_path: str, piece: Chunk) -> str:
    """Return what the model reads for one chunk: its path and entity, then the code.

    The stored chunk stays the raw text, which the lexical half and the snippet read.
    """
    header = rel_path if piece.entity is None else f"{rel_path}\n{piece.entity}"
    return f"{header}\n{piece.text}"


class Target(NamedTuple):
    """Where one project's chunks go, how many at a time, and how they are cut."""

    url: str
    key: str
    batch: int
    chunk_chars: int
    chunk_overlap: int


class EmbedLoop:
    """The tick loop: which projects are on, and which files they owe."""

    def __init__(
        self,
        tick_seconds: int = EMBED_TICK_SECONDS,
        model: str = EMBED_MODEL,
    ) -> None:
        """Take how often to look. Every other answer is in the database."""
        self._tick_seconds = max(1, tick_seconds)
        self._model = model
        self._stop = threading.Event()
        self._budget_seconds = EMBED_TICK_BUDGET_SECONDS
        self._forgot = 0.0
        self._quiet = False
        self._silent = False
        self._embedders: dict[tuple[str, str], Embedder] = {}
        self._owed: dict[str, list[tuple[str, str, int]]] = {}
        self._passes: dict[str, str] = {}
        self._clean_at: dict[str, float] = {}
        self._marked: set[str] = set()
        self._settling: dict[str, dict[str, float]] = {}

    def start(self) -> None:
        """Run the loop on a thread of its own."""
        threading.Thread(target=self.run, name="embed-loop", daemon=True).start()

    def stop(self) -> None:
        """Ask the loop to finish."""
        self._stop.set()

    def run(self) -> None:
        """Tick until stopped. Nothing here is fatal, as in the scheduler."""
        LOG.info(
            "Embedding queue: %d file(s) a claim, up to %ds of work a tick, "
            "polling every %ds when idle",
            EMBED_TASKS_PER_TICK,
            EMBED_TICK_BUDGET_SECONDS,
            self._tick_seconds,
        )
        while True:
            busy = False
            try:
                busy = self.tick()
            except Exception:  # noqa: BLE001 - one bad tick must not end the loop
                LOG.exception("Embedding tick failed")
            if self._stop.wait(0 if busy else self._tick_seconds):
                return

    def tick(self) -> bool:
        """Enqueue what is owed, then embed as much of it as the tick allows."""
        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
                enabled = self._enabled(cursor)
            conn.commit()
            # A project whose server does not answer is neither swept nor
            # drained: asking what it owes scans every chunk it has.
            enabled = {
                project: target
                for project, target in enabled.items()
                if self.embedder_for(target.url, target.key).available()
            }
            if not enabled:
                return False
            self._take_marks()
            # The loop's own pace comes from the global level: a poll
            # interval and a work budget belong to the process rather than to
            # whichever project it is draining.
            with conn.cursor() as cursor:
                pace = features.resolve(cursor, SETTINGS_PROJECT, FEATURE_EMBEDDING)
            self._tick_seconds = max(1, pace.tick_seconds)
            self._budget_seconds = max(5, pace.budget_seconds)

            now = time.monotonic()
            if now - self._forgot >= FORGET_EVERY_SECONDS:
                self._forgot = now
                self._forget_gone(conn)
            self._sweep(conn, enabled)
            return self._drain(conn, enabled)
        finally:
            conn.close()

    def _enabled(self, cursor: Cursor) -> dict[str, Target]:
        """Return the projects the queue may work on, each with where to ask.

        A project nothing serves is left out rather than failed: the tree is
        not here, and every file of it would be claimed only to be released.
        """
        enabled: dict[str, Target] = {}
        unread: list[str] = []
        for project, _ in list_readable_projects(cursor):
            if not trees.of(project).available():
                unread.append(project)
                continue
            settled = features.resolve(cursor, project, FEATURE_EMBEDDING)
            if settled.running:
                enabled[project] = Target(
                    settled.server_url,
                    settled.server_key,
                    settled.batch,
                    settled.chunk_chars,
                    settled.chunk_overlap,
                )
        self._say_unread(unread, bool(enabled))
        return enabled

    def _say_unread(self, unread: list[str], some_read: bool) -> None:
        """Say once that no tree can be read, and once that it is over."""
        silent = bool(unread) and not some_read
        if silent and not self._silent:
            LOG.warning(
                "No project is readable, so nothing is embedded: no agent serves %s",
                ", ".join(sorted(unread)),
            )
        elif self._silent and not silent:
            LOG.info("Projects are readable again")
        self._silent = silent

    def _forget_gone(self, conn: Connection) -> None:
        """Drop the queue keys of projects that were renamed or dropped."""
        with conn.cursor() as cursor:
            known = {project for project, _ in list_readable_projects(cursor)}
        conn.commit()
        for project in queue.projects_with_keys() - known:
            LOG.info("Forgetting the queue of %s: no such project", project)
            queue.forget_project(project)

    def _sweep(self, conn: Connection, enabled: dict[str, Target]) -> None:
        """Enqueue the files without vectors of each project not swept lately."""
        for project, target in sorted(enabled.items()):
            version = embedjobs.version_of(self._model, target.chunk_chars)
            if embedjobs.swept(project, version):
                continue
            embedjobs.mark_swept(project, version, SWEEP_EVERY_SECONDS)
            try:
                with conn.cursor() as cursor:
                    written = embedjobs.enqueue_project(
                        cursor, project, self._model, target.chunk_chars
                    )
                conn.commit()
            except Exception:  # noqa: BLE001 - one project must not stop the rest
                conn.rollback()
                LOG.exception("Could not queue %s for embedding", project)
                embedjobs.mark_swept(project, version, SWEEP_RETRY_SECONDS)
                continue
            if written:
                LOG.info("Queued %d file(s) of %s for embedding", written, project)

    def _drain(self, conn: Connection, enabled: dict[str, Target]) -> bool:
        """Embed for as long as there is work, or until the tick is spent.

        Claim, embed, claim again: a fixed handful per tick and then a sleep
        made a server that answers in milliseconds sit idle between batches,
        and a large project would have taken days at twelve files a minute.
        The budget is what keeps the switches from going unread while a big
        queue drains.
        """
        deadline = time.monotonic() + self._budget_seconds
        live = dict(enabled)
        while live and time.monotonic() < deadline and not self._stop.is_set():
            # Claimed a project at a time, because the batch is a per-project
            # setting: that is how one project is given more of the machine
            # than another.
            for project, target in sorted(live.items()):
                embedder = self.embedder_for(target.url, target.key)
                if not embedder.available():
                    del live[project]
                    continue
                with queue.slow(f"claiming {project}"):
                    tasks = embedjobs.claim(
                        [project], target.batch, EMBED_LEASE_SECONDS
                    )
                if not tasks:
                    if not self.embed_summaries(conn, embedder, project, target.batch):
                        del live[project]
                    continue
                for index, task in enumerate(tasks):
                    try:
                        with queue.slow(f"embedding {task['file_path']} of {project}"):
                            done = self.embed_file(conn, embedder, task, target)
                    except Exception as error:  # noqa: BLE001 - one file, not all
                        LOG.exception("Embedding %s failed", task["file_path"])
                        conn.rollback()
                        # A code and an id: the failures list is read by clients.
                        said = failures.hidden(LOG, EMBED_FAILED, error)
                        self._settle(conn, task, error=said)
                        done = True
                    if not done:
                        # This server stopped answering: the rest of the claim
                        # goes back now, and other servers' projects carry on.
                        for rest in tasks[index + 1 :]:
                            embedjobs.release(rest)
                        del live[project]
                        break
                # One batch of summaries a round, or a long file queue starves them.
                if project in live:
                    self.embed_summaries(conn, embedder, project, target.batch)
        return bool(live) and not self._stop.is_set()

    def embedder_for(self, url: str, key: str) -> Embedder:
        """Return the client for one server, the same one every tick."""
        if (url, key) not in self._embedders:
            self._embedders[(url, key)] = Embedder(stored_url=url, stored_key=key)
        return self._embedders[(url, key)]

    def embed_file(
        self,
        conn: Connection,
        embedder: Embedder,
        task: dict,
        target: Target | None = None,
    ) -> bool:
        """Embed one file. False means no server answered and the drain stops."""
        cut = target or Target("", "", 1, EMBED_CHUNK_CHARS, EMBED_CHUNK_OVERLAP_LINES)
        project = task["project"]
        rel_path = task["file_path"]
        node_id = truncate(rel_path, MAX_NODE_ID_LENGTH)
        with conn.cursor() as cursor:
            known = existing_nodes(cursor, project, [node_id])
        conn.commit()
        if not known:
            # Queued before an index run dropped it: nothing would hold a vector.
            embedjobs.drop_task(project, rel_path)
            return True
        # A lock file is done as an empty one is: its pins are nodes, and its
        # text would only crowd vector search.
        locked = posixpath.basename(rel_path).lower() in LOCK_FILE_NAMES
        text, reason = ("", "") if locked else trees.of(project).read(rel_path)
        if text is None:
            self._settle(conn, task, error=f"{rel_path} is {reason}")
            return True

        with conn.cursor() as cursor:
            entities = entity_starts(cursor, project, rel_path)
        conn.commit()
        pieces = split(text, cut.chunk_chars, cut.chunk_overlap, entities)
        if not pieces:
            # An empty file is done, not failed: there is nothing to embed and
            # nothing about it will change until it is written to.
            if self._store(conn, task, node_id, [], cut.chunk_chars) is not None:
                embedjobs.finish(task, empty=True)
            return True

        try:
            vectors = self._vectors(
                embedder, [embed_text(rel_path, piece) for piece in pieces]
            )
        except (EmbedTimeout, EmbedRejected) as slow:
            # One chunk that cannot be embedded inside the timeout is this
            # file's own problem rather than the configuration's: it counts an
            # attempt and is given up on rather than retried for ever.
            code = EMBED_SLOW if isinstance(slow, EmbedTimeout) else EMBED_REJECTED
            self._settle(conn, task, error=failures.hidden(LOG, code, slow))
            return True
        except EmbedError as refused:
            # Nobody's fault but the configuration's. The file keeps its place
            # in the queue and its attempts, and the reason is said once.
            embedjobs.release(task)
            if not self._quiet:
                LOG.info("%s", refused)
                self._quiet = True
            return False
        self._quiet = False

        rows = [
            (piece.index, piece.start_line, piece.end_line, piece.text, vector)
            for piece, vector in zip(pieces, vectors, strict=True)
        ]
        written = self._store(conn, task, node_id, rows, cut.chunk_chars)
        if written is None:
            return True
        embedjobs.finish(task)
        LOG.debug("Embedded %s of %s in %d chunk(s)", rel_path, project, written)
        return True

    def _store(
        self,
        conn: Connection,
        task: dict,
        node_id: str,
        rows: list[tuple[int, int, int, str, list[float]]],
        chunk_chars: int,
    ) -> int | None:
        """Write one file's chunks; None when an index run took the file away."""
        try:
            with conn.cursor() as cursor:
                written = replace_file_embeddings(
                    cursor,
                    task["project"],
                    node_id,
                    task["content_hash"],
                    self._model,
                    rows,
                    chunk_chars,
                )
            conn.commit()
        except NodeGone:
            conn.rollback()
            embedjobs.drop_task(task["project"], task["file_path"])
            return None
        return written

    def embed_summaries(
        self, conn: Connection, embedder: Embedder, project: str, batch: int
    ) -> int:
        """Embed a batch of node summaries once the files are done. Returns count."""
        owed = self._next_summaries(conn, project, max(1, batch))
        if not owed:
            return 0
        try:
            vectors = self._vectors(
                embedder, [f"{node_id}\n{summary}" for node_id, summary, _ in owed]
            )
        except EmbedError as refused:
            if not self._quiet:
                LOG.info("Summaries of %s: %s", project, refused)
                self._quiet = True
            return 0
        self._quiet = False
        try:
            with conn.cursor() as cursor:
                for (node_id, summary, line), vector in zip(owed, vectors, strict=True):
                    replace_summary_embedding(
                        cursor, project, node_id, summary, self._model, line, vector
                    )
            conn.commit()
        except NodeGone:
            # An index run replaced the nodes the buffer names; read them again.
            conn.rollback()
            self._owed.pop(project, None)
            self._passes[project] = ""
            LOG.info("Summaries of %s changed under the buffer; rereading", project)
            return 0
        LOG.debug("Embedded %d summaries of %s", len(owed), project)
        return len(owed)

    def _next_summaries(
        self, conn: Connection, project: str, batch: int
    ) -> list[tuple[str, str, int]]:
        """Take a batch of owed summaries from the buffer, refilling it when empty.

        The nodes a writer marked come first; a pass over the whole project
        only once it is marked as a whole or its recheck is due.
        """
        buffered = self._owed.get(project) or self._changed(conn, project)
        if not buffered:
            if not self._pass_open(project):
                return []
            with conn.cursor() as cursor:
                buffered = summaries_owed(
                    cursor,
                    project,
                    self._model,
                    SUMMARY_PREFETCH,
                    self._passes[project],
                )
            conn.commit()
            if len(buffered) < SUMMARY_PREFETCH:
                del self._passes[project]
                self._clean_at[project] = time.monotonic()
                if project not in self._marked:
                    queue.client().set(
                        self._clean_key(project),
                        self._model,
                        ex=SUMMARY_RECHECK_SECONDS,
                    )
            else:
                self._passes[project] = buffered[-1][0]
            if not buffered:
                return []
        self._owed[project] = buffered[batch:]
        return buffered[:batch]

    def _changed(self, conn: Connection, project: str) -> list[tuple[str, str, int]]:
        """Read the owed summaries among the nodes a writer marked."""
        now = time.monotonic()
        waiting = self._settling.setdefault(project, {})
        again = {
            node for node, at in waiting.items() if now - at >= SUMMARY_SETTLE_SECONDS
        }
        fresh = queue.take_summary_changes(project, SUMMARY_PREFETCH)
        asked = fresh | again
        if not asked:
            return []
        for node in again:
            del waiting[node]
        with conn.cursor() as cursor:
            owed = summaries_owed(
                cursor, project, self._model, len(asked), among=sorted(asked)
            )
        conn.commit()
        for node in fresh - {row[0] for row in owed}:
            waiting[node] = now
        return owed

    def _take_marks(self) -> None:
        """Collect the projects whose summaries a writer changed."""
        try:
            marked = queue.take_summaries_changed()
            for project in marked:
                queue.client().delete(self._clean_key(project))
            self._marked |= marked
        except valkey.ValkeyError:
            LOG.warning("Could not read which summaries changed")

    def _clean_key(self, project: str) -> str:
        return queue.key("embed", project, "clean")

    def _recall_clean(self, project: str) -> None:
        """Take over the last pass of an earlier process, by this model."""
        held = queue.standing(self._clean_key(project))
        if held is not None and held[0] == self._model:
            age = SUMMARY_RECHECK_SECONDS - held[1]
            self._clean_at[project] = time.monotonic() - age

    def _pass_open(self, project: str) -> bool:
        """Say whether a project's owed summaries are to be read now.

        A pass runs from the first id to the last, and starts when a writer
        marked the project, when it was never read, or once the recheck is due.
        """
        if project in self._passes:
            return True
        if project not in self._clean_at:
            self._recall_clean(project)
        clean_at = self._clean_at.get(project)
        if clean_at is not None:
            idle = time.monotonic() - clean_at
            if idle < SUMMARY_PASS_GAP_SECONDS:
                return False
            if project not in self._marked and idle < SUMMARY_RECHECK_SECONDS:
                return False
        self._marked.discard(project)
        self._passes[project] = ""
        return True

    def _vectors(self, embedder: Embedder, texts: list[str]) -> list[list[float]]:
        """Embed every chunk of a file, a batch at a time."""
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH):
            vectors.extend(embedder.embed(texts[start : start + EMBED_BATCH]))
        return vectors

    def _settle(self, conn: Connection, task: dict, error: str) -> None:
        """Record a file this loop cannot embed, and stop retrying it."""
        with conn.cursor() as cursor:
            embedjobs.fail(cursor, task, error, EMBED_MAX_ATTEMPTS)
        conn.commit()
        LOG.info("Not embedding %s: %s", task["file_path"], error)


def main() -> None:
    """Drain the embedding queue as a service of its own."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    EmbedLoop().run()


if __name__ == "__main__":
    main()

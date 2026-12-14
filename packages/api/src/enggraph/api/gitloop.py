"""Fill the newest commit of the nodes lookups asked about, one file at a time.

Runs where the agents' sockets are held. A lookup owes files in Valkey and goes
on without waiting; this loop asks each file's agent for one blame and keeps a
hash per node. A tree being indexed is left alone until its run ends.
"""

from __future__ import annotations

import logging
import queue as threads
import threading

import psycopg2
import valkey

from enggraph.api import agenthub, indexjobs
from enggraph.core import gitlinks, queue, trees

LOG = logging.getLogger(__name__)

IDLE_SECONDS = 1.0
FAILED_SECONDS = 10.0
# Said of the file, so asking again before it changes answers the same.
FILE_CODES = frozenset(
    {"denied", "outside", "over the size limit", "unreadable", "git_failed", "bad_args"}
)


class GitLoop:
    """Read HEADs that moved first, then one owed file of each project per pass."""

    def __init__(self) -> None:
        """Start with nothing heard."""
        self._stop = threading.Event()
        self._moved: threads.SimpleQueue[tuple[str, str]] = threads.SimpleQueue()

    def start(self) -> None:
        """Run the loop on a thread of its own."""
        threading.Thread(target=self.run, name="git-loop", daemon=True).start()

    def stop(self) -> None:
        """Ask the loop to finish."""
        self._stop.set()

    def heard(self, agent_id: str, export: str) -> None:
        """Take a HEAD that moved, on the event loop: the work is the thread's."""
        self._moved.put((agent_id, export))

    def run(self) -> None:
        """Forget every HEAD kept before, then work until stopped."""
        unsubscribe = agenthub.HUB.on_moved(self.heard)
        try:
            while not self._stop.is_set():
                try:
                    self.forget_heads()
                    break
                except (valkey.ValkeyError, OSError) as error:
                    LOG.warning("The commits wait for Valkey: %s", error)
                    self._stop.wait(FAILED_SECONDS)
            while not self._stop.is_set():
                try:
                    worked = self.tick()
                except (psycopg2.Error, valkey.ValkeyError, OSError) as error:
                    LOG.warning("The commits stopped for a while: %s", error)
                    self._stop.wait(FAILED_SECONDS)
                    continue
                if not worked:
                    self._stop.wait(IDLE_SECONDS)
        finally:
            unsubscribe()

    def forget_heads(self) -> None:
        """Drop the HEADs another process kept: one may have moved since."""
        names = list(queue.scan(gitlinks.head_key("*")))
        if names:
            queue.client().delete(*names)

    def tick(self) -> bool:
        """Take what moved, read the HEADs owed, then one file of each project."""
        worked = False
        while not self._moved.empty():
            agent_id, export = self._moved.get()
            for project in trees.bound_to(agent_id, export):
                gitlinks.moved(project)
                worked = True
        client = queue.client()
        while (project := client.spop(gitlinks.HEADS_KEY)) is not None:
            self.read_head(str(project))
            worked = True
        for project in sorted(client.smembers(gitlinks.PROJECTS_KEY)):
            if client.exists(indexjobs.lock_key(project)):
                continue
            path = client.spop(gitlinks.files_key(project))
            if path is None:
                client.srem(gitlinks.PROJECTS_KEY, project)
                continue
            self.fill(project, str(path))
            worked = True
        return worked

    def refused(self, project: str, refusal: trees.TreeRefused) -> bool:
        """Turn a tree off that cannot run git; say whether it was the tree."""
        if refusal.code in gitlinks.TREE_CODES:
            LOG.info("No commits for %s: %s", project, refusal.code)
            gitlinks.turn_off(project)
            return True
        return False

    def read_head(self, project: str) -> None:
        """Ask the agent where HEAD is now."""
        try:
            answer = trees.of(project).git_blame()
        except trees.TreeRefused as refusal:
            if not self.refused(project, refusal):
                LOG.info("No HEAD for %s: %s", project, refusal.code)
                if refusal.code in FILE_CODES:
                    gitlinks.turn_off(project, gitlinks.REFUSED_SECONDS)
            return
        except trees.TreeUnavailable as gone:
            LOG.debug("No HEAD for %s: %s", project, gone)
            return
        gitlinks.keep_head(project, answer.get("head"))

    def fill(self, project: str, path: str) -> None:
        """Blame one file once and keep the newest commit of each of its nodes."""
        file_hash, nodes, bare = gitlinks.spans(project, path)
        if file_hash is None:
            return
        # Kept failed, so a lookup does not ask again for what has no line to blame.
        lineless = [(node_id, gitlinks.FAILED, None) for node_id in bare]
        if not nodes:
            gitlinks.write(project, file_hash, gitlinks.known_head(project), lineless)
            return
        ranges = [(first, last) for _, first, last in nodes]
        try:
            answer = trees.of(project).git_blame(path, ranges)
        except trees.TreeRefused as refusal:
            if not self.refused(project, refusal) and refusal.code in FILE_CODES:
                failed = [(node_id, gitlinks.FAILED, None) for node_id, _, _ in nodes]
                head = gitlinks.known_head(project)
                gitlinks.write(project, file_hash, head, failed + lineless)
            return
        except trees.TreeUnavailable as gone:
            LOG.debug("No commits for %s of %s: %s", path, project, gone)
            return
        head = answer.get("head")
        head = head if isinstance(head, str) else None
        gitlinks.keep_head(project, head)
        states = gitlinks.states_of(nodes, answer)
        gitlinks.write(project, file_hash, head, states + lineless)

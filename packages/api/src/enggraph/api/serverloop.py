"""Ask the model servers whether they are there, whatever the queues do.

A queue tells what its server did only while it dials it. Paused or with
nothing to do it dials nobody, and the last answer stayed on the dashboard
for hours after the server was gone.
"""

from __future__ import annotations

import logging
import threading
import urllib.error
from datetime import UTC, datetime

from enggraph.core import features, serverstate
from enggraph.core.config import (
    EMBED_PROBE_SECONDS,
    FEATURE_EMBEDDING,
    FEATURE_SUMMARIZE,
    PROBE_TIMEOUTS,
)
from enggraph.core.dial import request_json
from enggraph.core.embedder import primary
from enggraph.core.llamachat import candidates
from enggraph.core.storage import get_db_connection, list_readable_projects

LOG = logging.getLogger(__name__)

HEALTH_PATH = "/health"
SILENT = "does not answer"


def servers() -> set[tuple[str, str]]:
    """Return the (feature, address) pairs of the enabled projects, paused or not."""
    found: set[tuple[str, str]] = set()
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            for project, _ in list_readable_projects(cursor):
                vectors = features.resolve(cursor, project, FEATURE_EMBEDDING)
                if vectors.enabled:
                    found.add((FEATURE_EMBEDDING, primary(vectors.server_url)))
                chat = features.resolve(cursor, project, FEATURE_SUMMARIZE)
                if chat.enabled:
                    urls = candidates(chat.server_url)
                    found.update((FEATURE_SUMMARIZE, url) for url in urls)
        conn.commit()
    finally:
        conn.close()
    return {(kind, url) for kind, url in found if url}


def fresh(state: dict[str, str | None], seconds: int) -> bool:
    """Whether a queue or a probe has heard of the server lately."""
    checked = state["checked_at"]
    if checked is None:
        return False
    age = datetime.now(UTC) - datetime.fromisoformat(checked)
    return age.total_seconds() < seconds


def probe(kind: str, url: str) -> None:
    """Dial one server and record whether it is there.

    An error status is an answer, and a slow one is a server at work. A server
    that refused its queue stays down: being there does not take that back.
    """
    try:
        request_json(f"{url}{HEALTH_PATH}", None, PROBE_TIMEOUTS)
    except TimeoutError:
        LOG.debug("%s is there and busy", url, exc_info=True)
    except (urllib.error.HTTPError, ValueError):
        LOG.debug("%s answered the probe with no health", url, exc_info=True)
    except OSError as error:
        serverstate.record(kind, url, f"{SILENT}: {error}")
        return
    last = serverstate.read(kind, url)
    refused = last["state"] == serverstate.DOWN and SILENT not in last["reason"]
    if not refused:
        serverstate.record(kind, url)


class ServerLoop:
    """Probe every server nobody has dialled for a while."""

    def __init__(self, every: int = EMBED_PROBE_SECONDS) -> None:
        """Take how long an answer is trusted, which is also the pace."""
        self._every = max(5, every)
        self._stop = threading.Event()

    def start(self) -> None:
        """Run the loop on a thread of its own."""
        threading.Thread(target=self.run, name="server-loop", daemon=True).start()

    def stop(self) -> None:
        """Ask the loop to finish."""
        self._stop.set()

    def tick(self) -> None:
        """Probe the servers whose last answer is old."""
        for kind, url in sorted(servers()):
            if not fresh(serverstate.read(kind, url), self._every):
                probe(kind, url)

    def run(self) -> None:
        """Probe until stopped. A failed pass is tried again at the next one."""
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad pass must not end the loop
                LOG.exception("Probing the model servers failed")
            if self._stop.wait(self._every):
                return

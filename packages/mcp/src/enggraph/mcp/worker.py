"""Ask the worker API, which holds every tree, for what this server cannot read."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

from enggraph.core.failures import Refusal

if TYPE_CHECKING:
    from enggraph.mcp.deadline import Deadline

LOG = logging.getLogger(__name__)

WORKER_API_URL = os.environ.get("WORKER_API_URL", "").removesuffix("/")
WORKER_API_TOKEN = os.environ.get("WORKER_API_TOKEN", "")

RANGES_TIMEOUT = 10
# Above the worker API's GREP_SECONDS, which it answers within with what it has.
GREP_TIMEOUT = 150
DROP_TIMEOUT = 600
# An answer waits this long at most to learn what an older parser read.
PARSED_TIMEOUT = 3
MAX_RANGES = 200
URI_SAFE = "-_.!~*'()"


def worker_configured() -> bool:
    """Say whether there is a worker API to ask."""
    return WORKER_API_URL != "" and WORKER_API_TOKEN != ""


def post(path: str, body: Any, timeout: float) -> Any:  # noqa: ANN401
    """Send one request and return the parsed answer, or raise with its text."""
    request = urllib.request.Request(  # noqa: S310
        f"{WORKER_API_URL}{path}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {WORKER_API_TOKEN}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310
            return json.loads(answer.read().decode("utf-8"))
    except urllib.error.HTTPError as refused:
        raise Refusal(refusal_of(path, refused)) from refused


def refusal_of(path: str, refused: urllib.error.HTTPError) -> str:
    """Return the worker API's own sentence for a refusal, or its status alone."""
    body = refused.read().decode("utf-8", errors="replace")
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and refused.code < 500:
        return f"worker API {path}: {detail}"
    LOG.error("worker API %s answered %s: %s", path, refused.code, body[:2000])
    return f"worker API {path} answered {refused.code}"


def read_ranges(
    ranges: list[dict[str, Any]], deadline: Deadline | None = None
) -> list[str | None]:
    """Return the text of each range, None where it cannot be read.

    Never raises: a packet or a search without its snippets is still an answer.
    Past `deadline` no batch is sent, and what is unread stays None.
    """
    if not ranges or not worker_configured():
        return [None for _ in ranges]
    texts: list[str | None] = []
    try:
        for at in range(0, len(ranges), MAX_RANGES):
            if deadline is not None and deadline.expired():
                break
            timeout = (
                RANGES_TIMEOUT
                if deadline is None
                else min(RANGES_TIMEOUT, deadline.remaining())
            )
            batch = ranges[at : at + MAX_RANGES]
            body = post("/content/ranges", {"ranges": batch}, timeout)
            answered = body["ranges"]
            for index in range(len(batch)):
                entry = answered[index] if index < len(answered) else None
                texts.append((entry or {}).get("text"))
    except Exception:  # noqa: BLE001 - an answer without snippets is an answer
        return [None for _ in ranges]
    return texts + [None] * (len(ranges) - len(texts))


def grep_trees(ask: dict[str, Any]) -> dict[str, Any]:
    """Return the lines of the indexed trees matching a pattern."""
    if not worker_configured():
        raise Refusal(
            "No worker API is configured: the trees are read through it, so a "
            "search over their text cannot run"
        )
    return post("/grep", ask, GREP_TIMEOUT)


def outdated_files(files: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
    """Return the files an older parser read, by project, once they are queued."""
    outdated: dict[str, dict[str, Any]] = post(
        "/content/parsed", {"files": files}, PARSED_TIMEOUT
    )["outdated"]
    return outdated


def drop_project(project: str) -> None:
    """Delete a project and every row naming it."""
    if not worker_configured():
        raise Refusal(
            "No worker API is configured: a project is dropped through it, "
            "because it is what names every table the project has rows in"
        )
    name = urllib.parse.quote(project, safe=URI_SAFE)
    post(f"/projects/{name}/drop", {}, DROP_TIMEOUT)

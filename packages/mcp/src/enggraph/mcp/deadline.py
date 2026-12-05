"""Time spent by one tool call, stage by stage, and the time it may still take."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Sequence
from typing import Any, NamedTuple

from psycopg2.errors import QueryCanceled

from enggraph.core import db

LOG = logging.getLogger(__name__)

FALLBACK_SECONDS = 45.0


def configured_seconds() -> float:
    """Read MCP_CONTEXT_DEADLINE_S, falling back when it is not a positive number."""
    raw = os.environ.get("MCP_CONTEXT_DEADLINE_S", "").strip()
    if raw == "":
        return FALLBACK_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        LOG.warning(
            "MCP_CONTEXT_DEADLINE_S=%r is not a positive number; using %s",
            raw,
            FALLBACK_SECONDS,
        )
        return FALLBACK_SECONDS
    return seconds


DEFAULT_SECONDS = configured_seconds()


class DeadlineHit(Exception):
    """A stage ran out of the time its call was given."""

    def __init__(self, stage: str) -> None:
        """Name the stage that was cut."""
        super().__init__(f"deadline reached at {stage}")
        self.stage = stage


class Deadline:
    """The point in time by which one call must answer."""

    def __init__(self, seconds: float = DEFAULT_SECONDS) -> None:
        """Start the clock now."""
        self.seconds = seconds
        self.started = time.monotonic()
        self.ends = self.started + seconds

    def remaining(self) -> float:
        """Return the seconds left, never below zero."""
        return max(self.ends - time.monotonic(), 0.0)

    def expired(self) -> bool:
        """Say whether no time is left."""
        return self.remaining() <= 0.0

    def elapsed(self) -> float:
        """Return the seconds since the start."""
        return time.monotonic() - self.started

    def check(self, stage: str) -> None:
        """Raise DeadlineHit for `stage` when no time is left."""
        if self.expired():
            raise DeadlineHit(stage)

    def bound(self, client: db.Session, stage: str) -> None:
        """Hold the statements of a transaction to the time left."""
        self.check(stage)
        # Zero would switch the timeout off, so the last millisecond still bounds.
        millis = max(math.floor(self.remaining() * 1000), 1)
        client.query(
            "SELECT set_config('statement_timeout', $1, true)", [f"{millis}ms"]
        )

    def note(self, stage: str, holds: str) -> str:
        """Say where the call was cut and what to do about it."""
        return (
            f"Deadline of {self.seconds:g} s reached at {stage} after "
            f"{self.elapsed():.1f} s: {holds}. Narrow the query, lower seeds, "
            "or switch tiers off through expand."
        )


def bounded_query(
    sql: str, params: Sequence[Any], deadline: Deadline, stage: str
) -> list[db.Row]:
    """Run one read statement within the time left, or raise DeadlineHit."""
    try:
        with db.transaction() as client:
            deadline.bound(client, stage)
            return client.query(sql, params)
    except QueryCanceled as cancelled:
        raise DeadlineHit(stage) from cancelled


class Statement(NamedTuple):
    """One read of a shared transaction, and the stage a cancel is charged to.

    A `prepared` name runs it as a statement prepared once per connection.
    """

    sql: str
    params: Sequence[Any]
    stage: str
    prepared: str | None = None


def bounded_queries(
    statements: Sequence[Statement], deadline: Deadline
) -> list[list[db.Row]]:
    """Run read statements in one transaction within the time left."""
    stage = statements[0].stage
    try:
        with db.transaction() as client:
            # Bound once: each statement may use what was left at the start.
            deadline.bound(client, stage)
            answers = []
            for one in statements:
                stage = one.stage
                if one.prepared is None:
                    answers.append(client.query(one.sql, one.params))
                else:
                    answers.append(client.prepared(one.prepared, one.sql, one.params))
            return answers
    except QueryCanceled as cancelled:
        raise DeadlineHit(stage) from cancelled


class Stopwatch:
    """Milliseconds spent per stage of one call, read back for its log line."""

    def __init__(self) -> None:
        """Start counting from now."""
        self.started = time.monotonic()
        self.mark = self.started
        self.spent: dict[str, int] = {}

    def lap(self, stage: str) -> None:
        """Charge the time since the last lap to `stage`."""
        now = time.monotonic()
        self.spent[stage] = self.spent.get(stage, 0) + round((now - self.mark) * 1000)
        self.mark = now

    def total(self) -> int:
        """Return the milliseconds since the start."""
        return round((time.monotonic() - self.started) * 1000)

    def line(self) -> str:
        """Render the stages in the order they ran."""
        return " ".join(f"{stage}={ms}ms" for stage, ms in self.spent.items())

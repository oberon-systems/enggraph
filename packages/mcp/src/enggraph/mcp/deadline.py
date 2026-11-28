"""Time spent by one tool call, stage by stage."""

from __future__ import annotations

import time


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

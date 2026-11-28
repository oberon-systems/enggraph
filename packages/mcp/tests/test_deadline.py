"""The time one call may take, and the stages that answer within it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from psycopg2.errors import QueryCanceled

from enggraph.mcp import deadline as deadline_module
from enggraph.mcp import worker
from enggraph.mcp.deadline import Deadline, DeadlineHit, bounded_query


class Client:
    """A connection that keeps what it was asked."""

    def __init__(self, cancel: bool = False) -> None:
        """Start with nothing asked; cancel every statement but set_config."""
        self.asked: list[tuple[str, list[Any]]] = []
        self.cancel = cancel

    def query(self, sql: str, params: list[Any] | None = None) -> list[Any]:
        """Keep the statement, and answer or cancel it."""
        self.asked.append((sql, list(params or [])))
        if self.cancel and "set_config" not in sql:
            raise QueryCanceled()
        return [{"ok": True}]


def lend(monkeypatch: pytest.MonkeyPatch, client: Client) -> None:
    """Make db.transaction lend `client`."""

    @contextmanager
    def transaction() -> Iterator[Client]:
        yield client

    monkeypatch.setattr(deadline_module.db, "transaction", transaction)


def test_the_time_left_counts_down_and_never_goes_below_zero() -> None:
    """A spent deadline reports nothing left and raises at the next check."""
    spent = Deadline(0)
    assert spent.remaining() == 0.0
    assert spent.expired()
    with pytest.raises(DeadlineHit) as hit:
        spent.check("hop1")
    assert hit.value.stage == "hop1"
    assert not Deadline(60).expired()


def test_a_bounded_statement_runs_after_its_timeout_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The timeout comes first, in milliseconds, and the rows come back."""
    client = Client()
    lend(monkeypatch, client)
    rows = bounded_query("SELECT 1", [], Deadline(2), "hop1")
    assert rows == [{"ok": True}]
    assert "set_config('statement_timeout'" in client.asked[0][0]
    assert 0 < int(client.asked[0][1][0].removesuffix("ms")) <= 2000
    assert client.asked[1][0] == "SELECT 1"


def test_a_cancelled_statement_is_a_deadline_hit_of_its_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller learns which stage ran out, not the driver's error."""
    lend(monkeypatch, Client(cancel=True))
    with pytest.raises(DeadlineHit) as hit:
        bounded_query("SELECT 1", [], Deadline(2), "ancestors")
    assert hit.value.stage == "ancestors"


def test_the_note_names_the_stage_and_the_limit() -> None:
    """What an agent reads when a packet was cut."""
    note = Deadline(45).note("hop2", "the packet holds what was ready")
    assert note.startswith("Deadline of 45 s reached at hop2 after 0.")
    assert "the packet holds what was ready" in note


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", 45.0), ("30", 30.0), ("2.5", 2.5), ("0", 45.0), ("-1", 45.0), ("x", 45.0)],
)
def test_the_deadline_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
) -> None:
    """Anything but a positive number falls back to the default."""
    monkeypatch.setenv("MCP_CONTEXT_DEADLINE_S", raw)
    assert deadline_module.configured_seconds() == expected


def test_no_range_is_read_past_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is sent, and every range still gets its None."""
    sent: list[Any] = []
    monkeypatch.setattr(worker, "worker_configured", lambda: True)
    monkeypatch.setattr(worker, "post", lambda *args: sent.append(args))
    texts = worker.read_ranges([{"path": "a"}, {"path": "b"}], Deadline(0))
    assert sent == []
    assert texts == [None, None]


def test_a_range_batch_waits_no_longer_than_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch timeout is the smaller of its own and what the call has left."""
    timeouts: list[float] = []

    def post(path: str, body: Any, timeout: float) -> Any:  # noqa: ANN401
        timeouts.append(timeout)
        return {"ranges": [{"text": "x"} for _ in body["ranges"]]}

    monkeypatch.setattr(worker, "worker_configured", lambda: True)
    monkeypatch.setattr(worker, "post", post)
    texts = worker.read_ranges([{"path": "a"}], Deadline(2))
    assert texts == ["x"]
    assert 0 < timeouts[0] <= 2

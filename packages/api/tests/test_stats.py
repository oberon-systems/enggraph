"""Which projects the stats loop recounts, and when it counts them all."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from enggraph.api import stats
from enggraph.core import jobs, queue, storage


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[set[str] | None]:
    """Record what each refresh was asked to count instead of counting it."""
    calls: list[set[str] | None] = []

    def refresh(projects: set[str] | None = None) -> int:
        calls.append(None if projects is None else set(projects))
        return 0

    monkeypatch.setattr(stats, "refresh", refresh)
    return calls


def test_a_changed_project_is_counted_twice_and_the_rest_never(
    counted: list[set[str] | None],
) -> None:
    """The second count sees a write committed after the first one read."""
    loop = stats.StatsLoop(every=60, full=3600)
    loop.tick()
    queue.recount("alpha")
    loop.tick()
    loop.tick()
    loop.tick()
    assert counted == [None, {"alpha"}, {"alpha"}, set()]


def test_a_restart_counts_every_project_only_once_it_is_due(
    counted: list[set[str] | None],
) -> None:
    """Every restart read the whole graph from disk."""
    stats.StatsLoop(every=60, full=3600).tick()
    stats.StatsLoop(every=60, full=3600).tick()
    assert counted == [None, set()]


def test_every_project_is_counted_when_asked_or_when_due(
    counted: list[set[str] | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full pass runs on the first tick, on request and once it is due."""
    clock = [1000.0]
    monkeypatch.setattr(stats.time, "monotonic", lambda: clock[0])
    loop = stats.StatsLoop(every=60, full=3600)
    loop.tick()
    queue.recount(None)
    loop.tick()
    clock[0] += 3600
    loop.tick()
    assert counted == [None, None, None]


def test_a_project_written_without_a_pause_waits_out_its_own_count(
    counted: list[set[str] | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A count that took 15 s comes again five minutes later, not each minute."""
    clock = [1000.0]
    monkeypatch.setattr(stats.time, "monotonic", lambda: clock[0])

    def refresh(projects: set[str] | None = None) -> int:
        counted.append(None if projects is None else set(projects))
        clock[0] += 15 if projects == {"alpha"} else 0
        return 0

    monkeypatch.setattr(stats, "refresh", refresh)
    loop = stats.StatsLoop(every=60, full=3600, share=0.05)
    loop.tick()
    for at in (1000, 1060, 1120, 1180, 1240, 1300):
        clock[0] = at
        queue.recount("alpha")
        queue.recount("beta")
        loop.tick()
    assert counted == [
        None,
        *[{"alpha"}, {"beta"}],
        *[{"beta"}] * 4,
        {"alpha"},
        {"beta"},
    ]


def test_a_failed_count_keeps_what_it_was_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The marks are taken from Valkey before counting, so a failure must keep them."""
    calls: list[set[str] | None] = []

    def refresh(projects: set[str] | None = None) -> int:
        calls.append(projects)
        if projects == {"alpha"} and len(calls) == 2:
            raise OSError("database gone")
        return 0

    monkeypatch.setattr(stats, "refresh", refresh)
    loop = stats.StatsLoop(every=60, full=3600)
    loop.tick()
    queue.recount("alpha")
    with pytest.raises(OSError):
        loop.tick()
    loop.tick()
    assert calls[1:] == [{"alpha"}, {"alpha"}]


def test_nothing_is_counted_while_a_queue_runs_and_nobody_looks(
    counted: list[set[str] | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every minute of a long summary run read the whole project from disk."""
    clock = [1000.0]
    monkeypatch.setattr(stats.time, "monotonic", lambda: clock[0])
    busy = {"alpha"}
    monkeypatch.setattr(stats, "queues_empty", lambda project: project not in busy)
    loop = stats.StatsLoop(every=60, full=3600)

    def later() -> None:
        clock[0] += 60
        loop.look()

    queue.recount("alpha")
    later()
    later()
    assert counted == []
    busy.clear()
    later()
    later()
    later()
    assert counted == [{"alpha"}]

    queue.recount("alpha")
    later()
    later()
    assert counted == [{"alpha"}]
    clock[0] += stats.UNWATCHED_SECONDS
    later()
    assert counted == [{"alpha"}, {"alpha"}]


def test_an_opened_page_is_counted_for_at_once(
    counted: list[set[str] | None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """And again each minute it stays open, not on each poll."""
    clock = [1000.0]
    monkeypatch.setattr(stats.time, "monotonic", lambda: clock[0])
    queue.client().set(stats.FULL, 1, ex=3600)
    loop = stats.StatsLoop(every=60, full=3600)
    monkeypatch.setattr(stats, "queues_empty", lambda project: False)
    queue.recount("alpha")
    loop.look()
    assert counted == []
    stats.watched()
    clock[0] += 5
    loop.look()
    clock[0] += 5
    loop.look()
    assert counted == [{"alpha"}]
    queue.client().delete(queue.key("recount", "watched"))
    clock[0] += 60
    loop.look()
    assert counted == [{"alpha"}]
    assert queue.marked_recounts() == {"alpha"}


def test_a_project_with_work_waiting_has_not_drained() -> None:
    """Either queue holds it back."""
    assert stats.queues_empty("alpha")
    queue.client().zadd(queue.key("embed", "alpha", "pending"), {"a.py": 1})
    assert not stats.queues_empty("alpha")
    jobs.create_job("beta", 2000, False, 300, None)
    assert not stats.queues_empty("beta")


def test_a_count_of_nothing_reads_no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A quiet minute costs one Valkey write, not a pass over the graph."""
    refused = MagicMock(side_effect=AssertionError)
    monkeypatch.setattr(stats, "get_db_connection", refused)
    assert stats.refresh(set()) == 0
    assert stats.refreshed_at() is not None


def test_a_written_vector_asks_for_a_recount() -> None:
    """The embed worker is what moves the gauges most, so it must mark them."""
    storage.replace_summary_embedding(
        MagicMock(), "alpha", "src/a.py", "A module.", "model", 1, [0.0]
    )
    assert queue.owed_recounts() == ({"alpha"}, False)
    assert queue.owed_recounts() == (set(), False)

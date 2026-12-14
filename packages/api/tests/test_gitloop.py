"""The loop that fills the newest commit of the nodes a lookup asked about."""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest

from enggraph.api import gitloop, indexjobs
from enggraph.core import gitlinks, trees

FIRST = "a" * 40
SECOND = "b" * 40
NODES = [("a.py", 1, gitlinks.FILE_END), ("a.py::run()@L2", 2, 5)]


class Agent:
    """A tree whose git answers what the test says, noting what it was asked."""

    def __init__(self, answer: dict[str, Any] | Exception) -> None:
        """Answer every ask with this, or raise it."""
        self.answer = answer
        self.asked: list[tuple[str | None, list[tuple[int, int]] | None]] = []

    def git_blame(
        self, rel_path: str | None = None, ranges: list[tuple[int, int]] | None = None
    ) -> dict[str, Any]:
        """Answer, or refuse."""
        self.asked.append((rel_path, ranges))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Keep what the loop writes, and give it the nodes of a.py."""
    kept: list[tuple[Any, ...]] = []
    monkeypatch.setattr(gitlinks, "spans", lambda *_: ("f" * 32, NODES, []))
    monkeypatch.setattr(
        gitlinks, "write", lambda *args: kept.append(args) or len(args[3])
    )
    return kept


def serve(monkeypatch: pytest.MonkeyPatch, agent: Agent) -> None:
    """Have every project read through this agent."""
    monkeypatch.setattr(trees, "of", lambda _: agent)


def owe(valkey: fakeredis.FakeValkey, project: str, *paths: str) -> None:
    """Owe these files of a project, as a lookup does."""
    gitlinks.ask(valkey, project, set(paths), False)


def test_an_owed_file_is_blamed_once_and_every_node_kept(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """One ask for the file, one hash per node, the HEAD it was read at."""
    agent = Agent({"head": SECOND, "state": "tracked", "commits": [SECOND, FIRST]})
    serve(monkeypatch, agent)
    owe(valkey, "alpha", "a.py")
    assert gitloop.GitLoop().tick()
    assert agent.asked == [("a.py", [(1, gitlinks.FILE_END), (2, 5)])]
    assert written == [
        (
            "alpha",
            "f" * 32,
            SECOND,
            [("a.py", "committed", SECOND), ("a.py::run()@L2", "committed", FIRST)],
        )
    ]
    assert gitlinks.known_head("alpha") == SECOND
    assert not gitloop.GitLoop().tick()
    assert set(valkey.smembers(gitlinks.PROJECTS_KEY)) == set()


def test_a_tree_being_indexed_waits(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """Its nodes are about to change: blaming them now is work thrown away."""
    serve(monkeypatch, Agent({"head": FIRST, "state": "tracked", "commits": []}))
    owe(valkey, "alpha", "a.py")
    valkey.set(indexjobs.lock_key("alpha"), "7")
    assert not gitloop.GitLoop().tick()
    assert written == []
    assert set(valkey.smembers(gitlinks.files_key("alpha"))) == {"a.py"}


@pytest.mark.parametrize("code", ["unknown_op", "not_a_repo", "git_unavailable"])
def test_a_tree_that_cannot_run_git_is_turned_off(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
    code: str,
) -> None:
    """An old agent, a tree that is no repository, a host without git."""
    serve(monkeypatch, Agent(trees.TreeRefused(code)))
    owe(valkey, "alpha", "a.py", "b.py")
    gitloop.GitLoop().tick()
    assert written == []
    assert valkey.exists(gitlinks.off_key("alpha"))
    assert not valkey.exists(gitlinks.files_key("alpha"))


def test_a_file_git_cannot_answer_for_is_kept_failed(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """Under the HEAD known now, so the next lookup does not ask again."""
    gitlinks.keep_head("alpha", FIRST)
    serve(monkeypatch, Agent(trees.TreeRefused("git_failed")))
    owe(valkey, "alpha", "a.py")
    gitloop.GitLoop().tick()
    assert written == [
        (
            "alpha",
            "f" * 32,
            FIRST,
            [("a.py", "failed", None), ("a.py::run()@L2", "failed", None)],
        )
    ]


def test_a_node_with_no_line_is_kept_failed_beside_the_blamed_ones(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """Kept, so a lookup of it does not owe the file again and again."""
    monkeypatch.setattr(
        gitlinks, "spans", lambda *_: ("f" * 32, NODES[:1], ["a.py::loose"])
    )
    agent = Agent({"head": SECOND, "state": "tracked", "commits": [SECOND]})
    serve(monkeypatch, agent)
    owe(valkey, "alpha", "a.py")
    gitloop.GitLoop().tick()
    assert written[0][3] == [
        ("a.py", "committed", SECOND),
        ("a.py::loose", "failed", None),
    ]


def test_a_file_of_nodes_with_no_line_is_never_blamed(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """There is nothing to ask git about, only something to keep."""
    monkeypatch.setattr(gitlinks, "spans", lambda *_: ("f" * 32, [], ["a.py::loose"]))
    gitlinks.keep_head("alpha", FIRST)
    agent = Agent({"head": SECOND, "state": "tracked", "commits": []})
    serve(monkeypatch, agent)
    owe(valkey, "alpha", "a.py")
    gitloop.GitLoop().tick()
    assert agent.asked == []
    assert written == [("alpha", "f" * 32, FIRST, [("a.py::loose", "failed", None)])]


def test_a_busy_agent_or_a_gone_one_leaves_nothing_kept(
    monkeypatch: pytest.MonkeyPatch,
    valkey: fakeredis.FakeValkey,
    written: list[tuple[Any, ...]],
) -> None:
    """Neither says anything about the file: the next lookup asks again."""
    for answer in (trees.TreeRefused("busy"), trees.TreeUnavailable("gone")):
        serve(monkeypatch, Agent(answer))
        owe(valkey, "alpha", "a.py")
        gitloop.GitLoop().tick()
    assert written == []
    assert not valkey.exists(gitlinks.off_key("alpha"))


def test_a_head_git_refuses_turns_the_tree_off_for_a_while(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """A repository of dubious ownership is not asked again with every lookup."""
    agent = Agent(trees.TreeRefused("git_failed"))
    serve(monkeypatch, agent)
    gitlinks.ask(valkey, "alpha", set(), True)
    gitloop.GitLoop().tick()
    assert agent.asked == [(None, None)]
    assert 0 < valkey.ttl(gitlinks.off_key("alpha")) <= gitlinks.REFUSED_SECONDS
    assert gitlinks.lookup("alpha", ["a.py"]) == gitlinks.NOTHING


def test_a_busy_agent_leaves_the_head_to_be_read_again(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Busy says nothing of the repository."""
    serve(monkeypatch, Agent(trees.TreeRefused("busy")))
    gitlinks.ask(valkey, "alpha", set(), True)
    gitloop.GitLoop().tick()
    assert not valkey.exists(gitlinks.off_key("alpha"))


def test_a_moved_head_goes_stale_for_every_project_of_the_export(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Heard on the event loop, worked on the loop's thread, read by no git."""
    agent = Agent({"head": SECOND})
    serve(monkeypatch, agent)
    monkeypatch.setattr(trees, "bound_to", lambda *_: ["alpha", "beta"])
    gitlinks.keep_head("alpha", FIRST)
    gitlinks.keep_head("beta", FIRST)
    gitlinks.turn_off("beta")
    loop = gitloop.GitLoop()
    loop.heard("agent-1", "shared")
    assert loop.tick()
    assert agent.asked == []
    assert gitlinks.known_head("alpha") is None
    assert gitlinks.known_head("beta") is None
    assert not valkey.exists(gitlinks.off_key("beta"))


def test_a_start_forgets_every_head_another_process_kept(
    valkey: fakeredis.FakeValkey,
) -> None:
    """One may have moved while nobody listened."""
    gitlinks.keep_head("alpha", FIRST)
    gitlinks.keep_head("beta", None)
    gitloop.GitLoop().forget_heads()
    assert gitlinks.known_head("alpha") is None
    assert valkey.get(gitlinks.head_key("beta")) is None

"""The newest commit of a node: when a kept one is shown, and what is asked for."""

from __future__ import annotations

from typing import Any

import fakeredis
import psycopg2
import pytest

from enggraph.core import gitlinks

FIRST = "a" * 40
SECOND = "b" * 40


def lookup(rows: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    """Answer LOOKUP_SQL with these rows."""

    def query(sql: str, params: Any = ()) -> list[dict[str, Any]]:  # noqa: ANN401
        assert sql == gitlinks.LOOKUP_SQL
        return rows

    return query


def row(node_id: str, **kept: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return one node as the lookup reads it, with what is kept about it."""
    return {
        "id": node_id,
        "file_path": node_id.split("::")[0],
        "state": None,
        "hash": None,
        "head": None,
        "fresh": False,
        **kept,
    }


def test_a_valid_row_shows_its_short_hash_and_asks_for_nothing(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Fresh, under the HEAD kept now: the hash, cut to twelve characters."""
    valkey.set(gitlinks.head_key("alpha"), SECOND)
    rows = [
        row("a.py::run()@L1", state="committed", hash=FIRST, head=SECOND, fresh=True),
        row("a.py::go()@L9", state="uncommitted", head=SECOND, fresh=True),
        row("b.py", state="untracked", head=SECOND, fresh=True),
    ]
    monkeypatch.setattr(gitlinks.db, "query", lookup(rows))
    found = gitlinks.commits("alpha", ["a.py::run()@L1", "a.py::go()@L9", "b.py"])
    assert found == {"a.py::run()@L1": FIRST[:12], "a.py::go()@L9": "uncommitted"}
    assert not valkey.exists(gitlinks.files_key("alpha"))
    assert not valkey.exists(gitlinks.HEADS_KEY)


def test_a_changed_file_or_a_moved_head_is_asked_for_again(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Neither hash is shown, and both files are owed, the project with them."""
    valkey.set(gitlinks.head_key("alpha"), SECOND)
    rows = [
        row("a.py", state="committed", hash=FIRST, head=SECOND, fresh=False),
        row("b.py", state="committed", hash=FIRST, head=FIRST, fresh=True),
        row("c.py"),
    ]
    monkeypatch.setattr(gitlinks.db, "query", lookup(rows))
    assert gitlinks.commits("alpha", ["a.py", "b.py", "c.py"]) == {}
    assert set(valkey.smembers(gitlinks.files_key("alpha"))) == {"a.py", "b.py", "c.py"}
    assert set(valkey.smembers(gitlinks.PROJECTS_KEY)) == {"alpha"}


def test_a_head_not_known_shows_nothing_and_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Without the HEAD no row can be said to hold."""
    rows = [row("a.py", state="committed", hash=FIRST, head=FIRST, fresh=True)]
    monkeypatch.setattr(gitlinks.db, "query", lookup(rows))
    assert gitlinks.commits("alpha", ["a.py"]) == {}
    assert set(valkey.smembers(gitlinks.HEADS_KEY)) == {"alpha"}


def test_an_unborn_head_matches_a_row_kept_without_one(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """Before the first commit every line is uncommitted, and that holds."""
    gitlinks.keep_head("alpha", None)
    rows = [row("a.py", state="uncommitted", head=None, fresh=True)]
    monkeypatch.setattr(gitlinks.db, "query", lookup(rows))
    assert gitlinks.commits("alpha", ["a.py"]) == {"a.py": "uncommitted"}


def test_a_tree_turned_off_is_not_even_looked_up(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """An agent that cannot run git is not asked again for a while."""
    valkey.sadd(gitlinks.files_key("alpha"), "a.py")
    valkey.sadd(gitlinks.PROJECTS_KEY, "alpha")
    gitlinks.turn_off("alpha")
    monkeypatch.setattr(gitlinks.db, "query", None)
    assert gitlinks.commits("alpha", ["a.py"]) == {}
    assert valkey.ttl(gitlinks.off_key("alpha")) > 0
    assert not valkey.exists(gitlinks.files_key("alpha"))
    assert set(valkey.smembers(gitlinks.PROJECTS_KEY)) == set()


def test_a_database_that_fails_costs_only_the_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup never fails the answer it decorates."""

    def broken(*_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        raise psycopg2.OperationalError("gone")

    monkeypatch.setattr(gitlinks.db, "query", broken)
    assert gitlinks.commits("alpha", ["a.py"]) == {}


def test_a_moved_head_drops_the_one_kept_and_owes_nothing(
    valkey: fakeredis.FakeValkey,
) -> None:
    """Every row of the project goes stale at once, and git waits for a lookup."""
    gitlinks.keep_head("alpha", FIRST)
    gitlinks.moved("alpha")
    assert gitlinks.known_head("alpha") is None
    assert not valkey.exists(gitlinks.HEADS_KEY)


def test_a_moved_head_turns_a_tree_back_on(
    monkeypatch: pytest.MonkeyPatch, valkey: fakeredis.FakeValkey
) -> None:
    """An agent that reconnects may be one that runs git now."""
    gitlinks.turn_off("alpha")
    gitlinks.moved("alpha")
    monkeypatch.setattr(gitlinks.db, "query", lookup([row("a.py")]))
    assert gitlinks.commits("alpha", ["a.py"]) == {}
    assert set(valkey.smembers(gitlinks.files_key("alpha"))) == {"a.py"}
    assert set(valkey.smembers(gitlinks.HEADS_KEY)) == {"alpha"}


def test_spans_follow_the_rule_a_summary_reads_an_entity_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Given end, else up to the next entity; a value its own line; a file all."""
    rows = [
        {"id": "a.py", "type": "file", "line": None, "end_line": None},
        {"id": "a.py::A@L1", "type": "class", "line": 1, "end_line": None},
        {"id": "a.py::A.LIMIT@L2", "type": "constant", "line": 2, "end_line": None},
        {"id": "a.py::A.run()@L4", "type": "method", "line": 4, "end_line": None},
        {"id": "a.py::stage", "type": "stage", "line": 10, "end_line": 12},
        {"id": "a.py::tail()@L20", "type": "function", "line": 20, "end_line": None},
        {"id": "a.py::loose", "type": "host", "line": None, "end_line": None},
        {"id": "a.py::Usage", "type": "heading", "line": None, "end_line": None},
    ]
    for one in rows:
        one["file_hash"] = "f" * 32
        one["first_line"] = one["last_line"] = None
    rows[-1].update(first_line=6, last_line=8)
    monkeypatch.setattr(gitlinks.db, "query", lambda *_: rows)
    file_hash, found, bare = gitlinks.spans("alpha", "a.py")
    assert file_hash == "f" * 32
    assert sorted(found) == sorted(
        [
            ("a.py", 1, gitlinks.FILE_END),
            ("a.py::A@L1", 1, 3),
            ("a.py::A.LIMIT@L2", 2, 2),
            ("a.py::A.run()@L4", 4, 9),
            ("a.py::stage", 10, 12),
            ("a.py::tail()@L20", 20, gitlinks.FILE_END),
            ("a.py::Usage", 6, 8),
        ]
    )
    assert bare == ["a.py::loose"]


def test_a_file_gone_from_the_graph_has_no_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing to blame and no hash to keep a row under."""
    monkeypatch.setattr(gitlinks.db, "query", lambda *_: [])
    assert gitlinks.spans("alpha", "a.py") == (None, [], [])


def test_an_answer_is_read_into_one_state_per_node() -> None:
    """A hash, uncommitted, or failed where the agent said nothing usable."""
    nodes = [("a", 1, 1), ("b", 2, 2), ("c", 3, 3), ("d", 4, 4)]
    answer = {"state": "tracked", "commits": [FIRST, "uncommitted", None, "x"]}
    assert gitlinks.states_of(nodes, answer) == [
        ("a", "committed", FIRST),
        ("b", "uncommitted", None),
        ("c", "failed", None),
        ("d", "failed", None),
    ]


def test_an_untracked_file_marks_every_node_and_a_short_answer_fails_them() -> None:
    """Never a hash read off the wrong range."""
    nodes = [("a", 1, 1), ("b", 2, 2)]
    untracked = {"state": "untracked", "commits": []}
    assert gitlinks.states_of(nodes, untracked) == [
        ("a", "untracked", None),
        ("b", "untracked", None),
    ]
    short = {"state": "tracked", "commits": [FIRST]}
    assert [state for _, state, _ in gitlinks.states_of(nodes, short)] == [
        "failed",
        "failed",
    ]

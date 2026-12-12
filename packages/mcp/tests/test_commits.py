"""The commit an answer shows of a node, and what it owes for the rest."""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest

from enggraph.core import gitlinks
from enggraph.mcp import commits, handlers


def found(
    shown: dict[str, str], owed: dict[str, str], head_unknown: bool = False
) -> gitlinks.Found:
    """Return what a lookup of one project found."""
    return gitlinks.Found(shown, owed, head_unknown)


@pytest.fixture
def looked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Answer lookups of alpha and beta, noting what was looked up."""
    asked: list[tuple[str, list[str]]] = []
    by_project = {
        "alpha": found({"a.py::run()@L1": "abc"}, {"b.py": "b.py"}),
        "beta": found({}, {"c.py::go()@L2": "c.py"}, True),
    }

    def lookup(project: str, node_ids: list[str]) -> gitlinks.Found:
        asked.append((project, sorted(node_ids)))
        return by_project[project]

    monkeypatch.setattr(gitlinks, "lookup", lookup)
    return asked


def test_rows_get_their_commit_and_the_rest_are_owed(
    looked: list[tuple[str, list[str]]], valkey: fakeredis.FakeValkey
) -> None:
    """One lookup per project; a row of the scope's project names none itself."""
    rows: list[dict[str, Any]] = [
        {"id": "a.py::run()@L1"},
        {"id": "b.py"},
        {"project": "beta", "id": "c.py::go()@L2"},
        {"project": "beta", "id": None},
    ]
    commits.annotate(rows, "alpha")
    assert [row.get("commit") for row in rows] == ["abc", None, None, None]
    assert sorted(looked) == [
        ("alpha", ["a.py::run()@L1", "b.py"]),
        ("beta", ["c.py::go()@L2"]),
    ]
    assert set(valkey.smembers(gitlinks.files_key("alpha"))) == {"b.py"}
    assert set(valkey.smembers(gitlinks.files_key("beta"))) == {"c.py"}
    assert set(valkey.smembers(gitlinks.HEADS_KEY)) == {"beta"}


def test_only_the_nodes_an_answer_kept_are_owed(
    looked: list[tuple[str, list[str]]], valkey: fakeredis.FakeValkey
) -> None:
    """A packet looks up every candidate but owes only what it carries."""
    known = commits.look([("alpha", "a.py::run()@L1"), ("alpha", "b.py")])
    assert commits.shown(known, ("alpha", "a.py::run()@L1")) == "abc"
    assert commits.shown(known, ("gamma", "x.py")) is None
    commits.owe(known, [("alpha", "a.py::run()@L1")])
    assert not valkey.exists(gitlinks.files_key("alpha"))


def test_rows_naming_no_node_cost_no_lookup(
    looked: list[tuple[str, list[str]]],
) -> None:
    """A text hit without a node, or an answer with no rows, asks for nothing."""
    commits.annotate([{"file_path": "a.py", "line": 3}], "alpha")
    commits.annotate([], "alpha")
    assert looked == []


def test_every_bucket_of_an_impact_is_a_symbol_row() -> None:
    """Resolved, results and each bucket an impact sorts its hits into."""
    answer = {
        "resolved": [{"id": "r"}],
        "results": [{"id": "s"}],
        "impact": {bucket: [{"id": bucket}] for bucket in handlers.IMPACT_BUCKETS},
    }
    answer["impact"]["counts"] = {"direct": 1}
    ids = [row["id"] for row in handlers.symbol_rows(answer)]
    assert ids == ["r", "s", *handlers.IMPACT_BUCKETS]

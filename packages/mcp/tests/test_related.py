"""Tests for the order of search_code where a question asks about relations."""

from __future__ import annotations

from typing import Any

import pytest

from enggraph.mcp import context, related
from enggraph.mcp.deadline import DeadlineHit
from enggraph.mcp.related import HITS, arrange
from enggraph.mcp.rerank import rerank
from enggraph.mcp.search import with_snippets

Row = dict[str, Any]


def found(
    node_id: str, rrf: float, *, project: str = "alpha", symbol: str | None = None
) -> Row:
    """Return a row as hybrid_search returns it."""
    path = node_id.split("::", maxsplit=1)[0]
    return {
        "project": project,
        "project_type": "codebase",
        "id": node_id,
        "name": symbol or path,
        "type": "function" if symbol else "file",
        "file_path": path,
        "start_line": 1,
        "end_line": 9,
        "matched": "source",
        "rrf": rrf,
        "lexical_rank": 1,
        "vector_rank": None,
        "whole": False,
        "summary": None,
        "summary_source": None,
        "test": False,
        "snippet": "text",
        "in_degree": 0,
    }


def edge(
    seed: str,
    node: str,
    relation: str = "calls",
    direction: str = "incoming",
    project: str = "alpha",
) -> Row:
    """Return an edge as fetch_neighbours returns it."""
    return {
        "project": project,
        "project_type": "codebase",
        "seed_id": seed,
        "node_id": node,
        "relation_type": relation,
        "direction": direction,
        "name": node,
        "type": "file",
        "file_path": node,
        "summary": None,
        "summary_source": None,
        "test": False,
        "start_line": 1,
        "end_line": 9,
        "chunk": None,
    }


def graph(monkeypatch: pytest.MonkeyPatch, links: list[Row]) -> list[list[str]]:
    """Answer the edges from a list, and keep what was asked for."""
    asked: list[list[str]] = []

    def fetch(frontier: list[Row], *_: object) -> list[Row]:
        ids = [one["id"] for one in frontier]
        asked.append(ids)
        return [link for link in links if link["seed_id"] in ids]

    monkeypatch.delenv("MCP_GRAPH_RANK", raising=False)
    monkeypatch.setattr(related, "fetch_neighbours", fetch)
    monkeypatch.setattr(
        related,
        "with_snippets",
        lambda rows, _deadline: [{**row, "snippet": "read"} for row in rows],
    )
    return asked


def ids(items: list[Row]) -> list[str]:
    """Return the ids of ranked items, in order."""
    return [one["row"]["id"] for one in items]


LOAD = "src/a.py::load"
FILLERS = [found(f"src/f{n}.py", 0.015 - n / 1000) for n in range(5)]


def test_a_caller_no_search_found_is_added_and_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has no search ranks, says the graph brought it, and carries its text."""
    asked = graph(monkeypatch, [edge(LOAD, "src/main.py")])
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, cut = arrange(rows, "Who calls load?", 3)
    assert cut is None
    assert asked == [[LOAD]]
    assert ids(items)[:2] == [LOAD, "src/main.py"]
    assert len(items) == 3
    row = items[1]["row"]
    assert (row["matched"], row["snippet"], row["rrf"]) == ("graph", "read", 0.0)
    assert row["lexical_rank"] is None
    assert row["vector_rank"] is None


def test_a_test_the_search_ranked_low_moves_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """It stays the row the search found, with its own ranks."""
    graph(monkeypatch, [edge("src/a.py", "tests/test_a.py", "imports")])
    rows = [
        found("src/a.py", 0.016),
        *FILLERS,
        found("tests/test_a.py", 0.001),
    ]
    items, _ = arrange(rows, "Which tests cover a?", 10)
    assert ids(items)[0] == "tests/test_a.py"
    assert ids(items).count("tests/test_a.py") == 1
    assert items[0]["row"]["matched"] == "source"
    assert items[0]["row"]["lexical_rank"] == 1


def test_only_the_edges_asked_about_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a symbol calls, or a test of it, is no answer to who calls it."""
    graph(
        monkeypatch,
        [
            edge(LOAD, "src/callee.py", direction="outgoing"),
            edge(LOAD, "tests/test_a.py"),
        ],
    )
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, _ = arrange(rows, "Who calls load?", 10)
    assert ids(items) == ids(rerank(rows, "Who calls load?", 10, True))


@pytest.mark.parametrize(
    "query",
    ["Where is a loaded?", "Which limit is used for users?", "How does this call end?"],
)
def test_any_other_question_asks_nothing_of_the_graph(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    """No statement is run, and the order is that of the reranker."""
    asked = graph(monkeypatch, [edge(LOAD, "src/main.py")])
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, cut = arrange(rows, query, 4)
    assert asked == []
    assert cut is None
    assert items == rerank(rows, query, 4, True)


def test_a_question_without_the_words_builds_no_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Most questions are such, and pay for a look at their words alone."""

    def built(*_: object) -> Row:
        raise AssertionError("a candidate was built")

    graph(monkeypatch, [])
    monkeypatch.setattr(related, "seed_candidate", built)
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, cut = arrange(rows, "Where is load defined?", 4)
    assert cut is None
    assert items == rerank(rows, "Where is load defined?", 4, True)


@pytest.mark.parametrize(
    ("enabled", "wanted", "switch"),
    [(False, True, "1"), (True, False, "1"), (True, True, "0")],
)
def test_the_graph_can_be_left_out(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, wanted: bool, switch: str
) -> None:
    """`rerank: false`, a mode with one half, and the switch each do it."""
    asked = graph(monkeypatch, [edge(LOAD, "src/main.py")])
    monkeypatch.setenv("MCP_GRAPH_RANK", switch)
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, _ = arrange(rows, "Who calls load?", 4, enabled, wanted)
    assert asked == []
    assert items == rerank(rows, "Who calls load?", 4, enabled)


def test_a_deadline_leaves_the_reranked_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stage that was cut is named."""

    def late(*_: object) -> list[Row]:
        raise DeadlineHit("links")

    graph(monkeypatch, [])
    monkeypatch.setattr(related, "fetch_neighbours", late)
    rows = [found(LOAD, 0.016, symbol="load"), *FILLERS]
    items, cut = arrange(rows, "Who calls load?", 4)
    assert cut == "links"
    assert items == rerank(rows, "Who calls load?", 4, True)


def test_the_limit_changes_neither_the_hits_nor_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A larger limit only shows more of the same list."""
    rows = [found(f"src/g{n}.py", 0.016 - n / 10000) for n in range(HITS + 5)]
    asked = graph(
        monkeypatch, [edge("src/g0.py", f"tests/test_{n}.py") for n in range(3)]
    )
    query = "Which tests cover these?"
    long, _ = arrange(rows, query, 15)
    short, _ = arrange(rows, query, 5)
    assert [len(one) for one in asked] == [HITS, HITS]
    assert ids(short) == ids(long)[:5]
    assert any(one["row"]["matched"] == "graph" for one in short) == any(
        one["row"]["matched"] == "graph" for one in long[:5]
    )


SUBJECT = "src/b.py::store"
BEHAVIOUR = "How is a stored file kept from being read again?"


def test_a_symbol_without_a_chunk_shows_the_line_of_its_id_and_its_summary() -> None:
    """A function's lines are in no chunk of its own: its id and summary stand in."""
    link = {
        **edge(LOAD, "src/b.py::store@L7"),
        "type": "function",
        "file_path": "src/b.py",
        "summary": "Keeps the row.",
        "start_line": None,
        "end_line": None,
    }
    row = with_snippets([related.neighbour_row(link)])[0]
    assert (row["start_line"], row["end_line"], row["snippet"]) == (
        7,
        7,
        "Keeps the row.",
    )


def vector_test(node_id: str, vector_rank: int) -> Row:
    """Return a test function only the vector half ranked."""
    row = found(node_id, 1 / (60 + vector_rank), symbol=node_id.rsplit("::", 1)[-1])
    return {**row, "lexical_rank": None, "vector_rank": vector_rank}


def subject_graph(
    monkeypatch: pytest.MonkeyPatch, links: list[Row], tests: int = 2
) -> list[list[str]]:
    """Answer the edges from a list, and say how many tests call each symbol."""
    asked = graph(monkeypatch, links)
    monkeypatch.setattr(context, "fetch_neighbours", related.fetch_neighbours)
    monkeypatch.setattr(
        context,
        "tests_calling",
        lambda keys, _deadline=None: dict.fromkeys(keys, tests),
    )
    return asked


TESTS = [
    vector_test("tests/test_b.py::test_kept", 2),
    vector_test("tests/test_b.py::test_read", 4),
]
CALLS = [edge(one["id"], SUBJECT, direction="outgoing") for one in TESTS]


def test_the_symbol_two_found_tests_call_is_added_above_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No search found it; the tests the vector half ranked name it."""
    subject_graph(monkeypatch, CALLS)
    rows = [*FILLERS, *TESTS]
    items, cut = arrange(rows, BEHAVIOUR, 10)
    assert cut is None
    order = ids(items)
    assert order.index(SUBJECT) < min(order.index(one["id"]) for one in TESTS)
    row = items[order.index(SUBJECT)]["row"]
    assert (row["matched"], row["snippet"]) == ("graph", "read")


def test_a_test_ranked_low_by_both_halves_lifts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below the hits and past the vector half's first ranks, it is no seed."""
    asked = subject_graph(monkeypatch, CALLS)
    rows = [*[found(f"src/g{n}.py", 0.016 - n / 10000) for n in range(HITS)]]
    rows += [vector_test(TESTS[0]["id"], 2), vector_test(TESTS[1]["id"], HITS + 1)]
    items, _ = arrange(rows, BEHAVIOUR, 10)
    assert asked == []
    assert items == rerank(rows, BEHAVIOUR, 10, True)


def test_one_test_lifts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single test calls its helpers as much as its subject."""
    asked = subject_graph(monkeypatch, CALLS[:1])
    rows = [*FILLERS, TESTS[0]]
    items, _ = arrange(rows, BEHAVIOUR, 10)
    assert asked == []
    assert items == rerank(rows, BEHAVIOUR, 10, True)


def test_a_symbol_many_tests_call_is_not_lifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two of a hundred of its tests found share a fixture, not a subject."""
    subject_graph(monkeypatch, CALLS, tests=100)
    rows = [*FILLERS, *TESTS]
    items, _ = arrange(rows, BEHAVIOUR, 10)
    assert SUBJECT not in ids(items)


def test_the_test_penalty_does_not_weaken_the_tests_as_witnesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With it taken off their scores the subject would rank below this file."""
    subject_graph(monkeypatch, CALLS, tests=4)
    rows = [found("src/top.py", 0.021), *TESTS]
    items, _ = arrange(rows, BEHAVIOUR, 10)
    assert ids(items).index(SUBJECT) < ids(items).index("src/top.py")


def test_a_question_about_tests_lifts_the_tests_not_their_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tests are the answer it asks for."""
    subject_graph(monkeypatch, CALLS)
    rows = [*FILLERS, *TESTS]
    items, _ = arrange(rows, "Which tests cover a stored file?", 10)
    assert SUBJECT not in ids(items)


def test_a_deadline_on_the_subject_leaves_the_reranked_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stage that was cut is named."""

    def late(*_: object) -> list[Row]:
        raise DeadlineHit("links")

    subject_graph(monkeypatch, CALLS)
    monkeypatch.setattr(context, "fetch_neighbours", late)
    rows = [*FILLERS, *TESTS]
    items, cut = arrange(rows, BEHAVIOUR, 4)
    assert cut == "links"
    assert items == rerank(rows, BEHAVIOUR, 4, True)


def test_projects_stay_interleaved(monkeypatch: pytest.MonkeyPatch) -> None:
    """A project whose rows gain does not push the other one down."""
    graph(
        monkeypatch,
        [edge("src/a.py", f"tests/test_{n}.py") for n in range(2)],
    )
    rows = [
        found("src/a.py", 0.016),
        found("src/b.py", 0.001),
        found("lib/c.py", 0.002, project="beta"),
        found("lib/d.py", 0.001, project="beta"),
    ]
    items, _ = arrange(rows, "Which tests cover this?", 4)
    assert [one["row"]["project"] for one in items] == ["alpha", "beta"] * 2

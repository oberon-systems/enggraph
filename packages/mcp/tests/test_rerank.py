"""What lifts a fused search row and what sinks it."""

from __future__ import annotations

from typing import Any

import pytest

from enggraph.mcp import rerank as reranking
from enggraph.mcp.rerank import graph_enabled, is_test, rerank


def row(node_id: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    """One fused row, as the search statement returns it."""
    return {
        "project": "alpha",
        "project_type": "codebase",
        "id": node_id,
        "name": node_id,
        "type": "function",
        "file_path": None,
        "rrf": 0.01,
        "lexical_rank": 1,
        "vector_rank": None,
        "in_degree": 0,
        "whole": False,
        **fields,
    }


def ids(ranked: list[dict[str, Any]]) -> list[str]:
    """Return the ids of ranked rows, in order."""
    return [item["row"]["id"] for item in ranked]


def test_an_exact_identifier_beats_a_better_fused_score() -> None:
    """A query naming a symbol wants that symbol."""
    rows = [row("other", rrf=0.015), row("hit", name="readLimit", rrf=0.01)]
    assert ids(rerank(rows, "where is readLimit set", 10, True)) == ["hit", "other"]


def test_an_identifier_shaped_token_outweighs_a_plain_word() -> None:
    """`queue` may be a word; `readLimit` is a name."""
    rows = [row("plain", name="queue"), row("shaped", name="readLimit")]
    assert ids(rerank(rows, "queue readLimit", 10, True)) == ["shaped", "plain"]


def test_a_whole_identifier_beats_words_found_in_the_path() -> None:
    """The chunk naming the host outranks a file merely named after a word."""
    rows = [
        row("named", type="file", file_path="lib/web/example.py", rrf=1 / 62),
        row("holds", type="file", file_path="make/switch.mk", rrf=1 / 61, whole=True),
    ]
    assert ids(rerank(rows, "web-01.example.com", 10, True)) == ["holds", "named"]


def test_an_exact_name_still_beats_a_whole_identifier() -> None:
    """The symbol itself comes before the files that mention it."""
    rows = [
        row("mention", type="file", rrf=1 / 61, whole=True),
        row("symbol", name="readLimit", rrf=1 / 63),
    ]
    assert ids(rerank(rows, "where is readLimit set", 10, True)) == [
        "symbol",
        "mention",
    ]


def test_query_words_found_in_the_path_are_rewarded() -> None:
    """A path is the cheapest description a file has."""
    rows = [
        row("elsewhere", file_path="src/other/thing.ts"),
        row("matching", file_path="src/payment/refund.ts"),
    ]
    assert ids(rerank(rows, "payment refund", 10, True))[0] == "matching"


def test_external_placeholders_and_prose_sink_below_code() -> None:
    """A heading in a codebase is not the code it describes."""
    rows = [
        row("ext", type="external_module"),
        row("heading", type="heading"),
        row("code"),
    ]
    ranked = rerank(rows, "nothing relevant", 10, True)
    assert ids(ranked) == ["code", "heading", "ext"]


def test_prose_in_a_docs_project_is_not_penalised() -> None:
    """There the prose is the content."""
    rows = [row("code", rrf=0.0101), row("doc", type="heading", project_type="docs")]
    ranked = rerank(rows, "nothing relevant", 10, True)
    assert ids(ranked)[0] == "code"
    assert ranked[0]["score"] - ranked[1]["score"] < 0.001


def test_the_heading_kept_is_the_one_search_ranked_best() -> None:
    """A title repeating a word of the query does not outrank the body that matched."""
    rows = [
        row("runbook.md::Recovery", type="heading", rrf=0.0164),
        row("README.md::Payments", type="heading", name="Payments", rrf=0.0154),
        row("service.ts", type="file", file_path="src/payments/service.ts", rrf=0.0149),
    ]
    ranked = rerank(rows, "How do I restore the payments database?", 10, True)
    assert ids(ranked) == ["service.ts", "runbook.md::Recovery"]


def test_a_package_marker_that_defines_nothing_falls_below_code() -> None:
    """Its words are its directory's; a marker holding code keeps its place."""
    rows = [
        row(
            "pkg/__init__.py",
            type="file",
            file_path="pkg/__init__.py",
            rrf=0.0102,
            holds=False,
        ),
        row("pkg/main.py", type="file", file_path="pkg/main.py", holds=True),
        row(
            "lib/__init__.py",
            type="file",
            file_path="lib/__init__.py",
            rrf=0.0101,
            holds=True,
        ),
    ]
    ranked = rerank(rows, "nothing relevant", 10, True)
    assert ids(ranked) == ["lib/__init__.py", "pkg/main.py", "pkg/__init__.py"]


def test_rows_sharing_a_file_with_other_candidates_are_rewarded() -> None:
    """Two hits in one file say more than one hit in each of two."""
    rows = [
        row("alone", file_path="src/a.ts"),
        row("pair1", file_path="src/b.ts"),
        row("pair2", file_path="src/b.ts"),
    ]
    assert ids(rerank(rows, "nothing relevant", 10, True))[2] == "alone"


def test_in_degree_is_rewarded() -> None:
    """What much of the code points at is likelier the answer."""
    rows = [row("leaf"), row("hub", in_degree=20)]
    assert ids(rerank(rows, "nothing relevant", 10, True))[0] == "hub"


def test_vendored_paths_sink_below_own_code() -> None:
    """Somebody else's copy of a name is rarely what was asked about."""
    rows = [
        row("dep", file_path="lib/vendor/alpha/store.php", rrf=0.016),
        row("own", file_path="src/store.php", rrf=0.01),
    ]
    assert ids(rerank(rows, "store", 10, True)) == ["own", "dep"]


def test_tests_sink_unless_the_question_asks_for_them() -> None:
    """A test mentions everything the code does."""
    rows = [
        row("spec", file_path="pkg/tests/test_hash.py", rrf=0.0165),
        row("impl", file_path="pkg/src/hash.py", rrf=0.0163),
    ]
    assert ids(rerank(rows, "compute the hash", 10, True)) == ["impl", "spec"]
    assert ids(rerank(rows, "tests for the hash", 10, True)) == ["spec", "impl"]


def test_a_test_its_extractor_marked_sinks_like_a_test_path() -> None:
    """An inline test module shares the file of the code it tests."""
    rows = [
        row("spec", file_path="pkg/src/hash.rs", rrf=0.0165, test=True),
        row("impl", file_path="pkg/src/hash.rs", rrf=0.0163),
    ]
    assert ids(rerank(rows, "compute the hash", 10, True)) == ["impl", "spec"]
    assert ids(rerank(rows, "tests for the hash", 10, True)) == ["spec", "impl"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/watch/tests.rs", True),
        ("src/test.rs", True),
        ("src/contests.rs", False),
        ("src/tests_util.rs", False),
    ],
)
def test_a_sibling_rust_test_module_is_a_test(path: str, expected: bool) -> None:
    """`#[cfg(test)] mod tests;` pulls its tests from a file of that name."""
    assert is_test(path) is expected


def test_disabled_it_returns_the_fused_order_and_score() -> None:
    """The switch is for telling what the reranker changed."""
    rows = [row("low", name="readLimit", rrf=0.01), row("high", rrf=0.02)]
    ranked = rerank(rows, "readLimit", 10, False)
    assert ids(ranked) == ["high", "low"]
    assert [item["score"] for item in ranked] == [0.02, 0.01]


def test_projects_are_interleaved_by_their_own_rank() -> None:
    """Each project's best row comes before any project's second."""
    rows = [
        row("a1", rrf=0.03),
        row("a2", rrf=0.02),
        row("b1", project="beta", rrf=0.01),
    ]
    assert ids(rerank(rows, "x", 10, False)) == ["a1", "b1", "a2"]


def test_ties_break_by_id_and_the_list_is_cut_to_the_limit() -> None:
    """The same question gives the same list."""
    rows = [row("c"), row("a"), row("b")]
    assert ids(rerank(rows, "x", 2, True)) == ["a", "b"]


def directories() -> list[dict[str, Any]]:
    """Two files of one directory found, beside a directory holding neither."""
    return [
        row("src/pay/service.ts", file_path="src/pay/service.ts", rrf=1 / 61),
        row("src/pay/gateway.ts", file_path="src/pay/gateway.ts", rrf=1 / 62),
        row("src/pay/", type="directory", rrf=1 / 63),
        row("src/other/", type="directory", rrf=1 / 63),
    ]


def test_a_directory_holding_strong_rows_moves_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overview wants the directory, not the best file in it."""
    monkeypatch.delenv(reranking.GRAPH_SWITCH, raising=False)
    rows = directories()
    assert reranking.held_files(rows) == [0, 0, 2, 0]
    scored = {item["row"]["id"]: item["score"] for item in rerank(rows, "x", 10, True)}
    assert scored["src/pay/"] > scored["src/other/"]


def test_with_the_switch_off_no_directory_is_credited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off is the order from before."""
    monkeypatch.setenv(reranking.GRAPH_SWITCH, "0")
    rows = directories()
    scored = {item["row"]["id"]: item["score"] for item in rerank(rows, "x", 10, True)}
    assert scored["src/pay/"] == scored["src/other/"]


def test_a_directory_counts_a_file_once_and_only_its_own_projects() -> None:
    """Two symbols of one file are one file; a heading or beta's file is none."""
    rows = [
        row("a/x.py::f", file_path="a/x.py"),
        row("a/x.py::g", file_path="a/x.py"),
        row("a/README.md::h", file_path="a/README.md", type="heading"),
        row("a/y.py", project="beta", file_path="a/y.py"),
        row("a/", type="directory"),
    ]
    assert reranking.held_files(rows) == [0, 0, 0, 0, 1]


def test_only_the_strongest_rows_lend_a_directory_weight() -> None:
    """A file in the tail of the pool is not worth a bonus."""
    depth = reranking.STRONG_DEPTH
    head = [row(f"h{n:02}", rrf=1 / (61 + n)) for n in range(depth)]
    tail = row("a/x.py", file_path="a/x.py", rrf=1 / 200)
    held = reranking.held_files([*head, tail, row("a/", type="directory", rrf=1 / 300)])
    assert held[-1] == 0


def test_the_directory_bonus_stops_at_its_cap() -> None:
    """A directory of everything gains no more than one holding the cap."""
    cap = reranking.HELD_FILE_CAP
    item = row("a/", type="directory")
    assert reranking.bonus(item, 0, {}, [], cap + 4) == reranking.bonus(
        item, 0, {}, [], cap
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("1", True),
        ("on", True),
        ("0", False),
        ("off", False),
        (" False ", False),
        ("no", False),
    ],
)
def test_the_graph_switch_is_read_on_every_call(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool
) -> None:
    """Unset means on; only an explicit off turns the graph signals off."""
    if value is None:
        monkeypatch.delenv(reranking.GRAPH_SWITCH, raising=False)
    else:
        monkeypatch.setenv(reranking.GRAPH_SWITCH, value)
    assert graph_enabled() is expected


def test_a_code_project_answers_with_one_heading() -> None:
    """The second heading is dropped, however much room is left."""
    rows = [
        row("first", type="heading", rrf=0.03),
        row("second", type="heading", rrf=0.03),
        row("code", rrf=0.001),
    ]
    assert ids(rerank(rows, "worker", 10, True)) == ["first", "code"]


def test_a_docs_project_keeps_every_heading_in_place() -> None:
    """Prose is what a docs project is made of."""
    rows = [
        row("first", type="heading", project_type="docs", rrf=0.03),
        row("second", type="heading", project_type="docs", rrf=0.03),
        row("other", project_type="docs", rrf=0.001),
    ]
    assert ids(rerank(rows, "worker", 10, True)) == ["first", "second", "other"]


def test_a_query_naming_code_gets_no_heading_of_a_code_project() -> None:
    """A section that mentions AuthService is not what depends on it."""
    rows = [row("doc", type="heading", rrf=0.03), row("code", rrf=0.001)]
    assert ids(rerank(rows, "What depends on AuthService?", 10, True)) == ["code"]


def test_a_number_in_the_query_is_not_code() -> None:
    """A port asked about keeps the one heading that documents it."""
    rows = [row("doc", type="heading", rrf=0.03), row("code", rrf=0.001)]
    ranked = rerank(rows, "Which port does the exporter listen on, 9187?", 10, True)
    assert ids(ranked) == ["doc", "code"]

"""Placing neighbours into tiers and filling a packet within its budget."""

from __future__ import annotations

import time
from typing import Any

import pytest

from enggraph.core import gitlinks
from enggraph.mcp import context, scope
from enggraph.mcp.context import (
    DEFAULT_EXPAND,
    SUMMARY_TIER_ORDER,
    asked_about,
    assemble,
    cap_for,
    classify,
    estimate_tokens,
    is_importer,
    is_test_hit,
    is_test_path,
    joined,
    lifts,
    line_from_id,
    overlaps,
    resolve_detail,
    shorten,
)
from enggraph.mcp.deadline import Deadline, DeadlineHit, Stopwatch


def entry(node_id: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    """One entry of a packet."""
    return {
        "project": "alpha",
        "project_type": "codebase",
        "id": node_id,
        "name": node_id,
        "type": "function",
        "file_path": None,
        "start_line": None,
        "end_line": None,
        "origin": "expansion",
        "why": "test",
        "summary": None,
        **fields,
    }


def candidate(
    node_id: str,
    tier: str | None,
    chunk: str | None = None,
    seed_order: int = 0,
    place: int = 0,
    **entry_fields: Any,  # noqa: ANN401
) -> dict[str, Any]:
    """One candidate for a packet, before the budget decides."""
    return {
        "key": ("alpha", node_id),
        "tier": tier,
        "chunk": chunk,
        "seedOrder": seed_order,
        "place": place,
        "entry": entry(node_id, **entry_fields),
    }


def ids(packed: dict[str, Any]) -> list[str]:
    """Return the ids of the entries a packet kept, in order."""
    return [one["id"] for one in packed["entries"]]


def test_four_characters_a_token_rounded_up() -> None:
    """An estimate, and the same one every time."""
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_auth.py", True),
        ("pkg/test/helper.ts", True),
        ("src/auth.test.ts", True),
        ("src/auth.spec.ts", True),
        ("pkg/test_refund.py", True),
        ("cmd/refund_test.go", True),
        ("src/watch/tests.rs", True),
        ("src/test.rs", True),
        ("src/latest.ts", False),
        ("src/contests.rs", False),
        ("src/tests_util.rs", False),
        ("src/contest/entry.ts", False),
        (None, False),
    ],
)
def test_a_test_is_known_by_its_path(path: str | None, expected: bool) -> None:
    """A directory, a prefix or a suffix, in any of the usual spellings."""
    assert is_test_path(path) is expected


def test_a_node_its_extractor_marked_is_a_test_whatever_its_path() -> None:
    """An inline Rust test module sits in a file no path rule takes for a test."""
    assert is_test_hit({"file_path": "src/lib.rs", "test": True})
    assert not is_test_hit({"file_path": "src/lib.rs"})
    assert classify("calls", "incoming", "src/lib.rs", True) == "test"
    assert classify("calls", "incoming", "src/lib.rs") == "caller"


def test_containment_is_placed_by_direction() -> None:
    """What holds a hit, and what a hit holds."""
    assert classify("contains", "incoming", "tests/a.py") == "container"
    assert classify("contains", "outgoing", "src/a.py") == "defines"


def test_a_test_file_is_in_the_test_tier_whatever_the_edge() -> None:
    """Where it lives says more than how it was reached."""
    assert classify("calls", "incoming", "tests/a.py") == "test"
    assert classify("imports", "outgoing", "src/a.test.ts") == "test"


def test_dependency_edges_are_read_by_direction() -> None:
    """Being imported is this graph's nearest thing to being called."""
    assert classify("imports", "incoming", "src/a.ts") == "caller"
    assert classify("imports", "outgoing", "src/a.ts") == "import"
    assert classify("calls", "incoming", "src/a.ts") == "caller"
    assert classify("calls", "outgoing", "src/a.ts") == "callee"


def test_the_bulk_tiers_decay_with_seed_rank() -> None:
    """A map of the eighth hit is a table of contents nobody asked for."""
    assert cap_for("defines", 0) == 8
    assert cap_for("defines", 3) == 2
    assert cap_for("defines", 5) == 0
    assert cap_for("import", 2) == 1
    assert cap_for("import", 3) == 0


def test_importers_decay_apart_from_the_callers_they_sit_beside() -> None:
    """They share the tier and not its budget."""
    assert is_importer("imports_from", "incoming") is True
    assert is_importer("imports_from", "outgoing") is False
    assert is_importer("calls", "incoming") is False
    assert cap_for("caller", 0, True) == 3
    assert cap_for("caller", 2, True) == 1
    assert cap_for("caller", 3, True) == 0
    assert cap_for("caller", 3) == 8


def test_the_scarce_tiers_stay_flat() -> None:
    """What depends on a hit is scarce enough at any rank."""
    assert cap_for("caller", 7) == 8
    assert cap_for("test", 7) == 4


def test_the_line_a_symbol_id_carries_is_read() -> None:
    """Nothing else records it."""
    assert line_from_id("src/a.py::refund@L70") == 70
    assert line_from_id("src/a.py") is None


def test_a_path_is_shortened_to_its_basename_and_keeps_the_symbol() -> None:
    """The entry beside it already carries the whole path."""
    assert shorten("src/pay/refund.py::Refund@L3") == "refund.py::Refund@L3"
    assert shorten("src/pay/refund.py") == "refund.py"
    assert shorten("top.py") == "top.py"


def test_a_directory_is_shortened_to_its_own_name() -> None:
    """Its id ends with a slash, and what follows that names nothing."""
    assert shorten("src/pay/") == "pay/"
    assert shorten("src/") == "src/"
    assert shorten("./") == "./"


KEPT = [entry("a", file_path="src/a.ts", start_line=10, end_line=20)]


def test_overlapping_line_ranges_in_one_file_are_found() -> None:
    """Sharing one line is overlapping."""
    other = entry("b", file_path="src/a.ts", start_line=20, end_line=30)
    assert overlaps(KEPT, other) is True


def test_disjoint_ranges_other_files_and_other_projects_do_not_overlap() -> None:
    """The same lines of another file are other lines."""
    apart = entry("b", file_path="src/a.ts", start_line=21, end_line=30)
    elsewhere = entry("b", file_path="src/b.ts", start_line=10, end_line=20)
    foreign = entry(
        "b", project="beta", file_path="src/a.ts", start_line=10, end_line=20
    )
    assert overlaps(KEPT, apart) is False
    assert overlaps(KEPT, elsewhere) is False
    assert overlaps(KEPT, foreign) is False


def test_an_entry_without_lines_is_never_dropped() -> None:
    """There is nothing to compare."""
    assert overlaps(KEPT, entry("b", file_path="src/a.ts")) is False


def test_seeds_come_first_then_the_tiers_in_their_fixed_order() -> None:
    """What depends on a hit before what it depends on."""
    expanded = [
        candidate("imp", "import"),
        candidate("def", "defines"),
        candidate("call", "caller"),
        candidate("tst", "test"),
    ]
    packed = assemble([candidate("seed", None)], expanded, 10000, False)
    assert ids(packed) == ["seed", "call", "tst", "def", "imp"]
    assert packed["truncated"] is False


def test_seeds_are_interleaved_within_a_tier_by_place() -> None:
    """Every seed's first neighbour before any seed's second."""
    expanded = [
        candidate("s0p1", "caller", seed_order=0, place=1),
        candidate("s1p0", "caller", seed_order=1, place=0),
        candidate("s0p0", "caller", seed_order=0, place=0),
    ]
    assert ids(assemble([], expanded, 10000, False)) == ["s0p0", "s1p0", "s0p1"]


def scored_hit(
    node_id: str,
    score: float,
    project: str = "alpha",
    **fields: Any,  # noqa: ANN401
) -> dict[str, Any]:
    """One search hit with its score."""
    one = candidate(node_id, None, **fields)
    return {**one, "key": (project, node_id), "score": score}


HITS = [
    scored_hit("a.py::run", 0.03, name="run()", file_path="a.py"),
    scored_hit("a.py", 0.02, type="file", name="a.py", file_path="a.py"),
    scored_hit("b.py", 0.01, type="file", name="b.py", file_path="b.py"),
]


@pytest.mark.parametrize(
    ("query", "tier", "sources"),
    [
        ("Which tests cover payments?", "test", {"a.py::run", "a.py", "b.py"}),
        ("Who calls run?", "caller", {"a.py::run", "a.py"}),
        ("Which HTTP calls go to the gateway?", None, set()),
        ("How does run work?", None, set()),
    ],
)
def test_what_a_question_is_about_is_read_from_its_words_and_the_hits(
    query: str, tier: str | None, sources: set[str]
) -> None:
    """A word like `calls` needs a symbol named among the hits."""
    asked, lifting = asked_about(query, HITS)
    assert asked == tier
    assert lifting == {("alpha", one) for one in sources}


def test_a_hit_passes_less_to_each_neighbour_the_more_it_has() -> None:
    """What several hits pass on adds up, and an import counts for its share."""
    hub, small = ("alpha", "hub"), ("alpha", "small")
    ties = {
        hub: {("alpha", name): 1.0 for name in "abcd"},
        small: {("alpha", "a"): 0.5},
    }
    gained = lifts(ties, {hub: 0.04, small: 0.02})
    assert gained[("alpha", "b")] == pytest.approx(0.02)
    assert gained[("alpha", "a")] == pytest.approx(0.03)


def test_a_neighbour_outranks_a_weak_hit_and_no_other() -> None:
    """One that outranks no hit stays in its tier."""
    expanded = [candidate("strong", "test"), candidate("weak", "test")]
    gained = {("alpha", "strong"): 0.015, ("alpha", "weak"): 0.005}
    order = [one["key"][1] for one in joined(HITS, expanded, gained)]
    assert order == ["a.py::run", "a.py", "strong", "b.py"]
    packed = assemble(HITS, expanded, 10000, False, gained=gained)
    assert ids(packed) == [*order, "weak"]


def test_a_lifted_neighbour_leaves_the_projects_interleaved() -> None:
    """Each project's best comes before any project's second."""
    hits = [
        scored_hit("a1", 0.03),
        scored_hit("b1", 0.01, project="beta"),
        scored_hit("a2", 0.02),
        scored_hit("b2", 0.005, project="beta"),
    ]
    lifted = candidate("a3", "caller")
    order = joined(hits, [lifted], {("alpha", "a3"): 0.025})
    assert [one["key"][1] for one in order] == ["a1", "b1", "a3", "b2", "a2"]


def test_a_lifted_neighbour_inside_a_hit_is_still_dropped() -> None:
    """Coming before the hit does not save it."""
    lines = {"file_path": "a.py", "start_line": 1, "end_line": 50}
    inner = {"file_path": "a.py", "start_line": 5, "end_line": 9}
    expanded = [candidate("inner", "caller", **inner)]
    gained = {("alpha", "inner"): 0.05}
    packed = assemble(
        [scored_hit("whole", 0.01, **lines)], expanded, 10000, False, gained=gained
    )
    assert ids(packed) == ["whole"]


def test_an_expanded_entry_inside_a_kept_range_is_dropped() -> None:
    """Its lines are in the packet already."""
    seeds = [candidate("seed", None, file_path="src/a.ts", start_line=1, end_line=50)]
    expanded = [
        candidate("inner", "defines", file_path="src/a.ts", start_line=5, end_line=9)
    ]
    assert ids(assemble(seeds, expanded, 10000, False)) == ["seed"]


def test_a_seed_keeps_its_bare_reference_when_its_chunk_does_not_fit() -> None:
    """The reference alone is worth keeping when the text is not."""
    packed = assemble([candidate("seed", None, chunk="x" * 4000)], [], 200, True)
    assert len(packed["entries"]) == 1
    assert "chunk" not in packed["entries"][0]
    assert packed["truncated"] is True
    assert packed["used"] <= 200


def test_expanded_entries_get_chunks_only_after_everything_is_placed() -> None:
    """A chunk is an upgrade, never a reason to leave an entry out."""
    expanded = [candidate("a", "caller", chunk="a" * 40), candidate("b", "import")]
    packed = assemble([], expanded, 10000, True)
    assert ids(packed) == ["a", "b"]
    assert packed["entries"][0]["chunk"] == "a" * 40


def test_the_budget_is_never_overspent() -> None:
    """Whatever does not fit is left out and said so."""
    expanded = [candidate(f"n{at:02d}", "defines", place=at) for at in range(50)]
    packed = assemble([], expanded, 300, False)
    assert packed["used"] <= 300
    assert packed["truncated"] is True
    assert 0 < len(packed["entries"]) < 50


def test_an_explicit_detail_is_kept() -> None:
    """`auto` is the only value that is settled here."""
    assert resolve_detail("source", "how is auth organised", 12000) == "source"
    assert resolve_detail("summary", "readLimit", 12000) == "summary"


@pytest.mark.parametrize(
    "query",
    [
        "who calls readLimit",
        "what does queue_embeddings do",
        "explain src/alpha.ts",
        "when is claim() retried",
    ],
)
def test_a_question_naming_code_gets_source(query: str) -> None:
    """An identifier, a path or a call is a name."""
    assert resolve_detail("auto", query, 12000) == "source"


def test_a_question_in_words_or_a_small_budget_gets_the_summary_ladder() -> None:
    """Source cannot fit beside a map in a small budget."""
    words = "how is the payment flow organised"
    assert resolve_detail("auto", words, 12000) == "summary"
    assert resolve_detail("auto", "who calls readLimit", 2000) == "summary"


def test_summary_order_spends_the_ladder_first_and_keeps_expansions_bare() -> None:
    """Where a hit sits, then what sits beside it, then what calls it."""
    expanded = [
        candidate("call", "caller", chunk="c" * 40),
        candidate("dir", "ancestor"),
        candidate("def", "defines"),
    ]
    packed = assemble(
        [candidate("seed", None)], expanded, 10000, True, SUMMARY_TIER_ORDER, False
    )
    assert ids(packed) == ["seed", "dir", "def", "call"]
    assert "chunk" not in packed["entries"][3]


def test_only_the_neighbours_the_caps_keep_are_read_from_the_trees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty neighbours of every seed are offered, and far fewer are kept."""
    seeds = [
        {
            "project": "alpha",
            "project_type": "codebase",
            "id": f"s{n}.py",
            "name": f"s{n}.py",
            "type": "file",
            "file_path": f"s{n}.py",
            "start_line": 1,
            "end_line": 9,
            "summary": None,
            "snippet": None,
            "matched": "name",
            "lexical_rank": n + 1,
            "vector_rank": None,
        }
        for n in range(25)
    ]

    def neighbours(
        frontier: list[dict[str, str]], *rest: object
    ) -> list[dict[str, Any]]:
        return [
            {
                "project": "alpha",
                "project_type": "codebase",
                "seed_id": seed["id"],
                "node_id": f"{seed['id']}::f{n}",
                "name": f"f{n}",
                "type": "function",
                "file_path": seed["id"].split("::")[0],
                "relation_type": "calls",
                "direction": "outgoing",
                "start_line": 1,
                "end_line": 2,
                "summary": None,
                "chunk": None,
            }
            for seed in frontier
            for n in range(context.NEIGHBOURS_PER_SEED)
        ]

    found = {"rows": seeds, "vectorAvailable": False}
    read: list[int] = []

    def ranges(wanted: list[dict[str, Any]], *rest: object) -> list[str | None]:
        read.append(len(wanted))
        return ["text" for _ in wanted]

    monkeypatch.setattr(context, "hybrid_search", lambda *args, **kwargs: found)
    monkeypatch.setattr(
        context,
        "rerank",
        lambda rows, *args: [{"row": row, "score": 1.0} for row in rows],
    )
    monkeypatch.setattr(context, "fetch_neighbours", neighbours)
    monkeypatch.setattr(context, "fetch_ancestors", lambda *args: [])
    monkeypatch.setattr(context, "read_ranges", ranges)
    monkeypatch.setattr(context, "knowledge_for", lambda nodes: [])
    monkeypatch.setattr(context.db, "query", lambda sql, params=None: [])
    expand = {tier: 2 for tier in ("caller", "callee", "test", "defines", "import")}
    packet = context.build_context("q", "alpha", None, 25, 60000, expand, True, True)
    cap = context.PER_SEED_CAP["callee"]
    assert read[0] == 25 * cap
    assert sum(read) <= 25 * cap + 25 * cap * cap
    assert len(read) <= context.MAX_HOPS
    assert packet is not None


def seed_row(n: int) -> dict[str, Any]:
    """One search hit of the fake project."""
    return {
        "project": "alpha",
        "project_type": "codebase",
        "id": f"s{n}.py",
        "name": f"s{n}.py",
        "type": "file",
        "file_path": f"s{n}.py",
        "start_line": 1,
        "end_line": 9,
        "summary": None,
        "snippet": None,
        "matched": "name",
        "lexical_rank": n + 1,
        "vector_rank": None,
    }


def neighbour_rows(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
    """One callee of every frontier node."""
    return [
        {
            "project": "alpha",
            "project_type": "codebase",
            "seed_id": seed["id"],
            "node_id": f"{seed['id']}::f",
            "name": "f",
            "type": "function",
            "file_path": seed["id"].split("::")[0],
            "relation_type": "calls",
            "direction": "outgoing",
            "start_line": 20,
            "end_line": 22,
            "summary": None,
            "chunk": None,
        }
        for seed in frontier
    ]


class Stage:
    """The fake stages of one build_context call, each replaceable."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub every stage with one that answers at once."""
        self.knowledge_calls = 0
        found = {"rows": [seed_row(n) for n in range(3)], "vectorAvailable": False}
        monkeypatch.setattr(context, "hybrid_search", lambda *a, **k: found)
        monkeypatch.setattr(
            context,
            "rerank",
            lambda rows, *args: [{"row": row, "score": 1.0} for row in rows],
        )
        monkeypatch.setattr(context, "fetch_neighbours", neighbour_rows)
        monkeypatch.setattr(context, "fetch_ancestors", lambda *args: [])
        monkeypatch.setattr(
            context, "read_ranges", lambda wanted, *rest: ["text" for _ in wanted]
        )
        monkeypatch.setattr(context, "knowledge_for", self.knowledge)
        monkeypatch.setattr(context.db, "query", lambda sql, params=None: [])
        self.links: Any = lambda near, per_node: []
        monkeypatch.setattr(context, "fetch_first_hop", self.first_hop)
        monkeypatch.setattr(context, "linked_projects", lambda: frozenset({"alpha"}))

    def first_hop(
        self, frontier: list[Any], near: list[Any], per_node: int, deadline: Deadline
    ) -> tuple[list[Any], list[Any]]:
        """Answer the first hop as fetch_neighbours does, and the links apart."""
        rows = context.fetch_neighbours(frontier, deadline, "hop1")
        return rows, self.links(near, per_node) if near else []

    def knowledge(self, nodes: list[Any]) -> list[Any]:
        """Count the calls and answer with nothing."""
        self.knowledge_calls += 1
        return []


def build(deadline: Deadline, detail: str = "source") -> dict[str, Any]:
    """Run build_context over the fake stages."""
    return context.build_context(
        "q", "alpha", None, 3, 60000, dict(DEFAULT_EXPAND), True, True, detail, deadline
    )


def raising(stage: str) -> Any:  # noqa: ANN401
    """Return a stub that runs out of time at `stage`."""

    def stub(*args: object, **kwargs: object) -> Any:  # noqa: ANN401
        raise DeadlineHit(stage)

    return stub


def test_a_packet_inside_its_deadline_is_not_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No partial, no cut_at and no deadline note when nothing ran out."""
    Stage(monkeypatch)
    packet = build(Deadline(60))
    assert "partial" not in packet
    assert "cut_at" not in packet
    assert not any("Deadline" in note for note in packet["notes"])
    assert len(packet["entries"]) == 6


def test_a_search_out_of_time_answers_an_empty_partial_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing was found, and the packet says so instead of staying silent."""
    Stage(monkeypatch)
    monkeypatch.setattr(context, "hybrid_search", raising("search"))
    packet = build(Deadline(60))
    assert packet["partial"] is True
    assert packet["cut_at"] == "search"
    assert packet["entries"] == []
    assert packet["notes"][0].startswith("Deadline of 60 s reached at search")


def test_an_expansion_out_of_time_keeps_the_search_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seeds are what was ready; knowledge still runs while time is left."""
    stage = Stage(monkeypatch)
    monkeypatch.setattr(context, "fetch_neighbours", raising("hop1"))
    packet = build(Deadline(60))
    assert packet["cut_at"] == "hop1"
    assert [entry["origin"] for entry in packet["entries"]] == ["search"] * 3
    assert stage.knowledge_calls == 1


def test_slow_chunk_reads_cut_the_packet_inside_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reads that ran past it are the last stage, and the call returns."""
    stage = Stage(monkeypatch)

    def slow(wanted: list[Any], *rest: object) -> list[str | None]:
        time.sleep(0.06)
        return [None for _ in wanted]

    monkeypatch.setattr(context, "read_ranges", slow)
    started = time.monotonic()
    packet = build(Deadline(0.05))
    assert time.monotonic() - started < 0.5
    assert packet["cut_at"] == "chunks1"
    assert len(packet["entries"]) == 6
    assert stage.knowledge_calls == 0
    assert not any("No source text" in note for note in packet["notes"])


def test_ancestors_out_of_time_leave_the_summary_packet_without_its_ladder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hits and their expansion stay; the directories above them do not."""
    Stage(monkeypatch)
    monkeypatch.setattr(context, "fetch_ancestors", raising("ancestors"))
    packet = build(Deadline(60), detail="summary")
    assert packet["cut_at"] == "ancestors"
    assert packet["partial"] is True


def test_the_budget_holds_in_a_partial_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutting a stage never spends past token_budget."""
    Stage(monkeypatch)
    monkeypatch.setattr(context, "fetch_neighbours", raising("hop1"))
    packet = context.build_context(
        "q",
        "alpha",
        None,
        3,
        200,
        dict(DEFAULT_EXPAND),
        True,
        True,
        "source",
        Deadline(60),
    )
    assert packet["budget"]["used"] <= 200


def hit(node_id: str, kind: str, path: str | None) -> dict[str, Any]:
    """One search entry of the packet, as build_context holds it."""
    return {
        "project": "alpha",
        "id": node_id,
        "name": node_id.rpartition("::")[2].split("@")[0] or node_id,
        "type": kind,
        "file_path": path,
        "origin": "search",
    }


def test_a_method_hit_is_followed_by_its_callers_and_its_impact() -> None:
    """The bare name and its file, so the symbol tools resolve one node."""
    entries = [hit("src/a/b.py::.run()@L3", "method", "src/a/b.py")]
    calls = context.follow_ups(
        "q", "alpha", None, "source", 12000, entries, False, None
    )
    assert [call["tool"] for call in calls] == ["find_callers", "impact_analysis"]
    assert calls[0]["arguments"] == {
        "symbol": "run",
        "file_path": "src/a/b.py",
        "project": "alpha",
    }


def test_a_class_hit_is_followed_by_its_impact_alone() -> None:
    """Callers of a class are only mentions, so they are not offered."""
    entries = [hit("src/a/b.py::Job@L3", "class", "src/a/b.py")]
    calls = context.follow_ups(
        "q", "alpha", None, "source", 12000, entries, False, None
    )
    assert [call["tool"] for call in calls] == ["impact_analysis"]


def test_a_summary_packet_is_followed_by_its_directory_and_the_source() -> None:
    """A file hit leads to the directory holding it, the root as ./."""
    entries = [hit("README.md", "file", "README.md")]
    calls = context.follow_ups(
        "q", "alpha", None, "summary", 12000, entries, False, None
    )
    assert calls[0] == {
        "tool": "get_overview",
        "arguments": {"path": "./", "project": "alpha"},
        "why": "what ./ holds, a level at a time",
    }
    assert calls[1]["arguments"]["detail"] == "source"


def test_no_more_than_three_calls_are_named() -> None:
    """A symbol hit in a cut summary packet still names three."""
    entries = [hit("src/a/b.py::.run()@L3", "method", "src/a/b.py")]
    calls = context.follow_ups(
        "q", "alpha", None, "summary", 12000, entries, True, "hop1"
    )
    assert len(calls) == context.MAX_FOLLOW_UPS
    assert calls[0]["tool"] == "get_context"
    assert calls[0]["arguments"]["include_chunks"] is False


def test_a_truncated_packet_is_followed_by_a_larger_budget_up_to_the_cap() -> None:
    """Twice the budget, never past the largest one allowed."""
    entries = [hit("README.md", "file", "README.md")]
    calls = context.follow_ups("q", None, None, "source", 40000, entries, True, None)
    assert calls[-1]["arguments"] == {
        "query": "q",
        "project": "*",
        "detail": "source",
        "token_budget": context.MAX_TOKEN_BUDGET,
    }
    full = context.follow_ups(
        "q", None, None, "source", context.MAX_TOKEN_BUDGET, entries, True, None
    )
    assert full == []


def test_a_packet_names_its_follow_ups_within_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are charged like any entry, and left out when they do not fit."""
    Stage(monkeypatch)
    packet = build(Deadline(60), detail="summary")
    assert [call["tool"] for call in packet["follow_up"]] == [
        "get_overview",
        "get_context",
    ]
    assert list(packet).index("follow_up") == list(packet).index("knowledge") + 1
    tight = context.build_context(
        "q",
        "alpha",
        None,
        3,
        200,
        dict(DEFAULT_EXPAND),
        True,
        True,
        "summary",
        Deadline(60),
    )
    assert tight["budget"]["used"] <= 200


def test_a_search_out_of_time_names_the_same_question_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one call that can help an empty packet."""
    Stage(monkeypatch)
    monkeypatch.setattr(context, "hybrid_search", raising("search"))
    packet = build(Deadline(60))
    assert [call["tool"] for call in packet["follow_up"]] == ["get_context"]
    assert packet["budget"]["used"] > 0


def test_a_given_watch_is_the_one_lapped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The eval reads the stages of a packet off the watch it handed in."""
    Stage(monkeypatch)
    watch = Stopwatch()
    context.build_context(
        "q", "alpha", None, 3, 60000, dict(DEFAULT_EXPAND), True, True, watch=watch
    )
    assert {"rerank", "hop1", "assemble"} <= set(watch.spent)


@pytest.mark.parametrize("switch", ["1", "0"])
def test_the_switch_decides_whether_the_graph_orders_a_packet(
    monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Off, every hit comes first; what is asked next is the same either way."""
    Stage(monkeypatch)
    monkeypatch.setenv("MCP_GRAPH_RANK", switch)

    def rows(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        first = neighbour_rows(frontier[:1])[0]
        test = {**first, "node_id": "tests/test_a.py", "file_path": "tests/test_a.py"}
        return [{**test, "relation_type": "imports", "direction": "incoming"}]

    scores = iter([0.03, 0.01, 0.005])
    monkeypatch.setattr(
        context,
        "rerank",
        lambda found, *args: [{"row": row, "score": next(scores)} for row in found],
    )
    monkeypatch.setattr(context, "fetch_neighbours", rows)
    packet = context.build_context(
        "which tests", "alpha", None, 3, 60000, dict(DEFAULT_EXPAND), True, True
    )
    origins = [one["origin"] for one in packet["entries"]]
    after = ["search", "expansion", "search", "search"]
    before = ["search", "search", "search", "expansion"]
    assert origins == (after if switch == "1" else before)
    assert (
        packet["follow_up"][0]["arguments"]
        == context.follow_ups(
            "which tests",
            "alpha",
            None,
            packet["detail"],
            60000,
            [one for one in packet["entries"] if one["origin"] == "search"],
            False,
            None,
        )[0]["arguments"]
    )


SUBJECT = "src/b.py::store"
WITNESSES = ["tests/test_b.py::test_kept", "tests/test_b.py::test_read"]
SCORES = {
    "s0.py": 0.03,
    "s1.py": 0.02,
    "s2.py": 0.01,
    **dict.fromkeys(WITNESSES, 0.009),
}


def witness_row(node_id: str, vector_rank: int) -> dict[str, Any]:
    """Return a test function the vector half ranked high and the reranker did not."""
    return {
        **seed_row(0),
        "id": node_id,
        "name": node_id.split("::")[1],
        "type": "function",
        "file_path": node_id.split("::")[0],
        "lexical_rank": None,
        "vector_rank": vector_rank,
    }


class Witnessed(Stage):
    """Three hits, and two tests below them that call one symbol."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tests: int = 2) -> None:
        """Answer the tests' edges apart from the hops of the hits."""
        super().__init__(monkeypatch)
        self.frontiers: list[list[str]] = []
        rows = [seed_row(n) for n in range(3)]
        rows += [witness_row(node, 2 + 2 * n) for n, node in enumerate(WITNESSES)]
        found = {"rows": rows, "vectorAvailable": True}
        monkeypatch.delenv("MCP_GRAPH_RANK", raising=False)
        monkeypatch.setattr(context, "hybrid_search", lambda *a, **k: found)
        monkeypatch.setattr(
            context,
            "rerank",
            lambda rows, *args: [
                {"row": row, "score": SCORES[row["id"]]} for row in rows
            ],
        )
        monkeypatch.setattr(context, "fetch_neighbours", self.neighbours)
        monkeypatch.setattr(
            context, "tests_calling", lambda keys, *rest: dict.fromkeys(keys, tests)
        )

    def neighbours(self, frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        """Answer the symbol the tests call, or one callee of every hit."""
        self.frontiers.append([one["id"] for one in frontier])
        if frontier[0]["id"] not in WITNESSES:
            return neighbour_rows(frontier)
        return [
            {
                **neighbour_rows([one])[0],
                "node_id": SUBJECT,
                "name": "store",
                "file_path": "src/b.py",
                "test": False,
            }
            for one in frontier
        ]


def built(query: str = "q", rerank_enabled: bool = True) -> dict[str, Any]:
    """Run build_context over three seeds for a source packet."""
    return context.build_context(
        query,
        "alpha",
        None,
        3,
        60000,
        dict(DEFAULT_EXPAND),
        True,
        rerank_enabled,
        "source",
    )


def test_the_symbol_two_found_tests_call_joins_the_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No hit reaches it; the tests below the seeds name it, with its source."""
    Witnessed(monkeypatch)
    entries = built()["entries"]
    assert ids({"entries": entries})[:4] == ["s0.py", SUBJECT, "s1.py", "s2.py"]
    assert entries[1]["why"] == "called by the tests the search found"
    assert entries[1]["chunk"] == "text"


def test_a_symbol_many_tests_call_stays_out_of_the_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two of a hundred tests share a fixture rather than name a subject."""
    Witnessed(monkeypatch, tests=100)
    assert SUBJECT not in ids(built())


@pytest.mark.parametrize(
    ("query", "rerank_enabled"),
    [("which tests cover the store", True), ("q", False)],
)
def test_a_question_about_tests_or_no_rerank_asks_nothing_of_the_tests(
    monkeypatch: pytest.MonkeyPatch, query: str, rerank_enabled: bool
) -> None:
    """Only the hops run, and the symbol is not in the packet."""
    stage = Witnessed(monkeypatch)
    packet = built(query, rerank_enabled)
    assert all(WITNESSES[0] not in frontier for frontier in stage.frontiers)
    assert SUBJECT not in ids(packet)


def test_the_tests_out_of_time_keep_the_hits_and_their_hops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The packet is cut at the links, and holds what the hops reached."""
    stage = Witnessed(monkeypatch)

    def hops_only(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        if frontier[0]["id"] in WITNESSES:
            raise DeadlineHit("links")
        return stage.neighbours(frontier)

    monkeypatch.setattr(context, "fetch_neighbours", hops_only)
    packet = built()
    assert packet["cut_at"] == "links"
    assert ids(packet)[:3] == ["s0.py", "s1.py", "s2.py"]
    assert SUBJECT not in ids(packet)
    assert len(packet["entries"]) == 6


def test_a_hit_reaches_links_from_itself_its_file_and_its_directory() -> None:
    """Nearest first, no directory further up, and never the root."""
    rows = [
        {"project": "alpha", "id": "a/b/c.py::f()@L3", "file_path": "a/b/c.py"},
        {"project": "alpha", "id": "a/d.py", "file_path": "a/d.py"},
        {"project": "alpha", "id": "./", "file_path": None},
    ]
    near = context.near_nodes(rows)
    first = ("alpha", "a/b/c.py::f()@L3")
    assert near[("alpha", "a/b/c.py::f()@L3")] == (0, 0, first)
    assert near[("alpha", "a/b/c.py")] == (0, 1, first)
    assert near[("alpha", "a/b/")] == (0, 2, first)
    assert near[("alpha", "a/d.py")] == (1, 0, ("alpha", "a/d.py"))
    assert near[("alpha", "a/")] == (1, 1, ("alpha", "a/d.py"))
    assert ("alpha", "./") not in near


def link_row(near_id: str, far_id: str, direction: str = "incoming") -> dict[str, Any]:
    """One link from a node of alpha to a node of beta."""
    return {
        "near_project": "alpha",
        "near_id": near_id,
        "far_project": "beta",
        "far_id": far_id,
        "relation_type": "uses_image",
        "direction": direction,
        "kind": "image",
        "name": "alpha-worker",
        "origin": "matched",
        "project_type": "codebase",
        "far_name": far_id,
        "far_type": "file",
        "far_file": far_id,
        "far_summary": "runs the worker",
        "summary_source": None,
    }


def test_linked_nodes_of_other_projects_come_last_and_a_few_per_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three per hit, nearest link first, each saying how it is linked."""
    stage = Stage(monkeypatch)
    asked: list[Any] = []

    def around(near: list[dict[str, str]], per_node: int, *rest: object) -> list[Any]:
        asked.append((near, per_node))
        return [
            *[link_row("s0.py", f"far{n}.yaml", "outgoing") for n in range(1, 5)],
            link_row("s1.py", "compose.yml"),
        ]

    stage.links = around
    packet = build(Deadline(60))
    near, per_node = asked[0]
    assert per_node == 3
    assert {"project": "alpha", "id": "./"} not in near
    origins = [entry.get("project") for entry in packet["entries"]]
    assert origins[-4:] == ["beta"] * 4
    linked = [entry for entry in packet["entries"] if entry.get("project") == "beta"]
    assert [entry["id"] for entry in linked] == [
        "far1.yaml",
        "compose.yml",
        "far2.yaml",
        "far3.yaml",
    ]
    assert linked[0]["why"] == "uses_image from s0.py"
    assert linked[1]["why"] == "uses_image into s1.py"
    crossing = [one for one in packet["relationships"] if "to_project" in one]
    assert crossing[0] == {
        "project": "alpha",
        "from": "s0.py",
        "relation": "uses_image",
        "to": "far1.yaml",
        "to_project": "beta",
        "direction": "outgoing",
    }


def test_links_switched_off_are_never_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Links switched off by expand never reach the database."""
    stage = Stage(monkeypatch)
    stage.links = raising("crossing")
    expand = {**DEFAULT_EXPAND, "linked": 0}
    packet = context.build_context(
        "q", "alpha", None, 3, 60000, expand, True, True, "source", Deadline(60)
    )
    assert "cut_at" not in packet


def test_links_out_of_time_keep_the_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hits stay, and the packet names the stage; the first hop shared it."""
    stage = Stage(monkeypatch)
    stage.links = raising("crossing")
    packet = build(Deadline(60))
    assert packet["cut_at"] == "crossing"
    assert [entry["origin"] for entry in packet["entries"]] == ["search"] * 3


def test_the_links_tier_is_switched_by_expand_links() -> None:
    """On by default, 0 turns it off, and more than one hop is one."""
    assert scope.read_expand({})["linked"] == 1
    assert scope.read_expand({"expand": {"links": 0}})["linked"] == 0
    assert scope.read_expand({"expand": {"links": 5}})["linked"] == 1


def test_the_links_share_the_transaction_of_the_first_hop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One bound and one commit for both, each cancel charged to its own stage."""
    sent: list[Any] = []

    def queries(statements: list[Any], deadline: Deadline) -> list[list[Any]]:
        sent.append([(one.stage, one.prepared) for one in statements])
        return [[], []]

    monkeypatch.setattr(context, "bounded_queries", queries)
    near = [{"project": "alpha", "id": "s0.py"}]
    frontier = [{"project": "alpha", "id": "s0.py"}]
    assert context.fetch_first_hop(frontier, near, 3, Deadline(60)) == ([], [])
    assert sent == [[("hop1", None), ("crossing", "links_around")]]


def test_no_near_node_runs_the_first_hop_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Links switched off leave the first hop as it was."""
    monkeypatch.setattr(context, "bounded_queries", raising("crossing"))
    monkeypatch.setattr(context, "fetch_neighbours", lambda *args: ["row"])
    assert context.fetch_first_hop([], [], 3, Deadline(60)) == (["row"], [])


def test_a_hit_of_a_project_without_links_asks_for_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first hop runs alone when no best hit's project takes part in a link."""
    stage = Stage(monkeypatch)
    stage.links = raising("crossing")
    monkeypatch.setattr(context, "linked_projects", lambda: frozenset({"beta"}))
    packet = build(Deadline(60))
    assert "cut_at" not in packet
    assert len(packet["entries"]) == 6


def graph_row(
    seed: str, node: str, kind: str, relation: str, direction: str
) -> dict[str, Any]:
    """One edge of the fake project, as the neighbour query answers it."""
    return {
        "project": "alpha",
        "project_type": "codebase",
        "seed_id": seed,
        "node_id": node,
        "name": node.rpartition("::")[2],
        "type": kind,
        "file_path": "api.py",
        "relation_type": relation,
        "direction": direction,
        "start_line": None,
        "end_line": None,
        "summary": "Described.",
        "chunk": None,
    }


@pytest.mark.parametrize("routed", [True, False])
def test_a_router_is_passed_through_to_its_routes(
    monkeypatch: pytest.MonkeyPatch, routed: bool
) -> None:
    """A file's router leads on to its routes, with their paths; nothing else does."""
    router, route = "api.py::api@L3", "api.py::GET /api/items@L6"
    hops: list[list[str]] = []

    def neighbours(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        hops.append([seed["id"] for seed in frontier])
        if len(hops) == 1:
            kind = "router" if routed else "function"
            return [graph_row("api.py", router, kind, "contains", "outgoing")]
        return [
            graph_row(router, "api.py", "file", "contains", "incoming"),
            graph_row(router, route, "route", "contains", "outgoing"),
            graph_row(router, "beta.py::sub@L1", "router", "mounts", "outgoing"),
        ]

    paths = [
        {"project": "alpha", "node_id": route, "method": "GET"}
        | {"full_path": "/api/items", "mounted": True},
        {"project": "alpha", "node_id": route, "method": "GET"}
        | {"full_path": "/items", "mounted": False},
    ]
    found = {"rows": [seed_row(0) | {"id": "api.py"}], "vectorAvailable": False}
    monkeypatch.setattr(context, "hybrid_search", lambda *args, **kwargs: found)
    monkeypatch.setattr(
        context,
        "rerank",
        lambda rows, *args: [{"row": row, "score": 1.0} for row in rows],
    )
    monkeypatch.setattr(context, "fetch_neighbours", neighbours)
    monkeypatch.setattr(context, "knowledge_for", lambda nodes: [])
    monkeypatch.setattr(context.db, "query", lambda sql, params=None: [])
    monkeypatch.setattr(
        context,
        "bounded_query",
        lambda sql, *args: paths if sql == context.ROUTE_PATHS else [],
    )
    packet = context.build_context(
        "q", "alpha", None, 1, 60000, dict(context.DEFAULT_EXPAND), False, True
    )
    entries = {entry["id"]: entry for entry in packet["entries"]}
    if not routed:
        assert hops == [["api.py"]]
        assert route not in entries
        return
    assert hops == [["api.py"], [router]]
    assert set(entries) == {"api.py", router, route}
    assert entries[route]["why"] == "indirect defined in api.py::api@L3"
    assert entries[route]["paths"] == ["GET /api/items"]
    assert entries[route]["partial_paths"] == ["GET /items"]


@pytest.mark.parametrize(
    ("query", "kept"), [("Which HTTP paths are served?", True), ("q", False)]
)
def test_a_route_question_keeps_the_routers_of_a_low_hit(
    monkeypatch: pytest.MonkeyPatch, query: str, kept: bool
) -> None:
    """The fifth hit defines nothing in a packet, unless the routes are asked about."""
    router, route = "api.py::api@L3", "api.py::GET /api/items@L6"

    def neighbours(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        below = {"api.py": (router, "router"), router: (route, "route")}
        return [
            graph_row(seed["id"], *below[seed["id"]], "contains", "outgoing")
            for seed in frontier
            if seed["id"] in below
        ]

    hits = [seed_row(n) for n in range(4)] + [seed_row(4) | {"id": "api.py"}]
    found = {"rows": hits, "vectorAvailable": False}
    monkeypatch.setattr(context, "hybrid_search", lambda *args, **kwargs: found)
    monkeypatch.setattr(
        context,
        "rerank",
        lambda rows, *args: [{"row": row, "score": 1.0} for row in rows],
    )
    monkeypatch.setattr(context, "fetch_neighbours", neighbours)
    monkeypatch.setattr(context, "knowledge_for", lambda nodes: [])
    monkeypatch.setattr(context.db, "query", lambda sql, params=None: [])
    monkeypatch.setattr(context, "bounded_query", lambda *args: [])
    packet = context.build_context(
        query, "alpha", None, 5, 60000, dict(context.DEFAULT_EXPAND), False, True
    )
    ids = {entry["id"] for entry in packet["entries"]}
    assert ({router, route} <= ids) is kept
    assert not ({router, route} & ids) or kept


@pytest.mark.parametrize(
    ("query", "asked"),
    [
        ("Which HTTP paths does the worker serve?", True),
        ("Which routes does the API expose?", True),
        ("What handles the login endpoint?", True),
        ("Which HTTP calls go to the payment gateway?", False),
        ("How are refunds retried?", False),
    ],
)
def test_a_question_about_serving_is_about_routes(query: str, asked: bool) -> None:
    """HTTP alone may be a client's; beside a word of serving it is a server's."""
    assert context.asks_routes(query) is asked


def test_a_heading_of_a_code_project_brings_no_document_along(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file of a symbol comes with it; the file and folders of a heading do not."""
    symbol = {**seed_row(0), "id": "a.py::f@L1", "name": "f", "type": "function"}
    heading = {**seed_row(1), "id": "README.md::Install", "type": "heading"}
    heading["file_path"] = "README.md"

    def containers(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        return [
            {
                **neighbour_rows([seed])[0],
                "node_id": seed["id"].split("::")[0],
                "type": "file",
                "relation_type": "contains",
                "direction": "incoming",
            }
            for seed in frontier
        ]

    asked: list[list[dict[str, str]]] = []
    Stage(monkeypatch)
    found = {"rows": [symbol, heading], "vectorAvailable": False}
    monkeypatch.setattr(context, "hybrid_search", lambda *a, **k: found)
    monkeypatch.setattr(context, "fetch_neighbours", containers)
    monkeypatch.setattr(
        context, "fetch_first_hop", lambda frontier, *rest: (containers(frontier), [])
    )
    monkeypatch.setattr(
        context, "fetch_ancestors", lambda seeds, *rest: asked.append(seeds) or []
    )
    expand = {tier: 1 for tier in ("caller", "callee", "test", "defines", "import")}
    packet = context.build_context(
        "q", "alpha", None, 5, 60000, expand, True, True, detail="summary"
    )
    ids = {entry["id"] for entry in packet["entries"]}
    assert {"a.py::f@L1", "README.md::Install", "a.py"} <= ids
    assert "README.md" not in ids
    assert asked == [[{"project": "alpha", "id": "a.py::f@L1"}]]


def test_a_document_of_a_code_project_brings_no_heading_along(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file lists the symbols it defines, a Markdown file not its headings."""
    code = {**seed_row(0), "id": "a.py", "name": "a.py", "type": "file"}
    doc = {**seed_row(1), "id": "README.md", "name": "README.md", "type": "file"}
    doc["file_path"] = "README.md"
    defined = {
        "a.py": ("a.py::f@L1", "function"),
        "README.md": ("README.md::Install", "heading"),
    }

    def defines(frontier: list[dict[str, str]], *rest: object) -> list[Any]:
        return [
            {
                **neighbour_rows([seed])[0],
                "node_id": defined[seed["id"]][0],
                "type": defined[seed["id"]][1],
                "relation_type": "contains",
                "direction": "outgoing",
            }
            for seed in frontier
            if seed["id"] in defined
        ]

    Stage(monkeypatch)
    found = {"rows": [code, doc], "vectorAvailable": False}
    monkeypatch.setattr(context, "hybrid_search", lambda *a, **k: found)
    monkeypatch.setattr(context, "fetch_neighbours", defines)
    monkeypatch.setattr(
        context, "fetch_first_hop", lambda frontier, *rest: (defines(frontier), [])
    )
    monkeypatch.setattr(context, "fetch_ancestors", lambda *a: [])
    expand = {tier: 1 for tier in ("caller", "callee", "test", "defines", "import")}
    packet = context.build_context(
        "q", "alpha", None, 5, 60000, expand, True, True, detail="summary"
    )
    ids = {entry["id"] for entry in packet["entries"]}
    assert {"a.py", "README.md", "a.py::f@L1"} <= ids
    assert "README.md::Install" not in ids


def test_a_packet_shows_the_commits_kept_and_owes_only_what_it_carries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Set before the budget is spent; an entry the budget dropped asks nothing."""
    Stage(monkeypatch)
    owed: list[tuple[str, set[str], bool]] = []
    shown = {"s0.py": "abc"}

    def lookup(project: str, node_ids: Any) -> gitlinks.Found:  # noqa: ANN401
        ids = list(node_ids)
        missing = {one: one for one in ids if one not in shown}
        return gitlinks.Found(
            {k: v for k, v in shown.items() if k in ids}, missing, False
        )

    monkeypatch.setattr(gitlinks, "lookup", lookup)
    monkeypatch.setattr(
        gitlinks,
        "owe",
        lambda project, paths, head: owed.append((project, set(paths), head)),
    )
    packet = build(Deadline(60))
    by_id = {entry["id"]: entry for entry in packet["entries"]}
    assert by_id["s0.py"]["commit"] == "abc"
    assert "commit" not in by_id["s1.py"]
    assert owed == [("alpha", set(by_id) - {"s0.py"}, False)]


@pytest.mark.parametrize(
    ("query", "kept"),
    [
        ("Where is the bearer token read?", False),
        ("Who admits the aws_subnet of the web circuit?", True),
        ("Who reaches 192.0.2.53?", True),
    ],
)
def test_a_shared_network_answers_only_a_question_about_networks(
    monkeypatch: pytest.MonkeyPatch, query: str, kept: bool
) -> None:
    """Any hit holding an address has one; the other links stay either way."""
    stage = Stage(monkeypatch)
    network = {**link_row("s0.py", "firewall.yaml"), "relation_type": "in_network"}
    stage.links = lambda near, per_node, *rest: [
        network,
        link_row("s1.py", "compose.yml"),
    ]
    packet = context.build_context(
        query,
        "alpha",
        None,
        3,
        60000,
        dict(DEFAULT_EXPAND),
        True,
        True,
        "source",
        Deadline(60),
    )
    linked = [
        entry["id"] for entry in packet["entries"] if entry.get("project") == "beta"
    ]
    assert linked == (["firewall.yaml", "compose.yml"] if kept else ["compose.yml"])

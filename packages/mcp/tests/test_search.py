"""How a query becomes the terms the lexical half searches by."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from psycopg2.errors import QueryCanceled

from enggraph.core import storage
from enggraph.mcp import search
from enggraph.mcp.deadline import Deadline, DeadlineHit
from enggraph.mcp.search import (
    hybrid_search,
    lexical_terms,
    mode_note,
    stem,
    whole_terms,
)

VECTOR = [0.25, 0.5]


class Recorder:
    """A database that keeps what it was asked and answers with no rows."""

    def __init__(self) -> None:
        """Start with nothing asked."""
        self.asked: list[tuple[str, list[Any]]] = []
        self.scope: list[dict[str, Any]] = []

    def query(self, sql: str, params: list[Any] | None = None) -> list[Any]:
        """Keep the statement and its parameters; only the scope has rows."""
        self.asked.append((sql, list(params or [])))
        return self.scope if sql == search.SCOPE else []

    def hybrid(self) -> list[Any]:
        """Return the parameters the search statement was run with."""
        return next(params for sql, params in self.asked if sql == search.HYBRID)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """Stand in for the database and for the trees."""
    recorder = Recorder()

    @contextmanager
    def transaction() -> Iterator[Recorder]:
        yield recorder

    monkeypatch.setattr(search.db, "transaction", transaction)
    monkeypatch.setattr(search, "read_ranges", lambda wanted, deadline=None: [])
    return recorder


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stand in for an embedding server, and return the queries it was sent."""
    sent: list[str] = []

    def embed(query: str, project: str | None, timeout: float = 5) -> list[float]:
        sent.append(query)
        return VECTOR

    monkeypatch.setattr(search, "embed_query", embed)
    return sent


def test_a_plural_or_a_tense_is_cut_to_a_searchable_root() -> None:
    """The index does not stem, so the query is cut and searched as a prefix."""
    assert stem("refunds") == "refund"
    assert stem("changed") == "chang"
    assert stem("queries") == "quer"
    assert stem("stopped") == "stop"


def test_a_root_shorter_than_four_letters_is_not_cut_to() -> None:
    """A three-letter prefix matches half the dictionary."""
    assert stem("uses") == "uses"
    assert stem("files") == "file"


def test_a_consonant_is_undoubled_only_after_a_verb_ending() -> None:
    """`calls` is a plural, not `stopped`."""
    assert stem("calls") == "call"


def test_the_content_words_of_a_question_are_ored_as_prefixes() -> None:
    """Stopwords go, short roots stay whole."""
    terms = lexical_terms("how does the indexer skip a file that has not changed")
    assert terms["terms"] == ["indexer:*", "skip:*", "file:*", "has", "not", "chang:*"]


def test_camel_and_snake_case_split_the_way_the_index_splits_them() -> None:
    """Or the query and the index disagree about what a word is."""
    assert lexical_terms("where is PendingRefund handled")["terms"] == [
        "pend:*",
        "refund:*",
        "handl:*",
    ]
    assert lexical_terms("queue_depth of HTTPServer")["terms"] == [
        "queue:*",
        "depth:*",
        "http:*",
        "server:*",
    ]


def test_websearch_syntax_is_kept_when_the_caller_wrote_operators() -> None:
    """Quotes, OR and a leading minus are honoured as written."""
    assert lexical_terms('"file hash" -test')["terms"] is None
    assert lexical_terms("queue OR lease")["terms"] is None


def test_nothing_but_stopwords_falls_back_to_websearch() -> None:
    """An empty OR would match nothing at all."""
    assert lexical_terms("how is the")["terms"] is None


def test_identifier_shaped_tokens_become_name_patterns() -> None:
    """They name a symbol, and a symbol is found by its name."""
    names = lexical_terms("where is readLimit and queue_depth set")["names"]
    assert names == ["%readlimit%", "%queue_depth%"]


def test_an_identifier_is_kept_whole_as_the_index_reads_it() -> None:
    """Camel humps are split, as lexical_words() splits them in a chunk."""
    assert whole_terms("where is readLimit and queue_depth set") == [
        "read Limit",
        "queue_depth",
    ]
    assert whole_terms("who calls AuthService.login or Queue::push") == [
        "Auth Service.login",
        "Queue::push",
    ]
    assert whole_terms("is web-01.example.com up") == ["web-01.example.com"]


def test_a_query_without_an_identifier_has_nothing_to_keep_whole() -> None:
    """Plain words, a prose hyphen, a version and an abbreviation are not names."""
    assert whole_terms("how is a read-only file hashed, e.g. on 1.0.0") == []
    assert whole_terms("utf8 queue") == []


def test_websearch_syntax_is_not_second_guessed_by_a_phrase() -> None:
    """The caller wrote the query as it is to be matched."""
    assert whole_terms('"queue_depth" -test') == []


def test_the_default_mode_runs_both_halves(
    asked: Recorder, embedded: list[str]
) -> None:
    """What was passed before, and the switch that keeps the lexical half."""
    found = hybrid_search("alpha", None, "queue depth", 20)
    terms = lexical_terms("queue depth")
    assert embedded == ["queue depth"]
    assert asked.hybrid() == [
        "alpha",
        None,
        "%queue depth%",
        "queue depth",
        search.vector_literal(VECTOR),
        60,
        240,
        terms["terms"],
        terms["names"],
        search.DF_CAP,
        False,
        terms["words"],
        True,
        terms["whole"],
        [],
        [],
        [],
        True,
    ]
    assert found["vectorAvailable"]


def test_lexical_mode_makes_no_embedding_call(
    asked: Recorder, embedded: list[str]
) -> None:
    """The vector goes in as NULL, so its half matches nothing."""
    found = hybrid_search("alpha", None, "queue depth", 20, mode="lexical")
    params = asked.hybrid()
    assert embedded == []
    assert params[4] is None
    assert params[12] is True
    assert not found["vectorAvailable"]


def test_vector_mode_switches_the_lexical_half_off(
    asked: Recorder, embedded: list[str]
) -> None:
    """No terms, no name patterns, and the switch every lexical list reads."""
    hybrid_search("alpha", None, "where is queue_depth set", 20, mode="vector")
    params = asked.hybrid()
    assert params[4] == search.vector_literal(VECTOR)
    assert (params[7], params[8], params[11]) == (None, [], [])
    assert params[12] is False
    assert params[13] == []


def test_vector_mode_without_a_vector_runs_no_statement(
    asked: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never a silent answer from the other half."""
    monkeypatch.setattr(search, "embed_query", lambda query, project, timeout=5: None)
    found = hybrid_search("alpha", None, "queue depth", 20, mode="vector")
    assert asked.asked == []
    assert found == {"rows": [], "vectorAvailable": False, "embedded": False}


def test_every_lexical_list_reads_the_switch() -> None:
    """Seven selects gather by words or names; the vector list does not."""
    assert search.HYBRID.count("$13::boolean") == 7
    vector_half = search.HYBRID.split("vector_hits AS (")[1].split("fused AS (")[0]
    assert "$13" not in vector_half


def test_the_scope_is_resolved_before_the_search(
    asked: Recorder, embedded: list[str]
) -> None:
    """The planner reads a list of names; it cannot read through a join."""
    hybrid_search("alpha", "docs", "queue depth", 20)
    statements = [sql for sql, _ in asked.asked]
    assert statements.index(search.SCOPE) < statements.index(search.HYBRID)
    assert next(p for sql, p in asked.asked if sql == search.SCOPE) == [
        "alpha",
        "docs",
    ]


def test_every_lexical_list_names_its_projects() -> None:
    """Two lists over nodes and four over chunks, none through the join."""
    assert search.HYBRID.count("ANY($15::text[])") == 6
    lexical_half = search.HYBRID.split("vector_hits AS (")[0]
    assert lexical_half.count("JOIN scope") == 0


def test_a_filled_project_is_matched_by_its_stored_summary_words(
    asked: Recorder, embedded: list[str]
) -> None:
    """The rest of the scope has its summaries parsed, as before the table."""
    asked.scope = [
        {"name": "alpha", "filled": True},
        {"name": "beta", "filled": False},
    ]
    hybrid_search(None, None, "queue depth", 20)
    assert asked.hybrid()[14:17] == [["alpha", "beta"], ["alpha"], ["beta"]]
    stored = search.HYBRID.split("lex_summaries AS (")[1].split("UNION ALL")[0]
    assert "summary_words AS w" in stored
    assert "ANY($16::text[])" in stored
    assert "lexical_words" not in stored


def test_a_sentence_is_not_compared_with_node_names(
    asked: Recorder, embedded: list[str]
) -> None:
    """Its identifiers still are: they come through the name patterns."""
    hybrid_search("alpha", None, "where is queue_depth read by the retry loop", 20)
    params = asked.hybrid()
    assert params[17] is False
    assert params[8] == ["%queue_depth%"]
    names = search.HYBRID.split("lex_names AS (")[1].split("ORDER BY")[0]
    whole, patterns = names.split("OR n.name ILIKE ANY($9::text[])")
    assert "$18::boolean" in whole
    assert whole.count("$3") == 2 and whole.count("$4") == 2
    assert "$18" not in patterns


def test_a_summary_is_parsed_only_where_no_words_are_stored() -> None:
    """Every read of lexical_words sits behind the list of unfilled projects."""
    lexical_half = search.HYBRID.split("lex_dirs AS (")[0]
    assert lexical_half.count("lexical_words(") == 3
    assert lexical_half.count("ANY($17::text[])") == 2


def test_search_and_the_table_agree_on_which_summaries_match() -> None:
    """The rule the rows are written by is the rule the parsed path keeps."""
    flat = " ".join(search.HYBRID.split())
    assert flat.count(storage.SUMMARY_MATCHED) == 2


def test_the_note_names_the_mode_that_was_asked_for() -> None:
    """A missing half that was asked for is not a missing embedder."""
    nothing = {"rows": [], "vectorAvailable": False, "embedded": False}
    both = {"rows": [{"vector_rank": 1}], "vectorAvailable": True, "embedded": True}
    assert mode_note("lexical", nothing).startswith("Mode lexical: ")
    assert "unavailable" not in mode_note("lexical", nothing)
    assert mode_note("vector", both).startswith("Mode vector: ")
    assert mode_note("hybrid", both) == "Mode hybrid."
    assert mode_note("hybrid", nothing).startswith("Mode hybrid. Semantic half")


class Cancelling(Recorder):
    """A database whose search statement runs past its timeout."""

    def query(self, sql: str, params: list[Any] | None = None) -> list[Any]:
        """Keep the statement, and cancel the search one."""
        rows = super().query(sql, params)
        if sql == search.HYBRID:
            raise QueryCanceled()
        return rows


def test_the_search_statement_is_held_to_the_time_left(
    asked: Recorder, embedded: list[str]
) -> None:
    """The timeout is set inside the transaction, before the statement runs."""
    hybrid_search("alpha", None, "queue depth", 20, deadline=Deadline(30))
    sql, params = asked.asked[0]
    assert "set_config('statement_timeout'" in sql
    assert params[0].endswith("ms")
    assert 0 < int(params[0].removesuffix("ms")) <= 30000


def test_a_cancelled_search_is_a_deadline_hit(
    monkeypatch: pytest.MonkeyPatch, embedded: list[str]
) -> None:
    """The cancellation names the stage instead of reaching the caller raw."""
    recorder = Cancelling()

    @contextmanager
    def transaction() -> Iterator[Recorder]:
        yield recorder

    monkeypatch.setattr(search.db, "transaction", transaction)
    with pytest.raises(DeadlineHit) as hit:
        hybrid_search("alpha", None, "queue depth", 20, deadline=Deadline(30))
    assert hit.value.stage == "search"


def test_a_cancelled_search_without_a_deadline_stays_an_error(
    monkeypatch: pytest.MonkeyPatch, embedded: list[str]
) -> None:
    """Only a deadline the caller set turns a cancellation into a cut."""
    recorder = Cancelling()

    @contextmanager
    def transaction() -> Iterator[Recorder]:
        yield recorder

    monkeypatch.setattr(search.db, "transaction", transaction)
    with pytest.raises(QueryCanceled):
        hybrid_search("alpha", None, "queue depth", 20)


def test_the_snippets_are_not_read_when_they_are_not_wanted(
    monkeypatch: pytest.MonkeyPatch, asked: Recorder
) -> None:
    """A caller that shows none spares the trees the read."""

    def read(*_: object) -> list[str | None]:
        raise AssertionError("a tree was read")

    monkeypatch.setattr(search, "with_snippets", read)
    found = hybrid_search("alpha", None, "queue", 20, mode="lexical", snippets=False)
    assert found["rows"] == []
    with pytest.raises(AssertionError, match="a tree was read"):
        hybrid_search("alpha", None, "queue", 20, mode="lexical")


def test_a_spent_deadline_runs_no_statement(
    asked: Recorder, embedded: list[str]
) -> None:
    """Nothing is sent to the database once the time is gone."""
    with pytest.raises(DeadlineHit):
        hybrid_search("alpha", None, "queue depth", 20, deadline=Deadline(0))
    assert asked.asked == []


def test_a_docstring_hit_shows_its_lines_from_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The author's words are read where they stand, beside the model's summary."""
    wanted: list[dict[str, Any]] = []

    def read(
        ranges: list[dict[str, Any]], deadline: Deadline | None = None
    ) -> list[str]:
        wanted.extend(ranges)
        return ['"""Skip a file whose hash is unchanged."""']

    monkeypatch.setattr(search, "read_ranges", read)
    row = {
        "project": "alpha",
        "file_path": "src/a.py",
        "start_line": 4,
        "end_line": 4,
        "matched": "docstring",
        "summary": "Hashes a file.",
    }
    shown = search.with_snippets([row])[0]
    assert wanted == [{"project": "alpha", "path": "src/a.py", "start": 4, "end": 4}]
    assert shown["snippet"] == '"""Skip a file whose hash is unchanged."""'


def test_a_section_hit_shows_the_lines_that_hold_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heading found by its section's words points at the run."""
    wanted: list[dict[str, Any]] = []

    def read(
        ranges: list[dict[str, Any]], deadline: Deadline | None = None
    ) -> list[str]:
        wanted.extend(ranges)
        return ["Restore the snapshot."]

    monkeypatch.setattr(search, "read_ranges", read)
    row = {
        "project": "alpha",
        "file_path": "docs/runbook.md",
        "start_line": 30,
        "end_line": 44,
        "matched": "section",
        "summary": "Stop the workers first.",
    }
    shown = search.with_snippets([row])[0]
    assert (wanted[0]["start"], wanted[0]["end"]) == (30, 44)
    assert shown["snippet"] == "Restore the snapshot."


def test_a_yaml_value_hit_shows_the_lines_that_hold_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key four levels above its value points at the run, not at itself."""
    wanted: list[dict[str, Any]] = []

    def read(
        ranges: list[dict[str, Any]], deadline: Deadline | None = None
    ) -> list[str]:
        wanted.extend(ranges)
        return ["      name: pool-beta.example.net"]

    monkeypatch.setattr(search, "read_ranges", read)
    row = {
        "project": "alpha",
        "file_path": "config/dns/zones.yaml",
        "start_line": 41,
        "end_line": 52,
        "matched": "value",
        "summary": "mapping of 1 keys: alpha.example.com",
    }
    shown = search.with_snippets([row])[0]
    assert wanted[0]["start"] == 41 and wanted[0]["end"] == 52
    assert shown["snippet"] == "      name: pool-beta.example.net"


def test_a_docstring_counts_only_beside_a_summary_a_model_or_a_person_wrote() -> None:
    """In the chunk lists it would outrank the files whose source holds it."""
    flat = " ".join(search.HYBRID.split())
    assert flat.count("kind <> 'docstring'") == 3
    assert flat.count("kind = 'docstring'") == 2
    assert (
        flat.count(
            "'docstring' AND n.metadata ->> 'summary_source' IN ('llm', 'manual')"
        )
        == 1
    )

"""The order of `search_code`: the reranked rows, and the graph where asked."""

from __future__ import annotations

import math
from typing import Any

from enggraph.core import db
from enggraph.mcp.context import (
    CALLER_WORDS,
    IMPORT_RELATIONS,
    QUERY_WORD,
    SYMBOL_TYPES,
    Key,
    asked_about,
    classify,
    fetch_neighbours,
    is_test_hit,
    lifts,
    seed_candidate,
    tie,
)
from enggraph.mcp.deadline import Deadline, DeadlineHit, Stopwatch, bounded_query
from enggraph.mcp.rerank import (
    TEST_PENALTY,
    TEST_WORDS,
    UNIT,
    graph_enabled,
    is_test,
    is_vendored,
    rerank,
)
from enggraph.mcp.search import with_snippets

Item = dict[str, Any]

# The rows that lift their neighbours, whatever the limit of the call.
HITS = 10
# Without one of these `asked_about` finds nothing, whatever the hits are.
ASKING_WORDS = TEST_WORDS | CALLER_WORDS
# A symbol is the subject of the tests found once this many of them call it.
SUBJECT_SEEDS = 2

TEST_CALLERS = """SELECT e.project, e.target_id AS node_id, n.file_path,
                         COALESCE((n.metadata ->> 'test') = 'true', false) AS test,
                         COUNT(DISTINCT e.source_id)::int AS callers
                    FROM UNNEST($1::text[], $2::text[]) AS s (project, id)
                    JOIN edges AS e
                      ON e.project = s.project AND e.target_id = s.id
                    JOIN nodes AS n
                      ON n.project = e.project AND n.id = e.source_id
                   WHERE e.relation_type <> 'contains'
                     AND e.relation_type <> ALL($3::text[])
                   GROUP BY e.project, e.target_id, n.file_path, 4"""


def key_of(row: db.Row) -> Key:
    """Return what tells a row from the rows of other projects."""
    return (row["project"], row["id"])


def neighbour_row(link: db.Row) -> db.Row:
    """Return a neighbour as a search row that no search ranked."""
    return {
        "project": link["project"],
        "project_type": link["project_type"],
        "id": link["node_id"],
        "name": link["name"],
        "type": link["type"],
        "file_path": link["file_path"],
        "start_line": link["start_line"],
        "end_line": link["end_line"],
        # Read as source, like the rows around it, and named after that.
        "matched": "source",
        "rrf": 0.0,
        "lexical_rank": None,
        "vector_rank": None,
        "summary": link["summary"],
        "summary_source": link["summary_source"],
        "snippet": None,
    }


def merged(
    items: list[Item], links: list[db.Row], gained: dict[Key, float]
) -> list[Item]:
    """Add the gains, and the neighbours that outrank one of the hits.

    Projects stay interleaved, as the reranker put them.
    """
    ranked = [
        {"row": one["row"], "score": one["score"] + gained.get(key_of(one["row"]), 0)}
        for one in items
    ]
    least: dict[str, float] = {}
    for one in ranked[:HITS]:
        project = one["row"]["project"]
        least[project] = min(one["score"], least.get(project, math.inf))
    known = {key_of(one["row"]) for one in ranked}
    for link in links:
        key = (link["project"], link["node_id"])
        gain = gained.get(key, 0)
        if key not in known and gain > least.get(link["project"], math.inf):
            known.add(key)
            ranked.append({"row": neighbour_row(link), "score": gain, "added": True})
    ranked.sort(key=lambda one: -one["score"])
    seen: dict[str, int] = {}
    placed = []
    for one in ranked:
        project = one["row"]["project"]
        seen[project] = seen.get(project, 0) + 1
        placed.append((seen[project], one))
    placed.sort(key=lambda pair: pair[0])
    return [one for _, one in placed]


def tests_calling(keys: list[Key], deadline: Deadline | None = None) -> dict[Key, int]:
    """Count, per symbol, the tests anywhere in its project that call it."""
    params = [
        [project for project, _ in keys],
        [node for _, node in keys],
        sorted(IMPORT_RELATIONS),
    ]
    found = (
        db.query(TEST_CALLERS, params)
        if deadline is None
        else bounded_query(TEST_CALLERS, params, deadline, "links")
    )
    counts: dict[Key, int] = {}
    for row in found:
        if is_test_hit(row):
            key = (row["project"], row["node_id"])
            counts[key] = counts.get(key, 0) + row["callers"]
    return counts


def evidence(one: Item) -> float:
    """Return a test seed's score without the penalty that ranks it below code.

    The penalty is for a test as an answer; as a witness to its subject it
    counts whole.
    """
    path = one["row"]["file_path"]
    penalised = (
        path is not None
        and not is_vendored(path)
        and (is_test(path) or bool(one["row"].get("test")))
    )
    return one["score"] - (TEST_PENALTY * UNIT if penalised else 0.0)


def subject_gains(
    seeds: list[Item], links: list[db.Row], deadline: Deadline | None
) -> dict[Key, float]:
    """Return what each symbol two or more of the test seeds call gains.

    A share of its tests the search found: two of three name the subject, two of
    a hundred share a fixture.
    """
    called: dict[Key, set[str]] = {}
    for link in links:
        tier = classify(
            link["relation_type"],
            link["direction"],
            link["file_path"],
            bool(link.get("test")),
        )
        if tier == "callee":
            called.setdefault((link["project"], link["node_id"]), set()).add(
                link["seed_id"]
            )
    shared = {key: by for key, by in called.items() if len(by) >= SUBJECT_SEEDS}
    if not shared:
        return {}
    ties: dict[Key, dict[Key, float]] = {}
    for key, by in shared.items():
        for seed in by:
            ties.setdefault((key[0], seed), {})[key] = 1.0
    gained = lifts(ties, {key_of(one["row"]): evidence(one) for one in seeds})
    tested = tests_calling(list(shared), deadline)
    return {
        key: gain
        * math.sqrt(len(shared[key]) / max(tested.get(key, 0), len(shared[key])))
        for key, gain in gained.items()
    }


def with_added(
    ranked: list[Item], deadline: Deadline | None, watch: Stopwatch | None
) -> list[Item]:
    """Read the text of the rows the graph added, and mark them."""
    added = [one for one in ranked if one.get("added")]
    if added:
        shown = with_snippets([one["row"] for one in added], deadline)
        for one, row in zip(added, shown, strict=True):
            one["row"] = {**row, "matched": "graph"}
        if watch is not None:
            watch.lap("added")
    return ranked


def lift_subject(
    items: list[Item],
    limit: int,
    deadline: Deadline | None,
    watch: Stopwatch | None,
) -> tuple[list[Item], str | None]:
    """Lift the symbol the tests among the hits call, for any other question.

    A test the vector half ranked high counts even when the reranker put it
    lower: its name says what the code does in the words a question uses.
    """
    seeds = [
        one
        for place, one in enumerate(items)
        if (place < HITS or (one["row"]["vector_rank"] or HITS + 1) <= HITS)
        and one["row"]["type"] in SYMBOL_TYPES
        and is_test_hit(one["row"])
    ]
    if len(seeds) < SUBJECT_SEEDS:
        return items[:limit], None
    try:
        links = fetch_neighbours(
            [
                {"project": one["row"]["project"], "id": one["row"]["id"]}
                for one in seeds
            ],
            deadline,
            "links",
        )
        gained = subject_gains(seeds, links, deadline)
    except DeadlineHit as hit:
        return items[:limit], hit.stage
    finally:
        if watch is not None:
            watch.lap("links")
    if not gained:
        return items[:limit], None
    return with_added(merged(items, links, gained)[:limit], deadline, watch), None


def arrange(
    rows: list[db.Row],
    query: str,
    limit: int,
    enabled: bool = True,
    related: bool = True,
    deadline: Deadline | None = None,
    watch: Stopwatch | None = None,
) -> tuple[list[Item], str | None]:
    """Order the rows of a search and cut them to `limit`.

    A question about tests, or about the callers of a symbol it names, lifts
    those neighbours of its hits and adds the ones no search found, as
    `get_context` does. Any other question lifts the symbol the tests among
    its hits call. Returns the stage the deadline cut too, if any: the
    reranked order stands then.
    """
    if not (enabled and related and graph_enabled()):
        return rerank(rows, query, limit, enabled), None
    items = rerank(rows, query, len(rows), True)
    if ASKING_WORDS.isdisjoint(QUERY_WORD.findall(query.lower())):
        return lift_subject(items, limit, deadline, watch)
    hits = [
        seed_candidate(one["row"], one["score"], place)
        for place, one in enumerate(items[:HITS])
    ]
    asked, sources = asked_about(query, hits)
    if asked is None or not sources:
        return lift_subject(items, limit, deadline, watch)
    try:
        links = fetch_neighbours(
            [
                {"project": hit["key"][0], "id": hit["key"][1]}
                for hit in hits
                if hit["key"] in sources
            ],
            deadline,
            "links",
        )
    except DeadlineHit as hit:
        return items[:limit], hit.stage
    finally:
        if watch is not None:
            watch.lap("links")
    ties: dict[Key, dict[Key, float]] = {}
    for link in links:
        tier = classify(
            link["relation_type"],
            link["direction"],
            link["file_path"],
            bool(link.get("test")),
        )
        if tier == asked:
            tie(ties, link, tier)
    gained = lifts(ties, {hit["key"]: hit["score"] for hit in hits})
    if not gained:
        return items[:limit], None
    return with_added(merged(items, links, gained)[:limit], deadline, watch), None

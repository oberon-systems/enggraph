"""The order of `search_code`: the reranked rows, and the graph where asked."""

from __future__ import annotations

import math
from typing import Any

from enggraph.core import db
from enggraph.mcp.context import (
    CALLER_WORDS,
    HITS,
    QUERY_WORD,
    SUBJECT_SEEDS,
    Key,
    asked_about,
    classify,
    fetch_neighbours,
    key_of,
    lifts,
    line_from_id,
    seed_candidate,
    subject_lift,
    subject_seeds,
    tie,
)
from enggraph.mcp.deadline import Deadline, DeadlineHit, Stopwatch
from enggraph.mcp.rerank import TEST_WORDS, graph_enabled, rerank
from enggraph.mcp.search import with_snippets

Item = dict[str, Any]

# Without one of these `asked_about` finds nothing, whatever the hits are.
ASKING_WORDS = TEST_WORDS | CALLER_WORDS


def neighbour_row(link: db.Row) -> db.Row:
    """Return a neighbour as a search row that no search ranked."""
    start, end = link["start_line"], link["end_line"]
    ranged = start is not None and end is not None
    if not ranged:
        start = end = line_from_id(link["node_id"])
    return {
        "project": link["project"],
        "project_type": link["project_type"],
        "id": link["node_id"],
        "name": link["name"],
        "type": link["type"],
        "file_path": link["file_path"],
        "start_line": start,
        "end_line": end,
        # A symbol has no chunk of its own: its summary is shown, as for a symbol hit.
        "matched": "source" if ranged else "summary",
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
    """Lift the symbol the tests among the hits call, for any other question."""
    seeds = subject_seeds(items)
    if len(seeds) < SUBJECT_SEEDS:
        return items[:limit], None
    try:
        links, gained = subject_lift(seeds, deadline)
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

"""Score retrieval over the eval corpus, and gate it against a baseline.

    run.py [--rerank=false] [--update-baseline] [--tolerance=0.02]
           [--repeat=3] [--time-tolerance=0.15] [--time-floor-ms=1] [--ab]
           [--rounds=300] [--rerank-limit-ms=0.021] [--suite=queries]
           [--related-rounds=60] [--related-limit-ms=2.2]

Reads EVAL_DATABASE_URL, asks every query of eval/<suite>.yaml, and writes
eval/results/<mode>.json; another suite than queries is named in the mode.
A quality metric below the baseline by more than the tolerance fails the run;
a search or packet time above it by more than the time tolerance and the floor
both is reported. Each query is asked once to warm up and then `repeat` times,
and its median time is kept.

`--ab` asks every query with MCP_GRAPH_RANK off and on, alternating which goes
first, and gates the "on" side against the "off" side, quality and time both.
There the quality tolerance is zero by default. The overview queries, the ones
the directory credit reorders, are then timed in `rounds` rounds of off, on and
a second off as the control, and any significant slowdown fails the run; only
the rerank time may grow, by `rerank-limit-ms`. The queries whose search runs
an extra statement for their tests or callers are timed in `related-rounds`
rounds, all of them in each. The run fails when their search p50 or p95 is
proven to grow by more than `related-limit-ms`. The search time of the others
is gated without them.
"""

from __future__ import annotations

import itertools
import json
import math
import os
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from enggraph.core import db, jsjson
from enggraph.mcp.context import DEFAULT_EXPAND, DEFAULT_TOKEN_BUDGET, build_context
from enggraph.mcp.deadline import Deadline, Stopwatch
from enggraph.mcp.related import arrange
from enggraph.mcp.rerank import GRAPH_SWITCH
from enggraph.mcp.search import hybrid_search
from enggraph.mcp.symbols import find_symbol, impact_analysis

ROOT = Path(__file__).resolve().parents[3]
EVAL_DIR = ROOT / "eval"
SEARCH_LIMIT = 10
QUALITY = [
    "recall_at_5",
    "recall_at_10",
    "mrr",
    "search_rank",
    "context_recall",
    "context_precision",
    "context_rank",
    "tight_recall",
]
# Scored only over the queries that name the nodes a good answer reaches.
NODE_QUALITY = ["node_recall_at_10", "context_node_recall"]
# Small enough that the order of a packet decides what is left out of it.
TIGHT_BUDGET = 900
SEARCH_TIMINGS = ["search_ms_p50", "search_ms_p95"]
CONTEXT_TIMINGS = ["context_ms_p50", "context_ms_p95"]
TIMINGS = [*SEARCH_TIMINGS, *CONTEXT_TIMINGS]
PAIRED = ["rerank_ms", "search_ms", "context_ms"]
SIDES = ("off", "on", "control")
ALPHA = 0.05
# The cost of the directory credit that was accepted, the largest median seen.
RERANK_LIMIT_MS = 0.021
# That of the statement for tests or callers: the upper bound measured at p95.
RELATED_LIMIT_MS = 2.2
# As that bound was measured: one time is the median of this many calls.
RELATED_REPEAT = 5
# The kinds a symbol tool answers, scored through that tool as well as search.
KIND_TOOL = {"callers": "find_callers", "tests": "find_tests", "impact": "impact"}

Query = dict[str, Any]
Scored = dict[str, Any]


def options(argv: list[str]) -> dict[str, Any]:
    """Read the flags; anything else is ignored."""

    def flag(name: str) -> str | None:
        return next((arg for arg in argv if arg.startswith(f"--{name}")), None)

    def number(name: str, default: float) -> float:
        given = flag(name)
        return default if given is None else float(given.split("=", 1)[1])

    return {
        "rerank": flag("rerank") != "--rerank=false",
        "update_baseline": flag("update-baseline") is not None,
        "tolerance": number("tolerance", 0.02 if flag("ab") is None else 0),
        "repeat": max(int(number("repeat", 3)), 1),
        "time_tolerance": number("time-tolerance", 0.15),
        "time_floor_ms": number("time-floor-ms", 1),
        "ab": flag("ab") is not None,
        "suite": (flag("suite") or "--suite=queries").split("=", 1)[1],
        "rounds": max(int(number("rounds", 300)), 1),
        "rerank_limit_ms": number("rerank-limit-ms", RERANK_LIMIT_MS),
        "related_rounds": max(int(number("related-rounds", 60)), 1),
        "related_limit_ms": number("related-limit-ms", RELATED_LIMIT_MS),
    }


def percentile(values: list[float], p: int) -> float:
    """Return the value a share of the others stay under."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.floor(p / 100 * len(ordered)))]


def mean(values: list[float]) -> float:
    """Return the mean, or zero of nothing."""
    return sum(values) / len(values) if values else 0


def rounded(value: float) -> float:
    """Keep four places."""
    return jsjson.fixed(value, 4)


def recall(expect: list[str], found: list[str]) -> float:
    """Return the share of the expected files that were found."""
    return len([path for path in expect if path in found]) / len(expect)


def owned(node: dict[str, Any], project: str, key: str) -> str:
    """Name the project of a key when it is not the one the query asks."""
    owner = node.get("project") or project
    return key if owner == project else f"{owner}:{key}"


def place(node: dict[str, Any], project: str) -> str | None:
    """Return what a hit is scored by: a directory has no file path, only an id."""
    if node["file_path"] is not None:
        return owned(node, project, str(node["file_path"]))
    if node["type"] == "directory":
        return owned(node, project, str(node["id"]))
    return None


def node_key(node: dict[str, Any], project: str) -> str:
    """Return the id a node is expected by, the line its symbol starts on dropped."""
    return owned(node, project, re.sub(r"@L\d+$", "", str(node["id"])))


def first_of(files: list[str], expect: list[str]) -> float:
    """Return the reciprocal rank of the first expected file."""
    for index, path in enumerate(files):
        if path in expect:
            return 1 / (index + 1)
    return 0


def file_rank(files: list[str], expect: list[str]) -> float:
    """Return the mean reciprocal place of every expected file, zero when missing."""
    places = {path: at for at, path in enumerate(dict.fromkeys(files), start=1)}
    return mean([1 / places[path] if path in places else 0 for path in expect])


def noise_by(
    entries: list[dict[str, Any]], expect: list[str], project: str
) -> dict[str, int]:
    """Count the entries outside the expected files by the tier that brought them.

    The relation and direction the `why` of an entry opens with ("calls into",
    "imports_from from", "defined in") name that tier.
    """
    counts: dict[str, int] = {}
    for entry in entries:
        path = place(entry, project)
        if path is not None and path in expect:
            continue
        if entry["origin"] == "search":
            label = "search"
        else:
            words = re.sub(r"^indirect ", "", entry["why"]).split(" ")
            label = " ".join(words[:2])
        counts[label] = counts.get(label, 0) + 1
    return counts


def packet_for(
    project: str,
    q: Query,
    opts: dict[str, Any],
    budget: int,
    watch: Stopwatch | None = None,
) -> dict[str, Any]:
    """Ask one query of the packet within a budget."""
    return build_context(
        q["query"],
        project,
        None,
        8,
        budget,
        DEFAULT_EXPAND,
        True,
        opts["rerank"],
        # The code kinds keep the packet the baselines were recorded against.
        "summary" if q["kind"] == "overview" else "source",
        watch=watch,
    )


def asked(project: str, q: Query, opts: dict[str, Any]) -> dict[str, Any]:
    """Ask one query once of search and of the packet, timing both."""
    arranging = Stopwatch()
    started = time.perf_counter()
    found = hybrid_search(
        project, None, q["query"], SEARCH_LIMIT, q["kind"] == "overview"
    )
    reranking = time.perf_counter()
    ranked, _ = arrange(
        found["rows"],
        q["query"],
        SEARCH_LIMIT,
        opts["rerank"],
        deadline=Deadline(),
        watch=arranging,
    )
    ended = time.perf_counter()
    search_ms = (ended - started) * 1000

    watch = Stopwatch()
    started = time.perf_counter()
    packet = packet_for(project, q, opts, DEFAULT_TOKEN_BUDGET, watch)
    context_ms = (time.perf_counter() - started) * 1000
    return {
        "found": found,
        "ranked": ranked,
        # arrange laps this stage only when it runs its statement.
        "related": "links" in arranging.spent,
        "packet": packet,
        "rerank_ms": (ended - reranking) * 1000,
        "search_ms": search_ms,
        "context_ms": context_ms,
        "stages": dict(watch.spent),
    }


def score(project: str, q: Query, opts: dict[str, Any]) -> tuple[Scored, bool]:
    """Ask one query of search and of the packet, and score both.

    The first answer only warms the caches; the times kept are the medians of
    the `repeat` answers after it, and the scores are read from the last one.
    """
    expect = q["expect"]
    asked(project, q, opts)
    runs = [asked(project, q, opts) for _ in range(opts["repeat"])]
    last = runs[-1]
    found, ranked, packet = last["found"], last["ranked"], last["packet"]
    search_ms = statistics.median(run["search_ms"] for run in runs)
    context_ms = statistics.median(run["context_ms"] for run in runs)
    names = dict.fromkeys(stage for run in runs for stage in run["stages"])
    stages = {
        stage: statistics.median(run["stages"].get(stage, 0) for run in runs)
        for stage in names
    }
    places = [place(item["row"], project) for item in ranked]
    files = list(dict.fromkeys(path for path in places if path is not None))
    entries = packet["entries"]
    in_packet = [path for path in (place(entry, project) for entry in entries) if path]
    relevant = [entry for entry in entries if place(entry, project) in expect]
    tight = packet_for(project, q, opts, TIGHT_BUDGET)["entries"]
    in_tight = [path for path in (place(entry, project) for entry in tight) if path]
    nodes = q.get("nodes")
    # Search answers in one project: a node of another is scored in the packet alone.
    own = [one for one in nodes or [] if ":" not in one.split("::")[0]]
    searched = [node_key(item["row"], project) for item in ranked]
    packed = [node_key(entry, project) for entry in entries]

    semantic = found["vectorAvailable"] and any(
        row["vector_rank"] is not None for row in found["rows"]
    )
    return (
        {
            "id": q["id"],
            "kind": q["kind"],
            "related": last["related"],
            "recall_at_5": recall(expect, files[:5]),
            "recall_at_10": recall(expect, files[:10]),
            "mrr": first_of(files, expect),
            "search_rank": file_rank(files, expect),
            "context_recall": recall(expect, in_packet),
            "context_precision": len(relevant) / len(entries) if entries else 0,
            "context_rank": file_rank(in_packet, expect),
            "tight_recall": recall(expect, in_tight),
            "node_recall_at_10": recall(own, searched[:10]) if own else None,
            "context_node_recall": None if nodes is None else recall(nodes, packed),
            "tokens": packet["budget"]["used"],
            "search_ms": search_ms,
            "context_ms": context_ms,
            "stages": stages,
            "missed": [path for path in expect if path not in in_packet],
            "missed_nodes": [one for one in nodes or [] if one not in packed],
            "noise": noise_by(entries, expect, project),
        },
        bool(semantic),
    )


def score_tool(project: str, q: Query) -> Scored | None:
    """Ask the symbol tool a query's kind names, when it names one."""
    tool = KIND_TOOL.get(q["kind"])
    if tool is None or q.get("symbol") is None:
        return None
    if tool == "impact":
        answer = impact_analysis([project], q["symbol"], None, 3)
        found = [node["file_path"] for node in answer["resolved"]]
        found += answer["impact"]["files"]
    else:
        answer = find_symbol([project], tool, q["symbol"], None, 1)
        found = [node["file_path"] for node in answer["resolved"]]
        found += [hit["file_path"] for hit in answer["results"]]
    files = list(dict.fromkeys(path for path in found if path is not None))
    expect = q["expect"]
    return {
        "id": q["id"],
        "tool": "impact_analysis" if tool == "impact" else tool,
        "recall_at_5": recall(expect, files[:5]),
        "recall": recall(expect, files),
        "mrr": first_of(files, expect),
        "missed": [path for path in expect if path not in files],
    }


def summarize_tools(rows: list[Scored]) -> dict[str, dict[str, Any]]:
    """Return the means of each tool's queries."""
    out = {}
    for tool in sorted({row["tool"] for row in rows}):
        mine = [row for row in rows if row["tool"] == tool]
        out[tool] = {
            "queries": len(mine),
            "recall_at_5": rounded(mean([row["recall_at_5"] for row in mine])),
            "recall": rounded(mean([row["recall"] for row in mine])),
            "mrr": rounded(mean([row["mrr"] for row in mine])),
        }
    return out


def summarize(rows: list[Scored]) -> dict[str, Any]:
    """Return the means and the timings of a set of queries."""
    out: dict[str, Any] = {"queries": len(rows)}
    for metric in QUALITY:
        out[metric] = rounded(mean([row[metric] for row in rows]))
    for metric in NODE_QUALITY:
        named = [row[metric] for row in rows if row[metric] is not None]
        if named:
            out[metric] = rounded(mean(named))
            out["node_queries"] = len(named)
    out["tokens_mean"] = math.floor(mean([row["tokens"] for row in rows]) + 0.5)
    for timing in ("search_ms", "context_ms"):
        for p in (50, 95):
            taken = percentile([row[timing] for row in rows], p)
            out[f"{timing}_p{p}"] = rounded(taken)
    return out


def summarize_stages(rows: list[Scored]) -> dict[str, dict[str, float]]:
    """Return p50 and p95 of every packet stage, in the order they ran."""
    names = dict.fromkeys(stage for row in rows for stage in row["stages"])
    return {
        stage: {
            f"p{p}": rounded(
                percentile([row["stages"].get(stage, 0) for row in rows], p)
            )
            for p in (50, 95)
        }
        for stage in names
    }


def slowdowns(
    current: dict[str, Any],
    reference: dict[str, Any],
    tolerance: float,
    floor_ms: float,
    timings: list[str] = TIMINGS,
) -> list[str]:
    """Name every timing above the reference by the tolerance and the floor."""
    return [
        f"{key}: {current[key]} ms > {reference[key]} ms "
        f"+ {tolerance:.0%} and + {floor_ms:g} ms"
        for key in timings
        if key in reference
        and current[key] > reference[key] * (1 + tolerance)
        and current[key] - reference[key] > floor_ms
    ]


def regressions(
    current: dict[str, Any], baseline: dict[str, Any], tolerance: float
) -> list[str]:
    """Name every quality metric that fell below the baseline."""
    return [
        f"{metric}: {current[metric]} < baseline {baseline[metric]} - {tolerance}"
        for metric in [*QUALITY, *NODE_QUALITY]
        if metric in baseline
        and metric in current
        and current[metric] < baseline[metric] - tolerance
    ]


def table(rows: dict[str, Any]) -> str:
    """Lay named rows out as columns: a row is a mapping, or one number."""
    shaped = {
        name: row if isinstance(row, dict) else {"Values": row}
        for name, row in rows.items()
    }
    columns = list(dict.fromkeys(key for row in shaped.values() for key in row))
    lines = [["", *columns]]
    for name, row in shaped.items():
        lines.append([name, *[str(row.get(column, "")) for column in columns]])
    widths = [max(len(line[at]) for line in lines) for at in range(len(lines[0]))]
    return "\n".join(
        "  ".join(
            cell.ljust(width) for cell, width in zip(line, widths, strict=True)
        ).rstrip()
        for line in lines
    )


def written(value: Any) -> str:  # noqa: ANN401
    """Spell a result file as the previous runner did."""
    return jsjson.dumps(value, 2) + "\n"


def worsened(off: list[Scored], on: list[Scored]) -> list[str]:
    """Name every query a quality metric fell on, which a mean can hide."""
    return [
        f"{before['id']} {metric}: {rounded(before[metric])} -> "
        f"{rounded(after[metric])}"
        for before, after in zip(off, on, strict=True)
        for metric in [*QUALITY, *NODE_QUALITY]
        if after[metric] is not None and after[metric] < before[metric]
    ]


def median_interval(values: list[float], alpha: float) -> tuple[float, float]:
    """Return the order-statistic confidence interval of the median."""
    ordered = sorted(values)
    count = len(ordered)
    spread = statistics.NormalDist().inv_cdf(1 - alpha / 2) * math.sqrt(count) / 2
    low = max(math.floor(count / 2 - spread) - 1, 0)
    high = min(math.ceil(count / 2 + spread), count - 1)
    return ordered[low], ordered[high]


def timed_rounds(
    project: str, queries: list[Query], opts: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """Time every query off, on and off again, in each order equally often."""
    orders = list(itertools.permutations(SIDES))
    rounds = math.ceil(opts["rounds"] / len(orders)) * len(orders)
    taken: dict[str, list[dict[str, Any]]] = {}
    for q in queries:
        for at in range(-len(orders), rounds):
            spent = {}
            for side in orders[at % len(orders)]:
                os.environ[GRAPH_SWITCH] = "1" if side == "on" else "0"
                answer = asked(project, q, opts)
                spent[side] = {metric: answer[metric] for metric in PAIRED}
            if at >= 0:
                taken.setdefault(q["id"], []).append(spent)
    return taken


def timed_together(
    project: str, queries: list[Query], opts: dict[str, Any]
) -> list[dict[str, dict[str, float]]]:
    """Return the search p50 and p95 over the queries, per round and side.

    Every round asks all of them, so each percentile is of one moment. A time
    is the median of `RELATED_REPEAT` calls after one that warms the caches.
    """
    if not queries:
        return []
    orders = list(itertools.permutations(SIDES))
    rounds = math.ceil(opts["related_rounds"] / len(orders)) * len(orders)
    taken = []
    for at in range(rounds):
        spent: dict[str, list[float]] = {side: [] for side in SIDES}
        for q in queries:
            for side in orders[at % len(orders)]:
                os.environ[GRAPH_SWITCH] = "1" if side == "on" else "0"
                asked(project, q, opts)
                times = [
                    asked(project, q, opts)["search_ms"] for _ in range(RELATED_REPEAT)
                ]
                spent[side].append(statistics.median(times))
        taken.append(
            {
                side: {f"search_ms_p{p}": percentile(times, p) for p in (50, 95)}
                for side, times in spent.items()
            }
        )
    return taken


def compared(
    rounds: list[dict[str, Any]], metric: str, side: str, alpha: float
) -> dict[str, float]:
    """Compare one side with off, round by round."""
    off = [taken["off"][metric] for taken in rounds]
    other = [taken[side][metric] for taken in rounds]
    changes = [after - before for before, after in zip(off, other, strict=True)]
    low, high = median_interval(changes, alpha)
    return {
        "off_p50": rounded(percentile(off, 50)),
        "p50": rounded(percentile(other, 50)),
        "off_p95": rounded(percentile(off, 95)),
        "p95": rounded(percentile(other, 95)),
        "change": rounded(statistics.median(changes)),
        "low": rounded(low),
        "high": rounded(high),
    }


def paired_gate(
    taken: dict[str, list[dict[str, Any]]], rerank_limit_ms: float
) -> tuple[dict[str, dict[str, float]], list[str]]:
    """Compare on and the control with off, and name what on slowed down.

    The queries share `ALPHA` between them, so more of them raise no more
    false alarms; all of them together are held to it whole.
    """
    groups = {
        "overview": ([one for rounds in taken.values() for one in rounds], ALPHA),
        **{name: (rounds, ALPHA / len(taken)) for name, rounds in taken.items()},
    }
    rows = {
        f"{name} {metric} {side}": compared(rounds, metric, side, alpha)
        for name, (rounds, alpha) in groups.items()
        for metric in PAIRED
        for side in SIDES[1:]
    }
    slower = [
        f"{name}: {row['change']:+} ms, at least {row['low']:+} ms"
        for name, row in rows.items()
        if name.endswith(" on")
        and row["low"] > (rerank_limit_ms if " rerank_ms " in name else 0)
    ]
    return rows, slower


def related_gate(
    taken: list[dict[str, dict[str, float]]], limit_ms: float
) -> tuple[dict[str, dict[str, float]], list[str]]:
    """Compare on and the control with off, and name what on slowed past the limit."""
    if not taken:
        return {}, []
    rows = {
        f"related {metric} {side}": compared(taken, metric, side, ALPHA)
        for metric in SEARCH_TIMINGS
        for side in SIDES[1:]
    }
    slower = [
        f"{name}: {row['change']:+} ms, at least {row['low']:+} ms, "
        f"limit {limit_ms:+g} ms"
        for name, row in rows.items()
        if name.endswith(" on") and row["low"] > limit_ms
    ]
    return rows, slower


def run_ab(project: str, suite: dict[str, Any], opts: dict[str, Any]) -> int:
    """Ask every query with the graph switch off and on, and gate on against off."""
    sides: dict[str, list[Scored]] = {"off": [], "on": []}
    semantic = False
    saved = os.environ.get(GRAPH_SWITCH)
    try:
        for at, q in enumerate(suite["queries"]):
            # Alternating which side goes first keeps a warm cache from
            # favouring one of them.
            for side in ("off", "on") if at % 2 == 0 else ("on", "off"):
                os.environ[GRAPH_SWITCH] = "1" if side == "on" else "0"
                scored, vectors = score(project, q, opts)
                semantic = semantic or vectors
                sides[side].append(scored)
        overview = [q for q in suite["queries"] if q["kind"] == "overview"]
        taken = timed_rounds(project, overview, opts)
        related = {row["id"] for row in sides["on"] if row["related"]}
        together = timed_together(
            project, [q for q in suite["queries"] if q["id"] in related], opts
        )
    finally:
        if saved is None:
            os.environ.pop(GRAPH_SWITCH, None)
        else:
            os.environ[GRAPH_SWITCH] = saved
        db.close()

    mode = "hybrid" if semantic else "lexical"
    if not opts["rerank"]:
        mode += "-norerank"
    if opts["suite"] != "queries":
        mode += f"-{opts['suite']}"
    mode += "-ab"
    off = summarize(sides["off"])
    on = summarize(sides["on"])
    worse = worsened(sides["off"], sides["on"])
    delta = {key: rounded(on[key] - off[key]) for key in off if key != "queries"}
    stages = {side: summarize_stages(rows) for side, rows in sides.items()}
    paired, slower = paired_gate(taken, opts["rerank_limit_ms"])
    joined, slower_related = related_gate(together, opts["related_limit_ms"])
    other = {
        side: summarize([row for row in rows if row["id"] not in related])
        for side, rows in sides.items()
    }

    latest = EVAL_DIR / "results" / f"{mode}.json"
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text(
        written(
            {
                "mode": mode,
                "off": off,
                "on": on,
                "delta": delta,
                "worse": worse,
                "stages": stages,
                "other": other,
                "paired": paired,
                "related": joined,
                "queries": sides,
            }
        ),
        encoding="utf-8",
    )

    print(f"mode {mode}, {len(sides['on'])} queries, repeat {opts['repeat']}")
    print(table({"off": off, "on": on, "delta": delta}))
    print("packet stages, ms")
    names = dict.fromkeys([*stages["off"], *stages["on"]])
    print(
        table(
            {
                stage: {
                    f"{side}_{p}": stages[side].get(stage, {}).get(p, "")
                    for side in ("off", "on")
                    for p in ("p50", "p95")
                }
                for stage in names
            }
        )
    )
    print("search times of the queries that run no extra statement, ms")
    print(
        table(
            {
                side: {key: row[key] for key in ("queries", *SEARCH_TIMINGS)}
                for side, row in other.items()
            }
        )
    )
    count = len(next(iter(taken.values()), []))
    print(f"overview queries against off, {count} rounds each, ms")
    print(table(paired))
    print(
        f"{len(related)} queries that run the extra statement against off, "
        f"{len(together)} rounds, ms"
    )
    print(table(joined))
    for line in worse:
        print(f"  worse: {line}")
    failed = [
        *slower,
        *slower_related,
        *(
            f"other {line}"
            for line in slowdowns(
                other["on"],
                other["off"],
                opts["time_tolerance"],
                opts["time_floor_ms"],
                SEARCH_TIMINGS,
            )
        ),
        *regressions(on, off, opts["tolerance"]),
        *slowdowns(
            on,
            off,
            opts["time_tolerance"],
            opts["time_floor_ms"],
            CONTEXT_TIMINGS,
        ),
    ]
    for line in failed:
        print(f"REGRESSION {line}", file=sys.stderr)
    return 1 if failed else 0


def main() -> int:
    """Run the benchmark."""
    url = os.environ.get("EVAL_DATABASE_URL")
    if url is None:
        print(
            "EVAL_DATABASE_URL is not set; start the eval stack with `make eval-up`",
            file=sys.stderr,
        )
        return 2
    os.environ["DATABASE_URL"] = url
    opts = options(sys.argv[1:])
    source = EVAL_DIR / f"{opts['suite']}.yaml"
    suite = yaml.safe_load(source.read_text(encoding="utf-8"))
    project = suite["project"]
    if opts["ab"]:
        return run_ab(project, suite, opts)

    rows: list[Scored] = []
    tool_rows: list[Scored] = []
    semantic = False
    try:
        for q in suite["queries"]:
            scored, vectors = score(project, q, opts)
            semantic = semantic or vectors
            rows.append(scored)
            by_tool = score_tool(project, q)
            if by_tool is not None:
                tool_rows.append(by_tool)
    finally:
        db.close()

    mode = "hybrid" if semantic else "lexical"
    if not opts["rerank"]:
        mode += "-norerank"
    if opts["suite"] != "queries":
        mode += f"-{opts['suite']}"
    overall = summarize(rows)
    stages = summarize_stages(rows)
    by_kind = {
        kind: summarize([row for row in rows if row["kind"] == kind])
        for kind in sorted({row["kind"] for row in rows})
    }
    by_tool = summarize_tools(tool_rows)
    noise: dict[str, int] = {}
    for row in rows:
        for label, count in row["noise"].items():
            noise[label] = noise.get(label, 0) + count

    latest = EVAL_DIR / "results" / f"{mode}.json"
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text(
        written(
            {
                "mode": mode,
                "overall": overall,
                "by_kind": by_kind,
                "by_tool": by_tool,
                "noise": noise,
                "stages": stages,
                "queries": rows,
                "tool_queries": tool_rows,
            }
        ),
        encoding="utf-8",
    )

    print(f"mode {mode}, {len(rows)} queries, repeat {opts['repeat']}")
    print(table({"overall": overall, **by_kind}))
    print("packet stages, ms")
    print(table(stages))
    for row in rows:
        if row["missed"]:
            print(f"  {row['id']}: packet missed {', '.join(row['missed'])}")
        if row["missed_nodes"]:
            print(f"  {row['id']}: packet missed {', '.join(row['missed_nodes'])}")
    print(table(by_tool))
    print("entries outside the expected files, by what brought them in")
    print(table(noise))
    for row in tool_rows:
        if row["missed"]:
            print(f"  {row['id']}: {row['tool']} missed {', '.join(row['missed'])}")

    baseline_path = EVAL_DIR / f"baseline.{mode}.json"
    if opts["update_baseline"]:
        baseline_path.write_text(written(overall), encoding="utf-8")
        print(f"baseline written: {baseline_path}")
        return 0
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"no baseline for {mode}; run with --update-baseline to record one")
        return 0
    # Times recorded on another machine are no gate; `--ab` is the one that is.
    for line in slowdowns(
        overall, baseline, opts["time_tolerance"], opts["time_floor_ms"]
    ):
        print(f"SLOWER {line}", file=sys.stderr)
    failed = regressions(overall, baseline, opts["tolerance"])
    for line in failed:
        print(f"REGRESSION {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - any failure is exit code 2
        print(error, file=sys.stderr)
        sys.exit(2)

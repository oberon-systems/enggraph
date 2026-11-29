"""Read the timing lines of the MCP server, and say where its calls spend time.

    docker compose logs mcp-server | stages.py [--tool=get_context] [--scope=alpha]

Every get_context and search_code call logs one line of `stage=<n>ms` pairs.
The p50, p95 and maximum of each stage and of the total are printed per tool,
so a run with MCP_GRAPH_RANK off can be laid beside a run with it on.
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Iterable

TOOLS = ("get_context", "search_code")
LINE = re.compile(r"\b(get_context|search_code)\b(.*)")
TIMED = re.compile(r"\b([a-z]+[0-9]*)=([0-9]+)ms\b")
SCOPE = re.compile(r"\bscope=(\S+)")


def percentile(values: list[int], p: int) -> int:
    """Return the value a share of the others stay under."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.floor(p / 100 * len(ordered)))]


def flag(argv: list[str], name: str) -> str | None:
    """Return the value of `--name=value`, if it was given."""
    prefix = f"--{name}="
    return next((arg[len(prefix) :] for arg in argv if arg.startswith(prefix)), None)


def collect(
    lines: Iterable[str], tool: str | None, scope: str | None
) -> dict[str, dict[str, list[int]]]:
    """Gather the milliseconds of every stage, per tool."""
    spent: dict[str, dict[str, list[int]]] = {}
    for line in lines:
        found = LINE.search(line)
        if found is None or (tool is not None and found.group(1) != tool):
            continue
        rest = found.group(2)
        named = SCOPE.search(rest)
        if scope is not None and (named is None or named.group(1) != scope):
            continue
        stages = spent.setdefault(found.group(1), {})
        for stage, millis in TIMED.findall(rest):
            stages.setdefault(stage, []).append(int(millis))
    return spent


def report(spent: dict[str, dict[str, list[int]]]) -> str:
    """Lay the stages out as one table per tool."""
    blocks = []
    for tool in TOOLS:
        stages = spent.get(tool)
        if not stages:
            continue
        lines = [["stage", "calls", "p50", "p95", "max"]]
        for stage, values in stages.items():
            lines.append(
                [
                    stage,
                    str(len(values)),
                    str(percentile(values, 50)),
                    str(percentile(values, 95)),
                    str(max(values)),
                ]
            )
        widths = [max(len(line[at]) for line in lines) for at in range(5)]
        rows = [
            "  ".join(
                cell.ljust(width) for cell, width in zip(line, widths, strict=True)
            ).rstrip()
            for line in lines
        ]
        blocks.append("\n".join([f"{tool}, ms", *rows]))
    return "\n\n".join(blocks) if blocks else "no timing lines read"


def main() -> int:
    """Read stdin and print the tables."""
    argv = sys.argv[1:]
    spent = collect(sys.stdin, flag(argv, "tool"), flag(argv, "scope"))
    print(report(spent))
    return 0 if spent else 1


if __name__ == "__main__":
    sys.exit(main())

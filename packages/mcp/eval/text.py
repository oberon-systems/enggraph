"""Score the paths search_text answers over the eval corpus, through the server.

    text.py [--suite=text] [--url=http://127.0.0.1:53000]

Asks every query of eval/<suite>.yaml and fails when an answer holds another
path than expected, misses one, or says nothing when there are too many.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import anyio
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"
URL = "http://127.0.0.1:53000"


def judge(query: dict[str, Any], body: dict[str, Any]) -> list[str]:
    """Say what is wrong with one answer."""
    found = {f"{row['project']}:{row['path']}" for row in body.get("paths", [])}
    expected = set(query["expect"])
    wrong = [f"missing {one}" for one in sorted(expected - found)]
    wrong += [f"unexpected {one}" for one in sorted(found - expected)]
    if ("paths_note" in body) != query.get("note", False):
        wrong.append(f"note: {body.get('paths_note')}")
    return wrong


async def ask(url: str, queries: list[dict[str, Any]]) -> list[list[str]]:
    """Ask every query in one session."""
    async with (
        streamablehttp_client(f"{url}/mcp") as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        wrong = []
        for query in queries:
            answer = await session.call_tool("search_text", query["args"])
            text = getattr(answer.content[0], "text", "")
            wrong.append([text] if answer.isError else judge(query, json.loads(text)))
        return wrong


def main() -> int:
    """Run the queries of one suite."""
    flags = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    suite = EVAL_DIR / f"{flags.get('--suite', 'text')}.yaml"
    queries = yaml.safe_load(suite.read_text(encoding="utf-8"))["queries"]
    results = anyio.run(ask, flags.get("--url", URL), queries)
    for query, wrong in zip(queries, results, strict=True):
        print(f"{query['id']:28} {query['kind']:10} {'; '.join(wrong) or 'ok'}")
    failed = sum(1 for wrong in results if wrong)
    print(f"{len(queries)} queries, {failed} wrong")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

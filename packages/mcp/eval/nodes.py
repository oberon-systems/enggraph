"""Score search_code_nodes over the eval corpus, through the tool itself.

    nodes.py [--suite=nodes]

Reads EVAL_DATABASE_URL, asks every query of eval/<suite>.yaml, and writes
eval/results/<suite>.json. It gates nothing: compare the files of two versions.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml

from enggraph.core import db, jsjson
from enggraph.mcp.handlers import search_code_nodes

EVAL_DIR = Path(__file__).resolve().parents[3] / "eval"

Query = dict[str, Any]


def answered(project: str, q: Query) -> list[str]:
    """Return the ids the tool answers with, without the line of a symbol."""
    args = {"query": q["query"], "project": project}
    if "limit" in q:
        args["limit"] = q["limit"]
    text = search_code_nodes(args, None)["content"][0]["text"]
    return [row["id"].split("@L", 1)[0] for row in json.loads(text)]


def score(project: str, q: Query) -> dict[str, Any]:
    """Return where the expected nodes are, 0 for one that is missing."""
    ids = answered(project, q)
    places = {one: ids.index(one) + 1 if one in ids else 0 for one in q["expect"]}
    rank = sum(1 / place for place in places.values() if place)
    return {
        "id": q["id"],
        "kind": q["kind"],
        "places": places,
        "rank": rank / len(places) if places else float(not ids),
        "rows": len(ids),
    }


def main() -> int:
    """Run the queries of one suite."""
    url = os.environ.get("EVAL_DATABASE_URL")
    if url is None:
        print(
            "EVAL_DATABASE_URL is not set; start the eval stack with `make eval-up`",
            file=sys.stderr,
        )
        return 2
    os.environ["DATABASE_URL"] = url
    flag = next((arg for arg in sys.argv[1:] if arg.startswith("--suite=")), None)
    name = "nodes" if flag is None else flag.split("=", 1)[1]
    suite = yaml.safe_load((EVAL_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
    try:
        rows = [score(suite["project"], q) for q in suite["queries"]]
    finally:
        db.close()

    latest = EVAL_DIR / "results" / f"{name}.json"
    latest.parent.mkdir(parents=True, exist_ok=True)
    rank = jsjson.fixed(sum(row["rank"] for row in rows) / len(rows), 4)
    latest.write_text(
        jsjson.dumps({"rank": rank, "queries": rows}, 2) + "\n", encoding="utf-8"
    )
    for row in rows:
        print(f"{row['id']:28} {row['kind']:10} {row['rank']:.3f} {row['places']}")
    print(f"{len(rows)} queries, mean rank {rank}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

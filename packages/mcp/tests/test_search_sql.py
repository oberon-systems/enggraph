"""The search statement against the docstring a model summary replaced.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.core.storage import save_entity_docs
from enggraph.mcp import search

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

PROJECT = "docstring-alpha"
SUMMARIZED = "src/store.py::compute_hash@L3"
DOCUMENTED = "src/store.py::older_hash@L9"
DOCSTRING = '    """Unchanged content skips parsing entirely."""'
NODES = [
    ("src/store.py", "store.py", "file", "Keeps rows.", "auto"),
    (SUMMARIZED, "compute_hash", "function", "Hashes content.", "llm"),
    (DOCUMENTED, "older_hash", "function", "Unchanged content skips.", "auto"),
]


@pytest.fixture(params=[False, True], ids=["parsed", "stored"])
def project(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Lend one project whose summary words are parsed, or stored."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path, type) VALUES (%s, %s, %s)",
                (PROJECT, f"/srv/{PROJECT}", "codebase"),
            )
            execute_values(
                cursor,
                "INSERT INTO nodes"
                " (project, id, name, type, file_path, summary, metadata) VALUES %s",
                [
                    (
                        PROJECT,
                        node_id,
                        name,
                        kind,
                        "src/store.py",
                        summary,
                        json.dumps({"summary_source": source}),
                    )
                    for node_id, name, kind, summary, source in NODES
                ],
            )
            save_entity_docs(
                cursor,
                PROJECT,
                [(SUMMARIZED, (4, 4, DOCSTRING)), (DOCUMENTED, (10, 10, DOCSTRING))],
            )
            if request.param:
                cursor.execute(
                    "INSERT INTO summary_words (project, node_id, words, summary_hash)"
                    " SELECT project, id, lexical_words(summary), MD5(summary)"
                    " FROM nodes WHERE project = %s AND id IN (%s, %s);",
                    (PROJECT, "src/store.py", SUMMARIZED),
                )
                cursor.execute(
                    "INSERT INTO summary_words_filled (project) VALUES (%s);",
                    (PROJECT,),
                )

        @contextmanager
        def transaction() -> Iterator[db.Session]:
            yield db.Session(conn)

        monkeypatch.setattr(search.db, "transaction", transaction)
        yield
    finally:
        conn.rollback()
        conn.close()


def found(query: str) -> dict[str, dict]:
    """Search the project by words alone, by id."""
    result = search.hybrid_search(
        PROJECT, None, query, 10, mode="lexical", snippets=False
    )
    return {row["id"]: row for row in result["rows"]}


@pytest.mark.usefixtures("project")
def test_a_model_summary_keeps_the_symbol_found_by_its_docstring() -> None:
    """Its row points at the docstring, to be shown beside the summary."""
    row = found("parsing entirely")[SUMMARIZED]
    assert (row["matched"], row["start_line"], row["end_line"]) == ("docstring", 4, 4)


@pytest.mark.usefixtures("project")
def test_a_docstring_its_own_summary_already_quotes_is_not_matched_again() -> None:
    """The auto summary is the docstring: no second list ranks it."""
    assert DOCUMENTED not in found("parsing entirely")

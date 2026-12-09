"""The search statement against the words of what a YAML key holds.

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
from enggraph.core.storage import save_value_chunks
from enggraph.mcp import search

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

PROJECT = "value-alpha"
FILE = "zones/alpha.yaml"
ZONES = f"{FILE}::zones"
NODES = [
    (FILE, "alpha.yaml", "file", "Zones of alpha."),
    (ZONES, "zones", "key", "mapping of 1 keys: alpha.example.com"),
]
PIECES = (
    (3, 40, "zones alpha.example.com records name www alias name pool-a"),
    (41, 52, "zones records name api alias name pool-beta.example.net"),
)


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Lend one project whose key holds two runs of words."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path, type) VALUES (%s, %s, %s)",
                (PROJECT, f"/srv/{PROJECT}", "config"),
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
                        FILE,
                        summary,
                        json.dumps({"summary_source": "auto"}),
                    )
                    for node_id, name, kind, summary in NODES
                ],
            )
            save_value_chunks(cursor, PROJECT, [(ZONES, PIECES)])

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
def test_a_key_is_found_by_a_value_deep_in_it() -> None:
    """The row names the key and the lines of the run that holds the value."""
    row = found("pool-beta.example.net")[ZONES]
    assert (row["matched"], row["start_line"], row["end_line"]) == ("value", 41, 52)

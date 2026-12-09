"""The search statement against the words of what a key or a heading holds.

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
DOC = "docs/alpha.md"
ROLLBACK = f"{DOC}::Rollback"
NODES = [
    (FILE, "alpha.yaml", "file", FILE, "Zones of alpha."),
    (ZONES, "zones", "key", FILE, "mapping of 1 keys: alpha.example.com"),
    (DOC, "alpha.md", "file", DOC, "Runbook of alpha."),
    (ROLLBACK, "Rollback", "heading", DOC, "Stop the workers first."),
]
SECTION = (
    (30, 44, "Rollback Stop the workers first. Restore the snapshot from vault-b"),
)
PIECES = (
    (3, 40, "zones alpha.example.com records name www alias name pool-a"),
    (41, 52, "zones records name api alias name pool-beta.example.net"),
)
VECTOR = [1.0] + [0.0] * 767


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Lend one project whose key holds two runs of words, and a heading one."""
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
                        path,
                        summary,
                        json.dumps({"summary_source": "auto"}),
                    )
                    for node_id, name, kind, path, summary in NODES
                ],
            )
            save_value_chunks(cursor, PROJECT, [(ZONES, PIECES)])
            save_value_chunks(cursor, PROJECT, [(ROLLBACK, SECTION)], "section")
            for node_id, summary in ((ZONES, NODES[1][4]), (ROLLBACK, NODES[3][4])):
                cursor.execute(
                    "INSERT INTO chunks (project, node_id, kind, chunk_index,"
                    " start_line, end_line, words, content_hash, model, chunk_chars,"
                    " chunker, embedding) VALUES (%s, %s, 'summary', 0, 0, 0,"
                    " lexical_words(%s), MD5(%s), 'test', 0, 0, %s::vector);",
                    (PROJECT, node_id, summary, summary, str(VECTOR)),
                )

        @contextmanager
        def transaction() -> Iterator[db.Session]:
            yield db.Session(conn)

        monkeypatch.setattr(search.db, "transaction", transaction)
        yield
    finally:
        conn.rollback()
        conn.close()


def found(query: str, mode: str = "lexical") -> dict[str, dict]:
    """Search the project, by id."""
    result = search.hybrid_search(PROJECT, None, query, 10, mode=mode, snippets=False)
    return {row["id"]: row for row in result["rows"]}


@pytest.mark.usefixtures("project")
def test_a_key_is_found_by_a_value_deep_in_it() -> None:
    """The row names the key and the lines of the run that holds the value."""
    row = found("pool-beta.example.net")[ZONES]
    assert (row["matched"], row["start_line"], row["end_line"]) == ("value", 41, 52)


@pytest.mark.usefixtures("project")
def test_the_vector_of_its_summary_does_not_take_the_lines_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both halves find the key; the row keeps the run its value is in."""
    monkeypatch.setattr(search, "embed_query", lambda *_args, **_kwargs: VECTOR)
    row = found("pool-beta.example.net", mode="hybrid")[ZONES]
    assert row["vector_rank"] is not None and row["lexical_rank"] is not None
    assert (row["matched"], row["start_line"], row["end_line"]) == ("value", 41, 52)


@pytest.mark.usefixtures("project")
def test_a_heading_is_found_by_the_words_of_its_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Words only the body holds find the heading, with the lines of the run."""
    monkeypatch.setattr(search, "embed_query", lambda *_args, **_kwargs: VECTOR)
    for mode in ("lexical", "hybrid"):
        row = found("snapshot vault-b", mode=mode)[ROLLBACK]
        assert (row["matched"], row["start_line"], row["end_line"]) == (
            "section",
            30,
            44,
        )

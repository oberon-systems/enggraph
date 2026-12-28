"""How a symbol is resolved to nodes, against a real database.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.mcp.symbols import parse_symbol, resolve_symbol

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

PROJECT = "symbols-sql"
NODES = [
    ("base.py::Root@L1", "Root", "class"),
    ("base.py::.parse()@L2", ".parse()", "method"),
    ("base.py::.close()@L4", ".close()", "method"),
    ("mid.py::Middle@L1", "Middle", "class"),
    ("mid.py::.close()@L2", ".close()", "method"),
    ("leaf.py::Leaf@L1", "Leaf", "class"),
    ("other.py::Other@L1", "Other", "class"),
    ("other.py::.parse()@L2", ".parse()", "method"),
]
EDGES = [
    ("base.py::Root@L1", "base.py::.parse()@L2", "method"),
    ("base.py::Root@L1", "base.py::.close()@L4", "method"),
    ("mid.py::Middle@L1", "mid.py::.close()@L2", "method"),
    ("other.py::Other@L1", "other.py::.parse()@L2", "method"),
    ("mid.py::Middle@L1", "base.py::Root@L1", "inherits"),
    ("leaf.py::Leaf@L1", "mid.py::Middle@L1", "inherits"),
    # A cycle no language allows, which a broken tree may still hold.
    ("base.py::Root@L1", "leaf.py::Leaf@L1", "inherits"),
]


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Answer from a project of three classes in a line and one beside them."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path) VALUES (%s, %s)",
                (PROJECT, f"/srv/{PROJECT}"),
            )
            execute_values(
                cursor,
                "INSERT INTO nodes (project, id, name, type, file_path) VALUES %s",
                [(PROJECT, *node, node[0].partition("::")[0]) for node in NODES],
            )
            execute_values(
                cursor,
                "INSERT INTO edges (project, source_id, target_id, relation_type)"
                " VALUES %s",
                [(PROJECT, *edge) for edge in EDGES],
            )
        monkeypatch.setattr(db, "query", db.Session(conn).query)
        yield
    finally:
        conn.rollback()
        conn.close()


def resolved(symbol: str) -> tuple[list[str], list[str]]:
    """Return the ids a symbol resolves to, and the notes."""
    nodes, notes = resolve_symbol([PROJECT], parse_symbol(symbol), None)
    return [node["id"] for node in nodes], notes


@pytest.mark.usefixtures("held")
def test_an_inherited_method_is_the_one_of_the_nearest_base() -> None:
    """Not every method of that name, and no base further than the nearest."""
    assert resolved("Leaf.parse") == (
        ["base.py::.parse()@L2"],
        ['"Leaf" inherits "parse"; answering for the one of "Root".'],
    )
    assert resolved("Leaf.close")[0] == ["mid.py::.close()@L2"]
    assert resolved("Middle.close") == (["mid.py::.close()@L2"], [])


@pytest.mark.usefixtures("held")
def test_a_method_no_base_has_is_said_to_be_missing() -> None:
    """Another class's method of that name is no answer about this one."""
    ids, notes = resolved("Other.close")
    assert ids == []
    assert notes == ['Neither "Other" nor a base of it in the graph has a "close".']


@pytest.mark.usefixtures("held")
def test_an_unknown_class_still_answers_for_the_bare_name() -> None:
    """The graph may hold the method and not what declares it."""
    ids, notes = resolved("Nowhere.close")
    assert ids == ["base.py::.close()@L4", "mid.py::.close()@L2"]
    assert notes[0].startswith('No "close" is linked to "Nowhere"')

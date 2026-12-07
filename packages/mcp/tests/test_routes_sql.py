"""Routes found by the paths they are served at, read from the tables.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.mcp import context, nodes
from enggraph.mcp.deadline import Deadline

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

ALPHA = f"alpha-{uuid.uuid4().hex[:8]}"
ROUTE = "app/items.py::GET /items@L9"


@pytest.fixture(scope="module")
def session() -> Iterator[db.Session]:
    """Lend a database holding one route served at two paths."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path, type) VALUES (%s, %s, %s)",
                (ALPHA, f"/srv/{ALPHA}", "codebase"),
            )
            execute_values(
                cursor,
                "INSERT INTO nodes (project, id, name, type, file_path) VALUES %s",
                [
                    (ALPHA, ROUTE, "GET /items", "route", "app/items.py"),
                    (ALPHA, "app/items.py", "items.py", "file", "app/items.py"),
                ],
            )
            execute_values(
                cursor,
                "INSERT INTO route_paths (project, node_id, method, full_path, mounted)"
                " VALUES %s",
                [
                    (ALPHA, ROUTE, "GET", "/api/items", True),
                    (ALPHA, ROUTE, "GET", "/v1/api/items", True),
                    (ALPHA, ROUTE, "GET", "/items", False),
                ],
            )
        yield db.Session(conn)
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("named", [ALPHA, None])
def test_a_route_is_found_by_the_path_it_is_served_at(
    session: db.Session, monkeypatch: pytest.MonkeyPatch, named: str | None
) -> None:
    """In its project and across projects, with every path it has."""
    monkeypatch.setattr(nodes.db, "query", session.query)
    found = nodes.find_nodes(named, None, "/v1/api/items", 5)
    assert [row["id"] for row in found] == [ROUTE]
    assert found[0]["paths"] == ["GET /api/items", "GET /v1/api/items"]
    assert found[0]["partial_paths"] == ["GET /items"]
    assert ("project" in found[0]) is (named is None)


def test_a_route_in_a_packet_carries_its_paths(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packet reads every route's paths in one statement."""
    monkeypatch.setattr(
        context, "bounded_query", lambda sql, params, *rest: session.query(sql, params)
    )
    entry = {"type": "route"}
    context.with_route_paths([{"key": (ALPHA, ROUTE), "entry": entry}], Deadline(60))
    assert entry == {
        "type": "route",
        "paths": ["GET /api/items", "GET /v1/api/items"],
        "partial_paths": ["GET /items"],
    }

"""The dashboard's node list against what it must answer, on a real database.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg2
import pytest

from enggraph.core import db
from enggraph.web.queries import NODES, NODES_NAMED

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

PROJECT = "node-list"


@pytest.fixture(scope="module")
def listed() -> Iterator[db.Session]:
    """Lend a database holding a project of 20,000 nodes."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path) VALUES (%s, %s)",
                (PROJECT, f"/srv/{PROJECT}"),
            )
            cursor.execute(
                """
                INSERT INTO nodes (project, id, name, type, file_path, summary)
                SELECT %s, path || CASE WHEN one % 4 = 0 THEN '' ELSE '::N' || one END,
                       CASE WHEN one % 700 = 0 THEN 'rds' ELSE 'node' END || one,
                       CASE WHEN one % 4 = 0 THEN 'file' ELSE 'function' END,
                       path, 'Summary ' || one
                  FROM generate_series(1, 20000) AS one
                 CROSS JOIN LATERAL (
                   SELECT 'src/Part' || one % 50 || '/' || one / 4 * 4 || '.py' AS path
                 ) AS where_;
                """.replace(" % ", " %% "),
                (PROJECT,),
            )
        yield db.Session(conn)
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("page", [(50, 0), (50, 100), (5, 19_998), (50, 90_000)])
@pytest.mark.parametrize("name", ["%rds%", "%node1%", "%part7/%", "%none-such%"])
@pytest.mark.parametrize(
    ("kind", "path"),
    [(None, None), ("file", None), (None, "src/Part4/4.py"), ("file", "no/such.py")],
)
def test_a_page_holds_the_same_nodes_and_total(
    listed: db.Session,
    name: str,
    kind: str | None,
    path: str | None,
    page: tuple[int, int],
) -> None:
    """The same rows, with the same columns, in the same order."""
    params = [PROJECT, name, kind, path, *page]
    assert listed.query(NODES_NAMED, params) == listed.query(NODES, params)


def test_the_patterns_of_these_tests_find_nodes(listed: db.Session) -> None:
    """Otherwise two empty answers would be the same."""
    totals = [
        listed.query(NODES_NAMED, [PROJECT, name, None, None, 1, 0])[0]["total"]
        for name in ("%rds%", "%node1%", "%part7/%")
    ]
    assert [int(total) for total in totals] == [28, 11_096, 400]

"""The searches of nodes against what their answers must equal.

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
from enggraph.mcp import nodes
from enggraph.mcp.nodes import SEVERAL

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

# What SEVERAL did before: number every match of every project, then cut.
EVERY_MATCH = """WITH scope AS (
             SELECT p.name, p.type FROM projects AS p
              WHERE ($1::text IS NULL
                     OR p.name = $1
                     OR EXISTS (
                          SELECT 1 FROM org_members AS m
                           WHERE m.organization = $1 AND m.project = p.name
                        ))
                AND ($2::text IS NULL OR p.type = $2)
           ),
           hits AS (
             SELECT n.project, s.type AS project_type, n.id, n.name, n.type,
                    n.file_path, n.summary,
                    n.metadata ->> 'summary_source' AS summary_source,
                    ROW_NUMBER() OVER (
                      PARTITION BY n.project ORDER BY n.id
                    ) AS rn
               FROM nodes AS n
               JOIN scope AS s ON s.name = n.project
              WHERE n.name ILIKE $3 OR n.id ILIKE $3
           )
           SELECT project, project_type, id, name, type, file_path, summary,
                  summary_source
             FROM hits
            ORDER BY rn, project, id
            LIMIT $4"""

PROJECTS = [f"several-{number:02d}" for number in range(1, 26)]
ORGANIZATION = "several-org"


def nodes_of(project: str, place: int) -> list[tuple[str, ...]]:
    """Return the nodes of one project: how often a word is there varies."""
    words = ["frequent"] * 60 + ["middle"] * (place * 3) + ["Mixed-Case_word"] * 2
    if place == 7:
        words.append("only_here")
    rows = []
    for number, word in enumerate(words):
        # Upper and lower case, - and _ test the order of the database's rules.
        folder = ("src", "Src", "a-b", "a_b", "A/b")[number % 5]
        node_id = f"{folder}/{word}/{number:03d}.py"
        rows.append(
            (
                project,
                node_id,
                f"{word}.py",
                "file",
                node_id,
                f"Summary {number}" if number % 2 else None,
                '{"summary_source": "llm"}' if number % 2 else "{}",
            )
        )
    return rows


@pytest.fixture(scope="module")
def searched() -> Iterator[db.Session]:
    """Lend a database holding 25 projects and an organization of 11 of them."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            execute_values(
                cursor,
                "INSERT INTO projects (name, root_path, type) VALUES %s",
                [
                    (name, f"/srv/{name}", "docs" if place % 3 == 0 else "codebase")
                    for place, name in enumerate(PROJECTS, start=1)
                ]
                + [(ORGANIZATION, f"registered://{ORGANIZATION}", "organization")],
            )
            execute_values(
                cursor,
                "INSERT INTO org_members (organization, project) VALUES %s",
                [(ORGANIZATION, name) for name in PROJECTS[4:15]],
            )
            execute_values(
                cursor,
                "INSERT INTO nodes"
                " (project, id, name, type, file_path, summary, metadata) VALUES %s",
                [
                    row
                    for place, name in enumerate(PROJECTS, start=1)
                    for row in nodes_of(name, place)
                ],
            )
        yield db.Session(conn)
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("limit", [1, 5, 20, 50, 10_000])
@pytest.mark.parametrize(
    "word",
    ["frequent", "middle", "only_here", "mixed-case", "Mixed_Case", ".py", "zz-none"],
)
@pytest.mark.parametrize(
    ("named", "kind"),
    [(None, None), (None, "docs"), (None, "codebase"), (ORGANIZATION, None)],
)
def test_the_first_matches_of_each_project_give_the_same_answer(
    searched: db.Session, named: str | None, kind: str | None, word: str, limit: int
) -> None:
    """The same rows, with the same columns, in the same order."""
    params = [named, kind, f"%{word}%", limit]
    assert searched.query(SEVERAL, params) == searched.query(EVERY_MATCH, params)


def test_the_words_of_these_tests_are_found(searched: db.Session) -> None:
    """Otherwise two empty answers would be the same."""
    found = {
        word: len(searched.query(SEVERAL, [ORGANIZATION, None, f"%{word}%", 10_000]))
        for word in ("frequent", "middle", "only_here", "zz-none")
    }
    assert found == {"frequent": 660, "middle": 330, "only_here": 1, "zz-none": 0}


GRADED = [
    ("k8s/", "k8s/", "directory"),
    ("k8s/cm_ingress.yml", "cm_ingress.yml", "file"),
    ("k8s/cm_ingress.yml::kind", "kind", "key"),
    ("k8s-tools/", "k8s-tools/", "directory"),
    ("k8s-tools/k8s-debug/", "k8s-debug/", "directory"),
    ("k8s-tools/k8s-debug/run.sh", "run.sh", "file"),
    ("roles/k8s_key.yml::k8s_key", "k8s_key", "key"),
    ("roles/k8s.yml", "k8s.yml", "file"),
    ("roles/k8sx.yml", "k8sx.yml", "file"),
    ("roles/web-gateway/", "web-gateway/", "directory"),
    ("roles/web-gateway/main.yml", "main.yml", "file"),
    ("roles/web_gateway-proxy.yml", "web_gateway-proxy.yml", "file"),
    (
        "roles/main.tf::resource.aws_rds_cluster.main",
        "resource.aws_rds_cluster.main",
        "block",
    ),
    ("roles/rds (copy).md", "rds (copy).md", "file"),
    ("charts/crds/", "crds/", "directory"),
    ("charts/crds/records.yaml", "records.yaml", "file"),
    ("charts/rds/", "rds/", "directory"),
    ("charts/rds/values.yaml", "values.yaml", "file"),
    ("src/caf\u00e9/menu.py", "menu.py", "file"),
    ("src/caf\u00e9-menu.py", "caf\u00e9-menu.py", "file"),
    ("src/grand_caf\u00e9.py", "grand_caf\u00e9.py", "file"),
]


@pytest.mark.parametrize(
    "query", ["k8s", "rds", "web_gateway", "gateway", "caf\u00e9", "yml", "a"]
)
def test_one_project_is_ordered_by_the_grades_of_python(query: str) -> None:
    """The statement and grade() put the same rows in the same groups."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "INSERT INTO projects (name, root_path, type) VALUES (%s, %s, %s)",
                ("graded", "/srv/graded", "codebase"),
            )
            execute_values(
                cursor,
                "INSERT INTO nodes (project, id, name, type, file_path) VALUES %s",
                [("graded", *row, None) for row in GRADED],
            )
        session = db.Session(conn)
        sql, params = nodes.one_project(query)
        rows = session.query(sql, ["graded", f"%{query}%", 100, *params])
    finally:
        conn.rollback()
        conn.close()
    wanted = nodes.whole_name(query)
    grades = [nodes.grade(row, wanted) for row in rows]
    assert rows
    assert grades == sorted(grades)

"""The links around a node, read from the tables, against project_links.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.mcp import links

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

SUFFIX = uuid.uuid4().hex[:8]
ALPHA, BETA, GAMMA = (f"{name}-{SUFFIX}" for name in ("alpha", "beta", "gamma"))
PROVIDED = [
    (ALPHA, "image", "worker", "deploy/"),
    (ALPHA, "npm", "api", "./"),
    (ALPHA, "pypi", "lib", "lib/"),
    (GAMMA, "pypi", "lib", "vendor/"),
    (BETA, "host", "web-01.example.com", "infra/web.yaml"),
]
TAKEN = [
    (BETA, "image", "worker", "compose.yml::service.job", "uses_image"),
    (BETA, "pypi", "lib", "pyproject.toml", "depends_on"),
    (BETA, "npm", "api", "package.json", "depends_on"),
    (ALPHA, "host", "web-01.example.com", "nodes/web-01.yaml", "deploys_to"),
]
NEAR = [
    (ALPHA, "deploy/"),
    (ALPHA, "lib/"),
    (ALPHA, "nodes/web-01.yaml"),
    (ALPHA, "src/app.py"),
    (ALPHA, "./"),
    (BETA, "compose.yml::service.job"),
]
FROM_VIEW = """SELECT source_project, source_id, target_project, target_id,
       relation_type
  FROM project_links
 WHERE source_project LIKE $1 OR target_project LIKE $1"""


@pytest.fixture(scope="module")
def session() -> Iterator[db.Session]:
    """Lend a database holding three projects and the names they trade."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        with conn.cursor() as cursor:
            execute_values(
                cursor,
                "INSERT INTO projects (name, root_path, type) VALUES %s",
                [(name, f"/srv/{name}", "codebase") for name in (ALPHA, BETA, GAMMA)],
            )
            execute_values(
                cursor,
                "INSERT INTO provided_names (project, kind, name, node_id) VALUES %s",
                PROVIDED,
            )
            execute_values(
                cursor,
                "INSERT INTO taken_names"
                " (project, kind, name, source_id, relation_type) VALUES %s",
                TAKEN,
            )
            cursor.execute(
                "INSERT INTO declared_links (source_project, source_id, target_project,"
                " target_id, relation_type) VALUES (%s, %s, %s, %s, %s)",
                (ALPHA, "src/app.py", BETA, "svc/", "calls_api"),
            )
            cursor.execute(
                "INSERT INTO nodes (project, id, name, type, file_path, summary)"
                " VALUES (%s, 'compose.yml::service.job', 'job', 'service',"
                " 'compose.yml', 'Runs the nightly job')",
                (BETA,),
            )
        yield db.Session(conn)
    finally:
        conn.rollback()
        conn.close()


def around(session: db.Session, per_node: int = 10) -> list[dict[str, Any]]:
    """Read the links around NEAR the way get_context does."""
    near = [{"project": project, "id": node} for project, node in NEAR]
    return session.query(links.LINKS_AROUND, links.links_params(near, per_node))


def test_the_tables_answer_what_the_view_answers(session: db.Session) -> None:
    """Both directions, the one-provider rule and the links declared by hand."""
    viewed = set()
    near = set(NEAR)
    for row in session.query(FROM_VIEW, [f"%-{SUFFIX}"]):
        source = (row["source_project"], row["source_id"])
        target = (row["target_project"], row["target_id"])
        if source in near:
            viewed.add((*source, *target, row["relation_type"], "outgoing"))
        if target in near:
            viewed.add((*target, *source, row["relation_type"], "incoming"))
    read = {
        (
            row["near_project"],
            row["near_id"],
            row["far_project"],
            row["far_id"],
            row["relation_type"],
            row["direction"],
        )
        for row in around(session)
    }
    assert read == viewed
    assert (ALPHA, "deploy/", BETA, "compose.yml::service.job") in {
        one[:4] for one in read
    }
    assert not any(one[1] == "lib/" for one in read)
    assert (ALPHA, "src/app.py", BETA, "svc/", "calls_api", "outgoing") in read


def test_the_far_node_is_described_when_the_graph_has_it(
    session: db.Session,
) -> None:
    """Its name and summary come along; a far end with no node has none."""
    rows = {row["far_id"]: row for row in around(session)}
    job = rows["compose.yml::service.job"]
    assert (job["far_name"], job["far_summary"]) == ("job", "Runs the nightly job")
    assert job["project_type"] == "codebase"
    assert rows["svc/"]["far_name"] is None


def test_each_near_node_keeps_at_most_the_cap(session: db.Session) -> None:
    """The cap is counted per node, not over the whole answer."""
    rows = around(session, per_node=1)
    per_node: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (row["near_project"], row["near_id"])
        per_node[key] = per_node.get(key, 0) + 1
    assert per_node and max(per_node.values()) == 1


def test_the_linked_projects_are_both_ends_of_a_link(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project whose only name is ambiguous takes part in no link."""
    monkeypatch.setattr(links.db, "query", session.query)
    monkeypatch.setattr(links, "_linked", None)
    linked = links.linked_projects()
    assert {ALPHA, BETA} <= linked
    assert GAMMA not in linked

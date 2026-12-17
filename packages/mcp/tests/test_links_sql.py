"""The links around a node, read from the tables, against project_links.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.mcp import knowledge, links

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

SUFFIX = uuid.uuid4().hex[:8]
ALPHA, BETA, GAMMA, DELTA = (
    f"{name}-{SUFFIX}" for name in ("alpha", "beta", "gamma", "delta")
)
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
NETWORKS = [
    (ALPHA, "203.0.113.0/24", "infra/net.tf", "declares"),
    (BETA, "203.0.113.10/32", "data/node.yaml", "mentions"),
    (BETA, "203.0.113.0/25", "docs/plan.md", "mentions"),
    (DELTA, "203.0.0.0/16", "vendor/net.yaml", "mentions"),
    (ALPHA, "198.51.100.7/32", "nodes/a.yaml", "mentions"),
    (BETA, "198.51.100.0/24", "data/node.yaml", "mentions"),
    (DELTA, "198.51.100.0/24", "vendor/net.yaml", "mentions"),
    (ALPHA, "198.51.100.200/32", "nodes/a.yaml", "mentions"),
    (BETA, "198.51.100.128/25", "data/node.yaml", "mentions"),
    (DELTA, "198.51.100.128/25", "vendor/net.yaml", "declares"),
    (GAMMA, "203.0.0.0/8", "acl.yaml", "lists"),
]
REFS = "_refs"
PANEL, PINNED, UPSTREAM, ELSEWHERE, RANGE = (
    f"{about}/{slug}-{SUFFIX}"
    for about, slug in (
        (ALPHA, "panel"),
        (ALPHA, "pinned"),
        ("_global", "upstream"),
        (DELTA, "panel"),
        ("_global", "range"),
    )
)
REF_ROWS = [
    (PANEL, ALPHA, "metric", "alpha_requests_total"),
    (PINNED, ALPHA, "metric", "alpha_requests_total"),
    (UPSTREAM, None, "pypi", "lib"),
    (ELSEWHERE, DELTA, "metric", "alpha_requests_total"),
    (RANGE, None, "network", "203.0.113.0/24"),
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
                [
                    (name, f"/srv/{name}", "codebase")
                    for name in (ALPHA, BETA, GAMMA, DELTA)
                ],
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
            execute_values(
                cursor,
                "INSERT INTO network_names (project, cidr, source_id, role) VALUES %s",
                NETWORKS,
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
            cursor.execute(
                "INSERT INTO provided_names (project, kind, name, node_id)"
                " VALUES (%s, 'metric', 'alpha_requests_total', 'src/metrics.py')",
                (ALPHA,),
            )
            cursor.execute(
                "INSERT INTO projects (name, root_path, type)"
                " VALUES (%s, 'refs://agent', 'refs') ON CONFLICT (name) DO NOTHING",
                (REFS,),
            )
            for ref_id, about, kind, name in REF_ROWS:
                metadata = {
                    "about": about,
                    "system": "grafana",
                    "url": f"https://grafana.example.com/{ref_id}",
                    "relation": "shown_in",
                }
                cursor.execute(
                    "INSERT INTO nodes (project, id, name, type, summary, metadata)"
                    " VALUES (%s, %s, %s, 'ref', %s, %s::jsonb)",
                    (REFS, ref_id, ref_id, ref_id, json.dumps(metadata)),
                )
                cursor.execute(
                    "INSERT INTO record_names (record_project, record_id, kind, name)"
                    " VALUES (%s, %s, %s, %s)",
                    (REFS, ref_id, kind, name),
                )
            cursor.execute(
                "INSERT INTO record_links (record_project, record_id, project, node_id)"
                " VALUES (%s, %s, %s, 'src/metrics.py')",
                (REFS, PINNED, ALPHA),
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


def network_rows(session: db.Session) -> set[tuple[str, str, str, str, str, str]]:
    """Read the network links among the projects of this module."""
    rows = session.query(
        f"""SELECT * FROM {links.network_links()} AS w
      WHERE w.source_project LIKE $1""",
        [f"%-{SUFFIX}"],
    )
    return {
        (
            row["source_project"],
            row["source_id"],
            row["target_project"],
            row["target_id"],
            row["name"],
            row["note"],
        )
        for row in rows
    }


def test_an_address_links_to_the_narrowest_network_of_another_project(
    session: db.Session,
) -> None:
    """Its own project's networks do not count, nor broader or listed ones."""
    read = network_rows(session)
    net = "203.0.113.0/24"
    assert (BETA, "data/node.yaml", ALPHA, "infra/net.tf", "203.0.113.10", net) in read
    assert (BETA, "docs/plan.md", ALPHA, "infra/net.tf", "203.0.113.0/25", net) in read
    assert (
        ALPHA,
        "infra/net.tf",
        DELTA,
        "vendor/net.yaml",
        net,
        "203.0.0.0/16",
    ) in read
    assert not any(GAMMA in (one[0], one[2]) for one in read)


def test_a_network_several_projects_hold_links_to_the_one_declaring_it(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held by two that only mention it, it is listed as ambiguous instead."""
    read = network_rows(session)
    assert (
        ALPHA,
        "nodes/a.yaml",
        DELTA,
        "vendor/net.yaml",
        "198.51.100.200",
        "198.51.100.128/25",
    ) in read
    assert not any(one[4] == "198.51.100.7" for one in read)
    monkeypatch.setattr(links.db, "query", session.query)
    answer = links.project_links([ALPHA], "outgoing", 1, None, None)
    ambiguous = [one for one in answer["ambiguous"] if one["kind"] == "network"]
    assert [(one["name"], one["candidates"]) for one in ambiguous] == [
        ("198.51.100.7", [BETA, DELTA])
    ]
    assert any(
        edge["to"] == DELTA and edge["relation"] == "in_network"
        for edge in answer["edges"]
    )


def test_a_packet_reaches_the_network_a_near_file_shares(session: db.Session) -> None:
    """Both ways, from a file or a symbol in it: its network and what lies inside."""
    near = [
        {"project": BETA, "id": "data/node.yaml"},
        {"project": ALPHA, "id": "infra/net.tf::resource.aws_subnet.web"},
    ]
    rows = session.query(links.LINKS_AROUND, links.links_params(near, 10))
    read = {
        (row["near_id"], row["far_project"], row["far_id"], row["direction"])
        for row in rows
        if row["relation_type"] == "in_network"
    }
    assert ("data/node.yaml", ALPHA, "infra/net.tf", "outgoing") in read
    subnet = "infra/net.tf::resource.aws_subnet.web"
    assert (subnet, BETA, "data/node.yaml", "incoming") in read
    assert (subnet, BETA, "docs/plan.md", "incoming") in read
    assert (subnet, DELTA, "vendor/net.yaml", "outgoing") in read


def test_a_network_is_found_with_what_holds_it_and_what_it_holds(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declared rows provide it, mentioned rows take it, each saying how."""
    monkeypatch.setattr(links.db, "query", session.query)
    found = links.find_name("203.0.113.0/24", None, None, None)
    provides = {
        (one["project"], one["node_id"], one["relation"]) for one in found["provides"]
    }
    takes = {(one["project"], one["name"], one["relation"]) for one in found["takes"]}
    assert (ALPHA, "infra/net.tf", "same") in provides
    assert (BETA, "203.0.113.10", "inside") in takes
    assert (DELTA, "203.0.0.0/16", "contains") in takes
    assert (GAMMA, "203.0.0.0/8", "contains") in takes


def test_a_reference_is_reached_through_a_name_the_node_itself_holds(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attached comes first and once; a directory above a pin reaches nothing."""
    monkeypatch.setattr(links.db, "query", session.query)
    monkeypatch.setattr(links.db, "prepared", session.prepared)
    found = knowledge.knowledge_for([{"project": ALPHA, "node_id": "src/metrics.py"}])
    ours = {row["record_id"]: row for row in found if row["record_id"].endswith(SUFFIX)}
    assert set(ours) == {PANEL, PINNED, ELSEWHERE}
    assert "through" not in ours[PINNED]
    assert ours[PANEL]["through"] == {"kind": "metric", "name": "alpha_requests_total"}
    assert ours[PANEL]["url"] == f"https://grafana.example.com/{PANEL}"
    assert [row["record_id"] for row in found].index(PINNED) < [
        row["record_id"] for row in found
    ].index(PANEL)
    taken = knowledge.knowledge_for([{"project": BETA, "node_id": "pyproject.toml"}])
    assert UPSTREAM in {row["record_id"] for row in taken}
    below = knowledge.knowledge_for([{"project": ALPHA, "node_id": "lib/core.py"}])
    assert UPSTREAM not in {row["record_id"] for row in below}


def test_a_name_finds_its_references_loosely_within_the_scope(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reference about another project stays out; a global one is everywhere."""
    monkeypatch.setattr(links.db, "query", session.query)
    found = links.find_name("Alpha-Requests-Total", ALPHA, None, None)
    assert {row["id"] for row in found["references"]} == {PANEL, PINNED}
    assert found["references"][0]["system"] == "grafana"
    everywhere = links.find_name("alpha_requests_total", None, None, "metric")
    assert ELSEWHERE in {row["id"] for row in everywhere["references"]}
    upstream = links.find_name("lib", BETA, None, "pypi")
    assert [row["id"] for row in upstream["references"]] == [UPSTREAM]


def test_an_address_finds_the_reference_to_a_network_around_it(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network name is matched by containment, either way."""
    monkeypatch.setattr(links.db, "query", session.query)
    inside = links.find_name("203.0.113.10", None, None, None)
    assert RANGE in {row["id"] for row in inside["references"]}
    around = links.find_name("203.0.0.0/16", None, None, None)
    assert RANGE in {row["id"] for row in around["references"]}
    apart = links.find_name("198.51.100.7", None, None, None)
    assert RANGE not in {row["id"] for row in apart.get("references", [])}

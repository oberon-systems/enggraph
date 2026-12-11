"""Every MCP tool against a live stack, over the transport a client uses.

Skipped unless EVAL_MCP_URL names a server over the eval corpus
(`make eval-up`).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from typing import Any

import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from cases import CASES, FILE, LINKED, PROJECT, SCRATCH, Case
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.environ.get("EVAL_MCP_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(MCP_URL is None, reason="EVAL_MCP_URL is not set"),
]


class Live:
    """One session, called from tests that are not coroutines."""

    def __init__(self, portal: BlockingPortal, session: ClientSession) -> None:
        """Take the loop the session lives on, and the session."""
        self._portal = portal
        self._session = session
        self.state: dict[str, str] = {}

    def tools(self) -> list[str]:
        """Return the names the server lists."""
        listed = self._portal.call(self._session.list_tools)
        return [tool.name for tool in listed.tools]

    def raw(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        """Call a tool and return whether it failed, and its text."""
        result = self._portal.call(self._session.call_tool, name, args)
        body = "\n".join(getattr(part, "text", "") for part in result.content)
        return bool(result.isError), body

    def call(self, name: str, args: dict[str, Any]) -> str:
        """Call a tool that must answer."""
        failed, body = self.raw(name, args)
        assert not failed, body
        return body


@pytest.fixture(scope="module")
def live() -> Iterator[Live]:
    """Open one session on the eval project for the whole module."""
    with start_blocking_portal() as portal:
        streams = portal.wrap_async_context_manager(
            streamablehttp_client(f"{MCP_URL}/mcp/{PROJECT}")
        )
        with streams as (read, write, _):
            opened = portal.wrap_async_context_manager(ClientSession(read, write))
            with opened as session:
                portal.call(session.initialize)
                yield Live(portal, session)


def first_json(body: str) -> Any:  # noqa: ANN401
    """Parse an answer; the first call of a session carries a skill check after it."""
    return json.JSONDecoder().raw_decode(body)[0]


def test_every_listed_tool_has_a_case(live: Live) -> None:
    """A tool nobody calls here is a tool nobody checked."""
    assert sorted({case.tool for case in CASES}) == sorted(live.tools())


@pytest.mark.parametrize("case", CASES, ids=[case.tool for case in CASES])
def test_a_tool_answers(live: Live, case: Case) -> None:
    """In order: each write is read back and undone."""
    body = live.call(case.tool, case.args(live.state))
    assert body
    if case.keep is not None:
        value = first_json(body)[0].get(case.keep)
        assert isinstance(value, str) and value, f"no {case.keep} in {body}"
        live.state[case.keep] = value


def test_a_string_is_found_in_the_indexed_trees_with_file_and_line(live: Live) -> None:
    """Whatever separates its words in the file."""
    found = first_json(
        live.call(
            "search_text",
            {"pattern": "web_01_example_com", "loose": True, "project": "*"},
        )
    )
    where = {(one["project"], one["path"], one["line"]) for one in found["matches"]}
    assert (PROJECT, "infra/circuits/web/config.yaml", 3) in where


@pytest.mark.parametrize(
    "spelled", ["web-01.example.com", "WEB_01_example_com", "web-01"]
)
def test_a_host_is_found_by_any_spelling_of_it(live: Live, spelled: str) -> None:
    """Who defines it and who uses it."""
    found = first_json(
        live.call("find_linked_name", {"name": spelled, "kind": "host", "project": "*"})
    )
    provided = {(one["project"], one["node_id"]) for one in found["provides"]}
    assert (PROJECT, "infra/circuits/web/config.yaml") in provided
    assert LINKED in {one["project"] for one in found["takes"]}


def test_a_document_naming_a_host_takes_it(live: Live) -> None:
    """Beta's README names the host alpha creates; outside hosts are not unprovided."""
    found = first_json(
        live.call(
            "find_linked_name",
            {"name": "web-01.example.com", "kind": "host", "project": "*"},
        )
    )
    taken = {
        (one["project"], one["node_id"], one["relation"]) for one in found["takes"]
    }
    assert (LINKED, "README.md", "mentions") in taken
    links = first_json(live.call("get_project_links", {"project": LINKED}))
    assert not any(one["kind"] == "host" for one in links["unprovided"])


def test_an_address_is_found_in_the_subnet_another_project_declares(
    live: Live,
) -> None:
    """Beta's node and README name an address of the subnet alpha's circuit makes."""
    found = first_json(
        live.call("find_linked_name", {"name": "192.0.2.10", "project": "*"})
    )
    provided = {(one["project"], one["node_id"]) for one in found["provides"]}
    assert (PROJECT, "infra/circuits/web/main.tf") in provided
    taken = {(one["project"], one["node_id"]) for one in found["takes"]}
    assert (LINKED, "deploy/data/nodes/web-01.example.com.yaml") in taken
    assert (LINKED, "README.md") in taken


def test_beta_is_linked_to_everything_alpha_provides_that_it_takes(live: Live) -> None:
    """One edge per kind of name and relation."""
    links = first_json(live.call("get_project_links", {"direction": "incoming"}))
    kinds = sorted(
        (edge["kind"], edge["relation"])
        for edge in links["edges"]
        if edge["from"] == LINKED and edge["to"] == PROJECT
    )
    assert kinds == [
        ("bucket", "uses_bucket"),
        ("host", "deploys_to"),
        ("host", "mentions"),
        ("image", "uses_image"),
        ("network", "in_network"),
        ("npm", "depends_on"),
        ("pypi", "depends_on"),
    ]


def test_a_circuit_is_traced_to_the_node_deploying_onto_its_host(live: Live) -> None:
    """Across the two projects."""
    trace = first_json(live.call("trace", {"node_id": "infra/circuits/web/"}))
    taken = {
        (one["to"]["project"], one["to"]["id"])
        for one in trace["steps"]
        if one["way"] == "taken_by"
    }
    assert (LINKED, "deploy/data/nodes/web-01.example.com.yaml") in taken
    assert trace["chains"]


def edges_of(live: Live, args: dict[str, Any]) -> list[str]:
    """Spell the neighbours of a node as `relation id`."""
    rows = first_json(live.call("get_code_graph_neighbors", args))
    return [f"{row['relation_type']} {row['node_id']}" for row in rows]


def test_a_terraform_circuit_leads_to_its_module_and_its_config(live: Live) -> None:
    """Both are files the circuit reads."""
    edges = edges_of(live, {"node_id": "infra/circuits/web/main.tf"})
    assert "uses_module infra/modules/compute/main.tf" in edges
    assert "reads_file infra/circuits/web/config.yaml" in edges


def test_a_workspace_role_leads_to_the_modules_it_runs(live: Live) -> None:
    """In the project that holds the role."""
    edges = edges_of(
        live, {"project": LINKED, "node_id": "deploy/data/roles/portal.yaml"}
    )
    assert "includes_module deploy/modules/nginx/requires.yaml" in edges


def test_a_change_under_the_alpha_worker_reaches_beta(live: Live) -> None:
    """Through the image beta runs."""
    answer = first_json(live.call("impact_analysis", {"symbol": "worker/main.py"}))
    crossing = answer["impact"]["cross_project"]
    assert any((hit.get("link") or {}).get("from") == LINKED for hit in crossing)


WORKER_QUESTION = "worker entry point that wires the queue handlers"


def test_a_packet_about_the_alpha_worker_brings_what_beta_takes_of_it(
    live: Live,
) -> None:
    """Beta depends on the package worker/, the directory holding the hit."""
    asked = {"query": WORKER_QUESTION, "include_chunks": False}
    packet = first_json(live.call("get_context", asked))
    linked = [one for one in packet["entries"] if one.get("project") == LINKED]
    assert any(one["why"] == "depends_on into worker/" for one in linked)
    crossing = [one for one in packet["relationships"] if "to_project" in one]
    assert all(one["to_project"] == LINKED for one in crossing)
    alone = first_json(live.call("get_context", {**asked, "expand": {"links": 0}}))
    assert not any(one.get("project") == LINKED for one in alone["entries"])


def test_a_memory_comes_back_from_the_code_it_names(live: Live) -> None:
    """From the node, from a file below it, and from a change to that file."""
    record = f"{PROJECT}/{SCRATCH}"
    live.call(
        "save_memory",
        {
            "memory_id": SCRATCH,
            "title": "e2e knowledge",
            "text": "e2e",
            "nodes": ["worker/"],
        },
    )
    try:
        read = first_json(live.call("get_memory", {"node_id": FILE}))
        found = {one["id"]: one for one in read}
        assert record in found
        (node,) = found[record]["nodes"]
        assert node["node_id"] == "worker/"
        assert node["missing"] is False

        neighbours = first_json(
            live.call("get_code_graph_neighbors", {"node_id": "worker/"})
        )
        known = {(one["node_id"], one["direction"]) for one in neighbours}
        assert (record, "knowledge") in known

        impact = first_json(live.call("impact_analysis", {"symbol": FILE}))
        assert record in {one["record_id"] for one in impact["knowledge"]}
    finally:
        live.call("drop_memory", {"memory_id": SCRATCH})


def test_a_gap_keeps_the_question_it_failed_on_grouped_by_code(live: Live) -> None:
    """The question is what makes a gap a test case."""
    live.call(
        "save_suggestion",
        {
            "suggestion_id": SCRATCH,
            "title": "e2e gap",
            "detail": "e2e",
            "query": "where is the daily report built",
            "nodes": [FILE],
        },
    )
    try:
        (gap,) = first_json(live.call("get_suggestions", {"suggestion_id": SCRATCH}))
        assert gap["queries"] == ["where is the daily report built"]
        assert [one["node_id"] for one in gap["nodes"]] == [FILE]

        grouped = first_json(live.call("get_suggestions", {"group_by": "directory"}))
        keys = {(one["key"], one["project"]) for one in grouped["groups"]}
        assert ("worker/reports/", PROJECT) in keys
    finally:
        live.call("drop_suggestion", {"suggestion_id": SCRATCH})


def test_a_gap_saved_without_a_bump_keeps_when_it_was_last_seen(
    live: Live,
) -> None:
    """Only a sighting moves last_seen; a correction keeps it."""
    gap = {"suggestion_id": SCRATCH, "title": "e2e gap", "detail": "e2e"}
    live.call("save_suggestion", gap)
    try:
        (seen,) = first_json(live.call("get_suggestions", {"suggestion_id": SCRATCH}))

        time.sleep(1.1)
        live.call("save_suggestion", {**gap, "detail": "fixed", "bump": False})
        (kept,) = first_json(live.call("get_suggestions", {"suggestion_id": SCRATCH}))
        assert kept["last_seen"] == seen["last_seen"]
        assert kept["hits"] == seen["hits"]

        time.sleep(1.1)
        live.call("save_suggestion", gap)
        (moved,) = first_json(live.call("get_suggestions", {"suggestion_id": SCRATCH}))
        assert moved["last_seen"] > seen["last_seen"]
        assert moved["hits"] == seen["hits"] + 1
    finally:
        live.call("drop_suggestion", {"suggestion_id": SCRATCH})


def test_an_issue_is_closed_by_a_commit_and_the_plan_that_carried_it(
    live: Live,
) -> None:
    """Only what is given changes, and dropping the plan unties the issue."""
    live.call("save_plan", {"plan_id": SCRATCH, "title": "e2e", "content": "e2e"})
    try:
        prompt = {"prompt_id": SCRATCH, "plan_id": SCRATCH}
        live.call("save_prompt", {**prompt, "title": "e2e", "content": "e2e"})
        opened = live.call(
            "save_issue",
            {
                "issue_id": SCRATCH,
                "title": "e2e issue",
                "detail": "e2e",
                "kind": "bug",
                "severity": "high",
                "priority": "urgent",
                "plan_id": SCRATCH,
                "nodes": [FILE],
            },
        )
        assert "opened" in opened and "open)" in opened
        saved = live.call(
            "save_plan",
            {"plan_id": SCRATCH, "title": "e2e", "content": "e2e"},
        )
        assert f"Issue {PROJECT}/{SCRATCH}" in saved

        live.call(
            "save_issue",
            {"issue_id": SCRATCH, "status": "closed", "commit": "ABCDEF1"},
        )
        (issue,) = first_json(live.call("get_issues", {"issue_id": SCRATCH}))
        assert issue["title"] == "e2e issue" and issue["detail"] == "e2e"
        assert issue["status"] == "closed" and issue["closed_at"]
        assert issue["commit"] == "abcdef1"
        assert issue["severity"] == "high" and issue["priority"] == "urgent"
        assert issue["plan"]["prompts"] == [{"id": SCRATCH, "status": "active"}]
        assert [one["node_id"] for one in issue["nodes"]] == [FILE]
        listed = first_json(live.call("get_issues", {}))
        assert f"{PROJECT}/{SCRATCH}" not in {one["id"] for one in listed}

        dropped = live.call("drop_plan", {"plan_id": SCRATCH})
        assert f"{PROJECT}/{SCRATCH}" in dropped
        (issue,) = first_json(live.call("get_issues", {"issue_id": SCRATCH}))
        assert issue["plan_id"] is None and issue["plan"] is None

        live.call("save_issue", {"issue_id": SCRATCH, "status": "open"})
        (issue,) = first_json(live.call("get_issues", {"issue_id": SCRATCH}))
        assert issue["closed_at"] is None and issue["commit"] == "abcdef1"
    finally:
        live.call("drop_plan", {"plan_id": SCRATCH})
        live.call("drop_issue", {"issue_id": SCRATCH})


def test_an_issue_refuses_a_bad_commit_and_an_unknown_plan(live: Live) -> None:
    """Both are checked before anything is written."""
    failed, body = live.raw(
        "save_issue",
        {
            "issue_id": SCRATCH,
            "title": "e2e",
            "detail": "e2e",
            "kind": "bug",
            "severity": "low",
            "priority": "low",
            "commit": "not-a-hash",
        },
    )
    assert failed and "git commit hash" in body
    failed, body = live.raw(
        "save_issue",
        {
            "issue_id": SCRATCH,
            "title": "e2e",
            "detail": "e2e",
            "kind": "bug",
            "severity": "low",
            "priority": "low",
            "plan_id": "no-such-plan",
        },
    )
    assert failed and 'No plan "no-such-plan"' in body
    failed, body = live.raw(
        "save_issue",
        {"issue_id": SCRATCH, "title": "e2e", "detail": "e2e", "kind": "bug"},
    )
    assert failed and "severity, priority" in body
    failed, body = live.raw("get_issues", {"issue_id": SCRATCH})
    assert not failed and body.startswith(f'No issue "{SCRATCH}"')


def test_a_whole_name_is_found_before_the_names_that_hold_it(live: Live) -> None:
    """The ids of both files sort after others that only contain the word."""
    args = {"query": "service", "project": PROJECT, "limit": 2}
    found = first_json(live.call("search_code_nodes", args))
    assert [row["id"] for row in found] == [
        "src/auth/service.ts",
        "src/payments/service.ts",
    ]


def test_a_hyphen_finds_a_name_with_an_underscore(live: Live) -> None:
    """The other way round has always worked, as _ is a wildcard."""
    args = {"query": "test-daily", "project": PROJECT}
    found = first_json(live.call("search_code_nodes", args))
    assert found[0]["id"] == "worker/tests/test_daily.py"


def test_words_no_name_holds_are_found_in_the_text(live: Live) -> None:
    """One such word is still answered with nothing."""
    args = {"query": "password salt sha256", "project": PROJECT}
    found = first_json(live.call("search_code_nodes", args))
    assert all(row["matched"] == "text" for row in found)
    assert "src/auth/password.ts" in [row["file_path"] for row in found]
    args = {"query": "LedgerService", "project": PROJECT}
    assert first_json(live.call("search_code_nodes", args)) == []


def test_lexical_mode_answers_with_no_vector_rank(live: Live) -> None:
    """And says the half was left out because it was asked to be."""
    body = live.call("search_code", {"query": "AuthService", "mode": "lexical"})
    note, _, rows = body.partition("\n\n")
    assert note.startswith("Mode lexical: ")
    found = first_json(rows)
    assert found
    assert all(row["vector_rank"] is None for row in found)


def test_hybrid_mode_named_aloud_answers_what_no_mode_answers(live: Live) -> None:
    """The line naming the mode is the only difference."""
    plain = live.call("search_code", {"query": "AuthService", "rerank": False})
    named = live.call(
        "search_code", {"query": "AuthService", "rerank": False, "mode": "hybrid"}
    )
    assert named.startswith("Mode hybrid.")
    assert first_json(named.partition("\n\n")[2]) == first_json(
        plain[plain.index("[") :]
    )


def test_vector_mode_never_answers_from_the_lexical_half(live: Live) -> None:
    """Refused with the reason, or every row found by its vector alone."""
    failed, body = live.raw("search_code", {"query": "AuthService", "mode": "vector"})
    if failed:
        assert "mode vector cannot answer" in body
        return
    note, _, rows = body.partition("\n\n")
    assert note.startswith("Mode vector: ")
    assert all(row["lexical_rank"] is None for row in first_json(rows))


def test_an_unknown_mode_is_refused_with_the_ones_allowed(live: Live) -> None:
    """Like every other argument that takes one of a few values."""
    failed, body = live.raw("search_code", {"query": "AuthService", "mode": "exact"})
    assert failed
    assert "mode must be one of lexical, vector, hybrid" in body


def test_a_prompt_is_listed_under_its_plan_and_goes_with_it(live: Live) -> None:
    """It takes the plan's scope, and no prompt outlives its plan."""
    live.call("save_plan", {"plan_id": SCRATCH, "title": "e2e", "content": "e2e"})
    try:
        live.call(
            "save_prompt",
            {
                "prompt_id": SCRATCH,
                "plan_id": SCRATCH,
                "title": "e2e",
                "content": "e2e",
            },
        )
        plans = first_json(live.call("get_plans", {}))
        plan = next(one for one in plans if one["id"] == SCRATCH)
        assert plan["prompts"] == [{"id": SCRATCH, "status": "active"}]
        assert "content" not in plan
        prompts = first_json(live.call("get_prompts", {"plan_id": SCRATCH}))
        assert [one["project"] for one in prompts] == [PROJECT]
        assert [one["content"] for one in prompts] == ["e2e"]
    finally:
        dropped = live.call("drop_plan", {"plan_id": SCRATCH})
    assert f"Its prompts went with it: {SCRATCH}." in dropped
    assert first_json(live.call("get_prompts", {"plan_id": SCRATCH})) == []


def test_one_plan_and_one_prompt_are_read_in_full_by_id(live: Live) -> None:
    """A listing leaves the text out; naming the record brings it back."""
    live.call(
        "save_plan",
        {"plan_id": SCRATCH, "title": "e2e", "content": "e2e", "status": "draft"},
    )
    try:
        live.call(
            "save_prompt",
            {
                "prompt_id": SCRATCH,
                "plan_id": SCRATCH,
                "title": "e2e",
                "content": "e2e",
                "status": "draft",
            },
        )
        assert SCRATCH not in {
            one["id"] for one in first_json(live.call("get_plans", {}))
        }
        listed = first_json(live.call("get_plans", {"status": "*"}))
        plan = next(one for one in listed if one["id"] == SCRATCH)
        assert "content" not in plan
        [plan] = first_json(live.call("get_plans", {"plan_id": SCRATCH}))
        assert (plan["content"], plan["status"]) == ("e2e", "draft")
        listed = first_json(live.call("get_prompts", {"status": "*"}))
        prompt = next(one for one in listed if one["id"] == SCRATCH)
        assert "content" not in prompt
        [prompt] = first_json(live.call("get_prompts", {"prompt_id": SCRATCH}))
        assert (prompt["content"], prompt["plan_id"]) == ("e2e", SCRATCH)
    finally:
        dropped = live.call("drop_plan", {"plan_id": SCRATCH})
    assert f"Its prompts went with it: {SCRATCH}." in dropped
    assert first_json(live.call("get_prompts", {"plan_id": SCRATCH})) == []


def test_a_prompt_for_a_plan_that_does_not_exist_is_refused(live: Live) -> None:
    """A prompt executes a plan, so the plan comes first."""
    failed, body = live.raw(
        "save_prompt",
        {
            "prompt_id": SCRATCH,
            "plan_id": "no-such-plan",
            "title": "e2e",
            "content": "e2e",
        },
    )
    assert failed
    assert 'No plan "no-such-plan"' in body
    assert first_json(live.call("get_prompts", {"status": "*"})) == []


def test_a_roadmap_item_leads_to_its_plan_and_that_plans_prompt(live: Live) -> None:
    """One read walks from the item to the plan and on to the prompt."""
    live.call("save_plan", {"plan_id": SCRATCH, "title": "e2e", "content": "e2e"})
    live.call("save_roadmap", {"roadmap_id": SCRATCH, "title": "e2e"})
    try:
        live.call(
            "save_prompt",
            {
                "prompt_id": SCRATCH,
                "plan_id": SCRATCH,
                "title": "e2e",
                "content": "e2e",
            },
        )
        for item, plan in (("first", SCRATCH), ("second", "")):
            live.call(
                "save_roadmap_item",
                {
                    "roadmap_id": SCRATCH,
                    "item_id": item,
                    "title": item,
                    "plan_id": plan,
                },
            )
        live.call(
            "save_roadmap_item",
            {"roadmap_id": SCRATCH, "item_id": "second", "position": 1},
        )
        found = first_json(live.call("get_roadmaps", {"roadmap_id": SCRATCH}))
        items = found[0]["items"]
        assert [one["id"] for one in items] == ["second", "first"]
        assert items[0]["title"] == "second" and items[0]["plan_id"] is None
        assert items[1]["plan_status"] == "active"
        assert items[1]["prompts"] == [{"id": SCRATCH, "status": "active"}]
        plans = first_json(live.call("get_plans", {}))
        plan = next(one for one in plans if one["id"] == SCRATCH)
        assert [one["id"] for one in plan["roadmap_items"]] == ["first"]
        saved = live.call(
            "save_plan",
            {
                "plan_id": SCRATCH,
                "title": "e2e",
                "content": "e2e",
                "status": "completed",
            },
        )
        assert f"Roadmap item {SCRATCH}/first" in saved

        live.call("drop_plan", {"plan_id": SCRATCH})
        found = first_json(live.call("get_roadmaps", {"roadmap_id": SCRATCH}))
        assert [one["plan_id"] for one in found[0]["items"]] == [None, None]
    finally:
        live.call("drop_plan", {"plan_id": SCRATCH})
        dropped = live.call("drop_roadmap", {"roadmap_id": SCRATCH})
    assert "with 2 items" in dropped
    assert first_json(live.call("get_roadmaps", {"roadmap_id": SCRATCH})) == []


def test_a_roadmap_item_needs_its_roadmap_and_its_plan(live: Live) -> None:
    """Each is named by value, so each is checked when the item is written."""
    failed, body = live.raw(
        "save_roadmap_item",
        {"roadmap_id": "no-such-roadmap", "item_id": "first", "title": "e2e"},
    )
    assert failed and 'No roadmap "no-such-roadmap"' in body
    live.call("save_roadmap", {"roadmap_id": SCRATCH, "title": "e2e"})
    try:
        failed, body = live.raw(
            "save_roadmap_item",
            {
                "roadmap_id": SCRATCH,
                "item_id": "first",
                "title": "e2e",
                "plan_id": "no-such-plan",
            },
        )
        assert failed and 'No plan "no-such-plan"' in body
        failed, body = live.raw(
            "save_roadmap_item", {"roadmap_id": SCRATCH, "item_id": "first"}
        )
        assert failed and '"title" is required' in body
    finally:
        live.call("drop_roadmap", {"roadmap_id": SCRATCH})


def test_a_node_that_does_not_exist_is_refused(live: Live) -> None:
    """And nothing is saved."""
    failed, body = live.raw(
        "save_memory",
        {
            "memory_id": SCRATCH,
            "title": "e2e",
            "text": "e2e",
            "nodes": ["no/such/node.ts"],
        },
    )
    assert failed
    assert "No such node" in body

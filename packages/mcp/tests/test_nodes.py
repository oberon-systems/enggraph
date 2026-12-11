"""Tests for what search_code_nodes finds, and in which order."""

from __future__ import annotations

from typing import Any

import pytest

from enggraph.mcp import nodes
from enggraph.mcp.deadline import DeadlineHit
from enggraph.mcp.errors import ToolError

Row = dict[str, Any]


def node(node_id: str, name: str, kind: str = "file", project: str = "alpha") -> Row:
    """Return a row as the statements return it."""
    return {
        "project": project,
        "project_type": "codebase",
        "id": node_id,
        "name": name,
        "type": kind,
        "file_path": node_id.split("::", maxsplit=1)[0],
        "summary": None,
        "summary_source": None,
    }


class Asked:
    """A database that answers each kind of statement from a list."""

    def __init__(self) -> None:
        """Start with one plain project and nothing in it."""
        self.about: list[Row] = [{"type": "codebase", "spans": False}]
        self.one: list[Row] = []
        self.several: list[Row] = []
        self.statements: list[tuple[str, list[Any]]] = []
        self.text: list[dict[str, Any]] = []
        self.routed: list[Row] = []
        self.paths: list[Row] = []

    def query(self, sql: str, params: list[Any] | None = None) -> list[Row]:
        """Keep the statement and answer it."""
        self.statements.append((sql, list(params or [])))
        if sql == nodes.ABOUT:
            return self.about
        if sql == nodes.ROUTED:
            return self.routed
        if sql == nodes.PATHS:
            return self.paths
        return list(self.several if sql == nodes.SEVERAL else self.one)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Asked:
    """Stand in for the database and for the text search."""
    stand_in = Asked()

    def searched(*args: object, **options: object) -> dict[str, Any]:
        stand_in.text.append({"args": args, **options})
        rows = [
            {**node("src/b.py", "b.py"), "rrf": 0.01, "snippet": "unread"},
            {**node("src/a.py", "a.py"), "rrf": 0.02, "snippet": "unread"},
        ]
        return {"rows": rows}

    def ranked(
        rows: list[Row], _query: str, limit: int, enabled: bool
    ) -> list[dict[str, Any]]:
        assert enabled
        rows = sorted(rows, key=lambda row: -row["rrf"])
        return [{"row": row, "score": row["rrf"]} for row in rows[:limit]]

    monkeypatch.setattr(nodes.db, "query", stand_in.query)
    monkeypatch.setattr(nodes, "hybrid_search", searched)
    monkeypatch.setattr(nodes, "rerank", ranked)
    return stand_in


@pytest.mark.parametrize(
    ("query", "wanted"),
    [
        ("RDS", "rds"),
        ("/rds/", "rds"),
        (" Load() ", "load"),
        ("ccu-collector", "ccu_collector"),
        ("infra/modules/", "infra/modules"),
        ("/", ""),
    ],
)
def test_the_query_is_compared_as_a_bare_name(query: str, wanted: str) -> None:
    """Case, the brackets of a function, outer slashes and - do not count."""
    assert nodes.whole_name(query) == wanted


@pytest.mark.parametrize(
    ("node_id", "name", "kind", "want"),
    [
        ("infra/rds/", "rds/", "directory", 0),
        ("infra/common/RDS.hcl", "RDS.hcl", "file", 0),
        ("src/db.py::rds()@L3", "rds()", "function", 0),
        ("src/rds.test.ts", "rds.test.ts", "file", 1),
        ("infra/main.tf::resource.db.rds", "resource.db.rds", "block", 1),
        ("infra/rds-proxy/", "rds-proxy/", "directory", 1),
        ("infra/rds/main.tf::aws_rds_cluster", "aws_rds_cluster", "block", 1),
        ("infra/rds/main.tf", "main.tf", "file", 2),
        ("infra/rds/main.tf::locals", "locals", "block", 2),
        ("charts/crds/", "crds/", "directory", 3),
        ("src/records.py", "records.py", "file", 3),
        ("src/RdsClient.ts", "RdsClient.ts", "file", 3),
    ],
)
def test_a_whole_match_is_told_from_a_part(
    node_id: str, name: str, kind: str, want: int
) -> None:
    """The name counts most, then a word of it, then one segment of the path."""
    assert nodes.grade(node(node_id, name, kind), "rds") == want


def test_a_separator_does_not_matter_to_the_grade() -> None:
    """The spelling with the other separator is the same whole name."""
    row = node("roles/web_gateway.yaml", "web_gateway.yaml")
    assert nodes.grade(row, nodes.whole_name("web-gateway")) == 0
    row = node("roles/web-gateway/main.yml", "main.yml")
    assert nodes.grade(row, nodes.whole_name("web_gateway")) == 2
    row = node("roles/web-gateway-proxy/", "web-gateway-proxy/", "directory")
    assert nodes.grade(row, nodes.whole_name("web_gateway")) == 1


def test_a_word_of_its_own_name_ranks_above_a_folder_it_sits_in() -> None:
    """k8s-tools/ comes before the keys of the files inside k8s/."""
    wanted = nodes.whole_name("k8s")
    inside = nodes.grade(node("k8s/cm_ingress.yml::kind", "kind", "key"), wanted)
    tools = nodes.grade(node("k8s-tools/", "k8s-tools/", "directory"), wanted)
    assert (tools, inside) == (1, 2)
    assert nodes.grade(node("k8s/", "k8s/", "directory"), wanted) == 0


def test_one_project_is_searched_without_the_scope(asked: Asked) -> None:
    """The pattern takes either separator, and the exact spelling ranks first."""
    asked.one = [node("roles/web-gateway/", "web-gateway/", "directory")]
    assert nodes.find_nodes("alpha", None, "web-gateway", 7) == asked.one
    (about, named), (sql, params) = asked.statements
    assert (about, named) == (nodes.ABOUT, ["alpha"])
    assert params == [
        "alpha",
        "%web_gateway%",
        7,
        "%web-gateway%",
        "web_gateway",
        "/web/gateway/",
    ]
    ranked = "(n.name ILIKE $4 OR n.id ILIKE $4) DESC"
    assert f"ORDER BY {nodes.PINNED_LAST}, {ranked}" in sql
    assert "length($5)" in sql
    assert sql.rstrip().endswith("LIMIT $3")
    assert "~" not in sql
    assert asked.text == []


def test_the_order_of_one_project_costs_only_what_the_query_needs() -> None:
    """No separator means no - to _; only ASCII is compared as bytes."""
    sql, params = nodes.one_project("worker")
    assert params == ["worker", "/worker/"]
    assert "ILIKE $4" not in sql
    assert "'-', '_')" not in sql
    assert 'COLLATE "C"' in sql
    sql, params = nodes.one_project("caf\u00e9_menu")
    assert params == ["caf\u00e9_menu", "/caf\u00e9/menu/"]
    assert "'-', '_')" in sql
    assert "COLLATE" not in sql
    sql, params = nodes.one_project("-")
    assert params == ["%-%", "_"]
    assert "THEN 1" not in sql
    sql, params = nodes.one_project("/")
    assert params == []
    assert "ORDER BY (n.type = 'locked_package'), n.id" in sql


def test_several_projects_keep_their_statement_and_order_its_rows(
    asked: Asked,
) -> None:
    """The rows are grouped by project, each project's whole matches first."""
    asked.several = [
        node("charts/crds/", "crds/", "directory", "beta"),
        node("charts/crds/", "crds/", "directory"),
        node("infra/rds/main.tf", "main.tf"),
        node("infra/rds/", "rds/", "directory"),
        node("lib/rds.py", "rds.py", project="beta"),
    ]
    found = nodes.find_nodes(None, "codebase", "rds", 5)
    assert [(row["project"], row["id"]) for row in found] == [
        ("alpha", "infra/rds/"),
        ("alpha", "infra/rds/main.tf"),
        ("alpha", "charts/crds/"),
        ("beta", "lib/rds.py"),
        ("beta", "charts/crds/"),
    ]
    assert asked.statements == [(nodes.SEVERAL, [None, "codebase", "%rds%", 5])]


def test_a_pin_comes_after_every_other_match(asked: Asked) -> None:
    """Whole or not, what a lock file pins never takes the place of code."""
    sql, _ = nodes.one_project("rustls")
    assert f"ORDER BY {nodes.PINNED_LAST}, CASE" in sql
    assert "ORDER BY f.pinned, f.id" in nodes.SEVERAL
    asked.several = [
        node("Cargo.lock::rustls@0.23.12", "rustls@0.23.12", "locked_package"),
        node("src/tls/rustls_config.rs", "rustls_config.rs"),
    ]
    found = nodes.find_nodes(None, "codebase", "rustls", 5)
    assert [row["id"] for row in found] == [
        "src/tls/rustls_config.rs",
        "Cargo.lock::rustls@0.23.12",
    ]


def test_an_organization_is_searched_as_its_members(asked: Asked) -> None:
    """Its own pattern is kept, and one member's rows carry no project."""
    asked.about = [{"type": "organization", "spans": True}]
    asked.several = [node("roles/a-b/", "a-b/", "directory")]
    found = nodes.find_nodes("acme", None, "a-b", 5)
    assert asked.statements[1] == (nodes.SEVERAL, ["acme", None, "%a-b%", 5])
    assert "project" not in found[0]
    assert found[0]["id"] == "roles/a-b/"


def test_an_unknown_project_is_refused(
    asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name that is not registered is named, not answered with nothing."""
    asked.about = []
    monkeypatch.setattr(nodes, "unknown_project", lambda name: ToolError(f"no {name}"))
    with pytest.raises(ToolError, match="no gamma"):
        nodes.find_nodes("gamma", None, "x", 5)


def test_several_words_no_name_holds_are_searched_as_text(asked: Asked) -> None:
    """The rows have the shape of a node, say why they came, and read no snippet."""
    found = nodes.find_nodes("alpha", None, "resolver cache", 5)
    assert [row["id"] for row in found] == ["src/a.py", "src/b.py"]
    assert found[0] == {
        "id": "src/a.py",
        "name": "a.py",
        "type": "file",
        "file_path": "src/a.py",
        "summary": None,
        "summary_source": None,
        "matched": "text",
    }
    (call,) = asked.text
    assert call["args"] == ("alpha", None, "resolver cache", 5)
    assert call["mode"] == "lexical"
    assert call["snippets"] is False


@pytest.mark.parametrize(
    ("project", "kind", "type_", "words", "searched"),
    [
        ("alpha", None, "codebase", "missing", False),
        ("alpha", None, "docs", "missing", True),
        (None, "docs", "codebase", "missing", True),
        (None, None, "docs", "missing", False),
        (None, None, "codebase", "missing words", True),
    ],
)
def test_one_word_without_a_match_is_searched_as_text_in_docs_only(
    asked: Asked,
    project: str | None,
    kind: str | None,
    type_: str,
    words: str,
    searched: bool,
) -> None:
    """Elsewhere an empty answer says that nothing bears the name."""
    asked.about = [{"type": type_, "spans": False}]
    found = nodes.find_nodes(project, kind, words, 5)
    assert bool(asked.text) is searched
    assert bool(found) is searched


def test_a_match_by_name_is_never_followed_by_a_text_search(asked: Asked) -> None:
    """A heading can hold several words, and it is what was asked for."""
    asked.one = [node("README.md::Two words", "Two words", "section")]
    assert nodes.find_nodes("alpha", None, "Two words", 5) == asked.one
    assert asked.text == []


def test_a_text_search_out_of_time_answers_with_nothing(
    asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That is what no match by name answers."""

    def late(*_: object, **__: object) -> dict[str, Any]:
        raise DeadlineHit("search")

    monkeypatch.setattr(nodes, "hybrid_search", late)
    assert nodes.find_nodes("alpha", None, "resolver cache", 5) == []


def test_a_path_finds_the_routes_served_there_after_the_names(asked: Asked) -> None:
    """Routes fill a short answer, each with the paths it is served at."""
    route = node("app/items.py::GET /items@L9", "GET /items", "route")
    asked.one = [node("api/items/", "items/", "directory")]
    asked.routed = [route, node("api/items/", "items/", "directory")]
    asked.paths = [
        {"node_id": route["id"], "method": "GET", "full_path": "/api/items"},
        {"node_id": route["id"], "method": "GET", "full_path": "/v1/api/items"},
        {"node_id": route["id"], "method": "GET", "full_path": "/items"},
    ]
    for one, mounted in zip(asked.paths, (True, True, False), strict=True):
        one["mounted"] = mounted
    found = nodes.find_nodes("alpha", None, "/api/items", 5)
    assert [row["id"] for row in found] == ["api/items/", route["id"]]
    assert "project" not in found[1]
    assert found[1]["paths"] == ["GET /api/items", "GET /v1/api/items"]
    assert found[1]["partial_paths"] == ["GET /items"]
    statements = [sql for sql, _ in asked.statements]
    assert statements[2:] == [nodes.ROUTED, nodes.PATHS]
    assert asked.statements[2][1] == ["alpha", None, "%/api/items%", 5]


def test_routes_are_not_looked_up_without_a_slash_or_room(asked: Asked) -> None:
    """A full answer, or a query naming no path, costs no route statement."""
    asked.one = [node("a.py", "a.py")]
    nodes.find_nodes("alpha", None, "items", 5)
    nodes.find_nodes("alpha", None, "/items", 1)
    assert nodes.ROUTED not in [sql for sql, _ in asked.statements]
    assert nodes.PATHS not in [sql for sql, _ in asked.statements]

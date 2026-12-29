"""What the second pass refuses to write, and what invalidates the first.

Neither needs a database: `link_file` decides which edges to attempt before
it sends anything, and the hash and revision it decides on are pure functions.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from enggraph.core import queue, trees
from enggraph.indexer import codegraph, indexer
from enggraph.indexer.indexer import (
    compute_hash,
    describe_values,
    legacy_hash,
    link_file,
    stored_current,
)
from enggraph.indexer.parsers import get_parser, registry, revision_for
from enggraph.indexer.parsers.ansible import AnsibleParser
from enggraph.indexer.parsers.languages import JsonParser, MarkdownParser

PATH = "docker-compose.yaml"
COMPOSE = """
services:
  web:
    image: nginx:1.27
"""
# What the old YAML parser left behind for the same file, before the compose
# parser took it over: a node named after the top level key.
STALE = [{"id": f"{PATH}::key.services", "name": "key.services", "type": "key"}]
CURRENT = [{"name": "service.web", "type": "service"}]


@pytest.fixture
def edges(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Collect the edges `link_file` sends, instead of sending them."""
    written: list[tuple[str, str, str]] = []

    def record(
        cursor: Any,  # noqa: ANN401
        project: str,
        source_id: str,
        target_id: str,
        relation_type: str,
        metadata: dict[str, object] | None = None,
    ) -> None:
        written.append((source_id, target_id, relation_type))

    monkeypatch.setattr(indexer, "insert_edge", record)
    monkeypatch.setattr(indexer, "ensure_external_node", lambda *args: None)
    return written


def run(entities: list[dict[str, str]]) -> int:
    """Link the compose file against the entity set it is handed."""
    return link_file(None, "demo", PATH, COMPOSE, set(), {}, entities)


def test_an_edge_from_an_undeclared_entity_is_dropped(
    edges: list[tuple[str, str, str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stale nodes must not make the run attempt an edge nothing can hold.

    The database would refuse the foreign key, and the refusal aborts the
    transaction - which costs the file every edge, not the one.
    """
    with caplog.at_level("WARNING"):
        count = run(STALE)
    assert count == 1
    assert edges == [(PATH, f"{PATH}::key.services", "contains")]
    assert "service.web" in caplog.text


def test_the_same_edge_is_written_once_the_entity_is_there(
    edges: list[tuple[str, str, str]],
) -> None:
    """With the node the current parser declares, the edge is written."""
    run(CURRENT)
    assert (f"{PATH}::service.web", "image:nginx:1.27", "uses_image") in edges


def test_the_hash_is_the_content_alone() -> None:
    """The parsers no longer move it: their revision is stored beside it."""
    assert compute_hash(COMPOSE) == hashlib.md5(COMPOSE.encode()).hexdigest()
    assert legacy_hash(COMPOSE) != compute_hash(COMPOSE)


def test_a_parser_revision_covers_what_that_parser_runs() -> None:
    """The Scala parser changing must not reparse a JSON file."""
    out: list[str] = []
    registry._fold(JsonParser.__module__, JsonParser.__name__, set(), out)
    folded = {one.split("\0", 1)[0].rsplit(".", 1)[1] for one in out}
    assert {"JsonParser", "CodeParser", "pair_key"} <= folded
    assert "ScalaParser" not in folded
    assert revision_for("a.json") != revision_for("b.scala")
    assert revision_for("a.unknown") == "none"


def test_the_yaml_revision_covers_what_reads_a_value() -> None:
    """A change to the value summaries reads every YAML file again."""
    out: list[str] = []
    registry._fold(AnsibleParser.__module__, AnsibleParser.__name__, set(), out)
    folded = {one.split("\0", 1)[0].rsplit(".", 1)[1] for one in out}
    assert {"YAMLParser", "key_values", "summarize_value", "is_secret_key"} <= folded


def test_only_a_key_that_is_a_node_is_described(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value whose key no entity names would be written to no node."""
    written: dict[str, list[Any]] = {}
    monkeypatch.setattr(
        indexer,
        "save_entity_summaries",
        lambda _cursor, _project, rows: written.setdefault("summaries", rows),
    )
    monkeypatch.setattr(
        indexer,
        "save_value_chunks",
        lambda _cursor, _project, rows, _kind: written.setdefault("chunks", rows),
    )
    path = "data/alpha.yaml"
    parser = get_parser(path)
    assert parser is not None
    entities = [{"name": "role", "type": "key"}]
    describe_values(None, "alpha", path, entities, parser, "role: web\nport: 80\n")
    assert written["summaries"] == [(f"{path}::role", "web")]
    assert written["chunks"] == [(f"{path}::role", ((1, 1, "role web"),))]


def test_the_markdown_revision_covers_what_reads_a_section() -> None:
    """A change to the section summaries reads every Markdown file again."""
    out: list[str] = []
    registry._fold(MarkdownParser.__module__, MarkdownParser.__name__, set(), out)
    folded = {one.split("\0", 1)[0].rsplit(".", 1)[1] for one in out}
    assert {"section_values", "summarize_section", "section_pieces"} <= folded


def test_a_heading_is_described_by_its_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its words go to chunks of kind section, its summary onto the node."""
    written: dict[str, Any] = {}
    monkeypatch.setattr(
        indexer,
        "save_entity_summaries",
        lambda _cursor, _project, rows: written.setdefault("summaries", rows),
    )
    monkeypatch.setattr(
        indexer,
        "save_value_chunks",
        lambda _cursor, _project, rows, kind: written.update(chunks=rows, kind=kind),
    )
    path = "docs/alpha.md"
    parser = get_parser(path)
    assert parser is not None
    entities = [{"name": "Install", "type": "heading"}]
    content = "## Install\n\nRun make install.\n"
    describe_values(None, "alpha", path, entities, parser, content)
    assert written["summaries"] == [(f"{path}::Install", "Run make install.")]
    assert written["kind"] == "section"
    assert written["chunks"] == [
        (f"{path}::Install", ((1, 3, "Install\n## Install\n\nRun make install."),))
    ]


def test_the_link_revision_covers_every_resolver() -> None:
    """A fix to any resolver marks the code files it linked as read the old way."""
    out: list[str] = []
    registry._fold(codegraph.__name__, "link_files", set(), out)
    folded = {one.split("\0", 1)[0] for one in out}
    resolvers = {
        f"{codegraph.__name__}.{name}"
        for name in (
            "RustResolver",
            "JvmResolver",
            "CSharpResolver",
            "RubyResolver",
            "CResolver",
            "CppResolver",
            "SymbolTable",
        )
    }
    assert resolvers <= folded
    assert "enggraph.indexer.resolution.resolve_import" in folded
    assert codegraph.link_revision() == registry.fingerprint(
        codegraph.__name__, "link_files"
    )


def link_run(
    monkeypatch: pytest.MonkeyPatch, stored: str | None, fails: bool = False
) -> tuple[set[str] | None, list[str]]:
    """Run the code pass over two unchanged files; return what it linked and stored."""
    files = ["a.py", "b.py"]
    linked: list[set[str]] = []
    written: list[str] = []

    def link(*args: Any) -> tuple[int, int]:  # noqa: ANN401
        if fails:
            raise RuntimeError("link failed")
        linked.append(set(args[3]))
        return 0, 0

    monkeypatch.setattr(indexer, "indexed_paths", lambda *_: files)
    monkeypatch.setattr(indexer, "get_link_revision", lambda *_: stored)
    monkeypatch.setattr(indexer, "stored_current", lambda *_: (True, "hash"))
    monkeypatch.setattr(indexer, "link_files", link)
    monkeypatch.setattr(
        indexer, "set_link_revision", lambda *args: written.append(args[2])
    )
    tree = MagicMock()
    tree.read.return_value = ("x = 1\n", "")
    indexer.index_own_code(MagicMock(), "alpha", tree, files, files, {})
    return (linked[0] if linked else None), written


def test_a_project_never_linked_links_every_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first link failed, or none ran."""
    linked, written = link_run(monkeypatch, None)
    assert linked == {"a.py", "b.py"}
    assert written == [codegraph.link_revision()]


@pytest.mark.parametrize("stored", ["0123456789abcdef", codegraph.link_revision()])
def test_newer_linking_code_links_nothing_by_itself(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A release that fixed a resolver relinked every file of every project."""
    assert link_run(monkeypatch, stored) == (set(), [])


def test_a_failed_link_keeps_the_old_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next run tries again rather than taking the stale edges for current."""
    _, written = link_run(monkeypatch, None, fails=True)
    assert written == []


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand in for the stored hash and record what is adopted."""
    state: dict[str, Any] = {"row": None, "adopted": []}
    monkeypatch.setattr(
        indexer, "get_file_hash", lambda cursor, project, path: state["row"]
    )
    monkeypatch.setattr(
        indexer,
        "adopt_legacy_hash",
        lambda *args: state["adopted"].append(args[2:]),
    )
    return state


def test_a_file_never_stored_is_read(stored: dict[str, Any]) -> None:
    """Nothing stored is nothing current."""
    assert stored_current(None, "alpha", PATH, COMPOSE, "r1") == (
        False,
        compute_hash(COMPOSE),
    )


def test_a_file_is_current_while_its_text_is(stored: dict[str, Any]) -> None:
    """A newer parser reads nothing by itself: a release re-indexed every tree."""
    stored["row"] = (compute_hash(COMPOSE), "r1")
    assert stored_current(None, "alpha", PATH, COMPOSE, "r1")[0] is True
    assert stored_current(None, "alpha", PATH, COMPOSE, "r2")[0] is True
    assert stored_current(None, "alpha", PATH, COMPOSE + "x", "r1")[0] is False


def test_a_hash_stored_the_old_way_is_adopted_not_read_again(
    stored: dict[str, Any],
) -> None:
    """Moving to per-parser revisions must not reparse every tree once more."""
    stored["row"] = (legacy_hash(COMPOSE), None)
    assert stored_current(None, "alpha", PATH, COMPOSE, "r1")[0] is True
    assert stored["adopted"] == [
        (PATH, legacy_hash(COMPOSE), compute_hash(COMPOSE), "r1")
    ]
    stored["row"] = ("0" * 32, None)
    assert stored_current(None, "alpha", PATH, COMPOSE, "r1")[0] is False


class AgentTree:
    """A tree served by an agent that answers, then stops answering halfway."""

    project = "alpha"
    where = "export alpha of agent agent-1"

    def __init__(self, online: bool) -> None:
        """Say whether the agent is there at the start."""
        self.online = online

    def available(self) -> bool:
        """Say what `RemoteTree.available` would."""
        return self.online

    def walk(
        self,
        top: str = "",
        keep_dir: object = None,
        keep_file: object = None,
        enter: object = None,
    ) -> Iterator[str]:
        """Yield one file and lose the socket."""
        yield "a.py"
        raise trees.TreeUnavailable("the agent left")


def _no_pruning(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object) -> int:
        raise AssertionError("a graph was pruned off an unavailable tree")

    monkeypatch.setattr(indexer, "prune_missing_files", refuse)
    monkeypatch.setattr(indexer, "prune_orphans", refuse)


def test_an_agent_offline_stops_a_run_before_anything_is_touched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As an unavailable tree does: no connection is even opened."""
    _no_pruning(monkeypatch)
    monkeypatch.setattr(indexer.trees, "of", lambda project: AgentTree(False))

    def refuse() -> None:
        raise AssertionError("the database was opened")

    monkeypatch.setattr(indexer, "get_db_connection", refuse)
    with pytest.raises(RuntimeError, match="cannot be read"):
        indexer.scan_and_build_graph("alpha", "/srv/alpha")


def test_an_agent_lost_during_the_walk_stops_the_run_and_prunes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A walk cut short must not read as files deleted."""
    _no_pruning(monkeypatch)
    monkeypatch.setattr(indexer.trees, "of", lambda project: AgentTree(True))
    monkeypatch.setattr(indexer, "get_db_connection", MagicMock)
    monkeypatch.setattr(indexer, "ensure_project", lambda *_: None)
    monkeypatch.setattr(indexer, "resolve", lambda *_: MagicMock(ignore=None))
    with pytest.raises(trees.TreeUnavailable):
        indexer.scan_and_build_graph("alpha", "/srv/alpha")


def links_run(
    monkeypatch: pytest.MonkeyPatch,
    stored: str | None,
    moved: bool,
    fails: bool = False,
) -> tuple[bool, list[str]]:
    """Run the project links step; return whether it recorded and what it stored."""
    written: list[str] = []

    def record(*_: Any) -> tuple[int, int]:  # noqa: ANN401
        if fails:
            raise RuntimeError("record failed")
        return 1, 1

    monkeypatch.setattr(indexer, "get_project_link_revision", lambda *_: stored)
    monkeypatch.setattr(indexer, "record_project_links", record)
    monkeypatch.setattr(indexer, "count_project_links", lambda *_: (0, 0))
    monkeypatch.setattr(
        indexer, "set_project_link_revision", lambda *args: written.append(args[2])
    )
    recorded = indexer.refresh_project_links(
        MagicMock(), MagicMock(), "alpha", MagicMock(), ["a.yaml"], moved
    )
    return recorded, written


def test_an_unchanged_tree_never_recorded_records_its_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first record failed, or none ran."""
    recorded, written = links_run(monkeypatch, None, moved=False)
    assert recorded
    assert written == [indexer.project_links_revision()]


@pytest.mark.parametrize("stored", ["0123456789abcdef", "current"])
def test_an_unchanged_tree_keeps_its_links_whatever_code_wrote_them(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """The run where nothing moved stays cheap, after a release too."""
    assert links_run(monkeypatch, stored, moved=False) == (False, [])


def test_a_file_is_outdated_by_its_parser_or_by_what_links_it() -> None:
    """What was stored before linking counted goes by its project's revision."""
    now = codegraph.link_revision()
    code, plain = "src/a.py", "compose.yaml"
    assert not codegraph.outdated(code, codegraph.file_revision(code), "older")
    assert not codegraph.outdated(code, revision_for(code), now)
    assert codegraph.outdated(code, revision_for(code), "older")
    assert codegraph.outdated(code, "0123456789abcdef", now)
    assert not codegraph.outdated(plain, revision_for(plain), "older")
    assert codegraph.outdated(plain, "0123456789abcdef", now)
    assert not codegraph.outdated(plain, None, now)


def test_a_moved_tree_records_its_links_whatever_the_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the tree provides may have changed with its files."""
    recorded, _ = links_run(monkeypatch, indexer.project_links_revision(), moved=True)
    assert recorded


def test_a_failed_record_keeps_the_old_links_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next run tries again rather than taking stale links for current."""
    recorded, written = links_run(monkeypatch, None, moved=False, fails=True)
    assert (recorded, written) == (False, [])


def test_the_links_revision_covers_the_readers_and_the_zones() -> None:
    """Networks, host names and the zone list all move it."""
    out: list[str] = []
    registry._fold(indexer.__name__, "record_project_links", set(), out)
    folded = {one.split("\0", 1)[0] for one in out}
    assert "enggraph.core.identifiers.is_fqdn" in folded
    assert any(one.startswith("enggraph.indexer.networklinks") for one in folded)
    assert any(one.startswith("enggraph.indexer.projectlinks") for one in folded)


def test_the_removed_producer_is_cleared_once_per_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its delete reads every node and edge of a project, so it runs once."""
    cleared: list[str] = []
    monkeypatch.setattr(
        indexer,
        "clear_producer_artifacts",
        lambda _cursor, project, _source: cleared.append(project),
    )
    conn = MagicMock()
    assert indexer.clear_legacy_producer(conn, "alpha") is True
    assert indexer.clear_legacy_producer(conn, "alpha") is False
    assert indexer.clear_legacy_producer(conn, "beta") is True
    queue.forget_project("alpha")
    assert indexer.clear_legacy_producer(conn, "alpha") is True
    assert cleared == ["alpha", "beta", "alpha"]

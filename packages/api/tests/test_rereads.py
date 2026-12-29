"""Files an older parser read: who is told, what is queued, how it is read."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from enggraph.api import indexjobs, rereads
from enggraph.core import queue, trees
from enggraph.indexer import codegraph, indexer
from enggraph.indexer.parsers import revision_for

OLD = "0123456789abcdef"


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stand in for a served project with one old and one current file."""
    tree = MagicMock()
    tree.available.return_value = True
    monkeypatch.setattr(trees, "of", lambda name: tree)
    monkeypatch.setattr(rereads, "get_db_connection", MagicMock)
    monkeypatch.setattr(
        rereads,
        "parsed_revisions",
        lambda *_: {"a.yaml": OLD, "b.yaml": revision_for("b.yaml"), "Dockerfile": OLD},
    )
    monkeypatch.setattr(rereads, "get_link_revision", lambda *_: "older")
    monkeypatch.setattr(rereads.features, "resolve", lambda *_: MagicMock(enabled=True))
    monkeypatch.setattr(rereads.schedule, "resolve", lambda *_: MagicMock(mode="auto"))
    monkeypatch.setattr("enggraph.indexer.discovery.parse_name", lambda _, path: path)
    return tree


@pytest.mark.usefixtures("project")
def test_an_old_file_is_named_and_queued_once() -> None:
    """The current one is neither."""
    wanted = {"alpha": {"files": ["Dockerfile", "a.yaml"], "queued": True}}
    assert rereads.check({"alpha": ["a.yaml", "b.yaml", "Dockerfile"]}) == wanted
    assert rereads.check({"alpha": ["a.yaml"]}) == wanted
    waiting = set(queue.client().smembers(rereads.asked_key("alpha")))
    assert waiting == {"a.yaml", "Dockerfile"}


def test_a_tree_not_served_leaves_out_what_only_it_can_tell(
    project: MagicMock,
) -> None:
    """A script without an extension is read as what its first line says."""
    project.available.return_value = False
    assert rereads.outdated(MagicMock(), "alpha", ["a.yaml"]) == ["a.yaml"]


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("off", ["feature", "schedule"])
def test_a_project_not_to_be_indexed_is_only_told(
    monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    """Off is off, whoever asks."""
    if off == "feature":
        settled = MagicMock(enabled=False)
        monkeypatch.setattr(rereads.features, "resolve", lambda *_: settled)
    else:
        settled = MagicMock(mode="off")
        monkeypatch.setattr(rereads.schedule, "resolve", lambda *_: settled)
    assert rereads.check({"alpha": ["a.yaml"]})["alpha"]["queued"] is False
    assert not queue.client().exists(rereads.asked_key("alpha"))


@pytest.mark.usefixtures("project")
def test_the_loop_reads_what_is_asked_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock of the project is let go, and an empty queue ends it."""
    read: list[tuple[str, list[str]]] = []

    def reread(name: str, paths: list[str]) -> list[str]:
        read.append((name, paths))
        return paths

    monkeypatch.setattr(indexer, "reread_files", reread)
    rereads.check({"alpha": ["a.yaml"]})
    loop = rereads.RereadLoop()
    loop.tick()
    loop.tick()
    loop.tick()
    assert read == [("alpha", ["Dockerfile", "a.yaml"])]
    assert not queue.client().exists(indexjobs.lock_key("alpha"))
    assert not queue.client().exists(queue.key("index", "asked"))


@pytest.mark.usefixtures("project")
def test_files_wait_while_the_project_is_being_indexed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two writers of one graph would undo each other."""
    monkeypatch.setattr(indexer, "reread_files", MagicMock(side_effect=AssertionError))
    rereads.check({"alpha": ["a.yaml"]})
    queue.client().set(indexjobs.lock_key("alpha"), 7)
    rereads.RereadLoop().tick()
    assert queue.client().scard(rereads.asked_key("alpha")) == 2
    assert queue.client().get(indexjobs.lock_key("alpha")) == "7"


def test_the_code_revision_moves_with_the_code_linking_it() -> None:
    """A native file is linked by its own parser's relations."""
    assert codegraph.file_revision("a.py") != revision_for("a.py")
    assert codegraph.file_revision("a.yaml") == revision_for("a.yaml")

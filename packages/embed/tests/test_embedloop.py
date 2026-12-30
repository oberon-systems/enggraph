"""When the embedding loop enqueues, and which projects a dead server stops."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from enggraph.embed import embedloop
from enggraph.embed.chunks import Chunk
from enggraph.embed.embedloop import EmbedLoop, Target, embed_text

TARGET = Target("http://gpu:8085", "", 8, 1500, 5)


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> EmbedLoop:
    """Build a loop whose database, switches and drain are stood in for."""
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    monkeypatch.setattr(embedloop, "get_db_connection", lambda: conn)
    pace = MagicMock(tick_seconds=10, budget_seconds=60)
    monkeypatch.setattr(embedloop.features, "resolve", lambda *args: pace)
    running = EmbedLoop()
    running._forgot = time.monotonic()
    monkeypatch.setattr(running, "_drain", lambda conn, enabled: None)
    alive = MagicMock()
    alive.available.return_value = True
    monkeypatch.setattr(running, "embedder_for", lambda url, key: alive)
    return running


def test_a_project_whose_server_is_down_is_not_queued(
    loop: EmbedLoop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What it owes stays in the table until something can take it."""
    asked: list[set[str]] = []
    dead = MagicMock()
    dead.available.return_value = False
    monkeypatch.setattr(loop, "embedder_for", lambda url, key: dead)
    monkeypatch.setattr(loop, "_enabled", lambda cursor: {"beta": TARGET})
    monkeypatch.setattr(
        loop, "_enqueue", lambda conn, projects: asked.append(set(projects))
    )
    loop._forgot = 0.0
    assert loop.tick() is False
    assert asked == []


def test_a_project_that_cannot_be_queued_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And is left alone for a while rather than asked on every tick."""
    asked: list[str] = []

    def enqueue(cursor: object, project: str, model: str, chunk_chars: int) -> int:
        asked.append(project)
        if project == "alpha":
            raise RuntimeError("enqueue failed")
        return 1

    monkeypatch.setattr(embedloop.embedjobs, "fill_owed", lambda *_: False)
    monkeypatch.setattr(embedloop.embedjobs, "enqueue_owed", enqueue)
    conn = MagicMock()
    loop = EmbedLoop()
    projects = {"alpha": TARGET, "beta": TARGET}
    loop._enqueue(conn, projects)
    loop._enqueue(conn, projects)
    assert asked == ["alpha", "beta", "beta"]
    conn.rollback.assert_called_once()


def test_a_dead_server_leaves_the_drain_and_the_other_carries_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One server going away must not stall projects pointed elsewhere."""
    loop = EmbedLoop()
    dead = MagicMock(available=MagicMock(return_value=False))
    alive = MagicMock(available=MagicMock(return_value=True))
    monkeypatch.setattr(
        loop,
        "embedder_for",
        lambda url, key: dead if url == "http://dead:8085" else alive,
    )
    claims = {
        "beta": [
            [{"id": 1, "file_path": "a.py"}],
            [{"id": 2, "file_path": "b.py"}],
            [],
        ]
    }

    def claim(projects: list[str], limit: int, lease: int) -> list:
        assert projects == ["beta"], "the dead project's files were claimed"
        return claims["beta"].pop(0)

    monkeypatch.setattr(embedloop.embedjobs, "claim", claim)
    embedded: list[int] = []
    monkeypatch.setattr(
        loop,
        "embed_file",
        lambda conn, embedder, task, target: embedded.append(task["id"]) or True,
    )
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    loop._drain(
        conn,
        {
            "theta": Target("http://dead:8085", "", 8, 1500, 5),
            "beta": TARGET,
        },
    )
    assert embedded == [1, 2]


def test_summaries_are_embedded_while_files_are_still_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long file queue must not hold every summary back until it drains."""
    loop = EmbedLoop()
    alive = MagicMock(available=MagicMock(return_value=True))
    monkeypatch.setattr(loop, "embedder_for", lambda url, key: alive)
    claims = [[{"id": 1, "file_path": "a.py"}], [{"id": 2, "file_path": "b.py"}], []]
    monkeypatch.setattr(embedloop.embedjobs, "claim", lambda *_: claims.pop(0))
    events: list[str] = []
    monkeypatch.setattr(
        loop,
        "embed_file",
        lambda conn, embedder, task, target: events.append(task["file_path"]) or True,
    )
    owed = [2, 1, 0]

    def summaries(conn: object, embedder: object, project: str, batch: int) -> int:
        events.append("summaries")
        return owed.pop(0) if owed else 0

    monkeypatch.setattr(loop, "embed_summaries", summaries)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    loop._drain(conn, {"beta": TARGET})
    assert events == ["a.py", "summaries", "b.py", "summaries", "summaries"]


def test_the_model_reads_the_path_and_entity_before_the_code() -> None:
    """An uncommented body is embedded with the words that name it."""
    piece = Chunk(0, 3, 5, "return x", entity="compute()")
    assert embed_text("src/a.py", piece) == "src/a.py\ncompute()\nreturn x"
    bare = Chunk(0, 1, 1, "x = 1")
    assert embed_text("src/a.py", bare) == "src/a.py\nx = 1"


def test_summaries_a_server_refuses_are_postponed_not_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch it will never take must not hold back the ones after it."""
    loop = EmbedLoop()
    loop._owed["alpha"] = [("a.py::run@L3", "Runs.", 3, "a.py")]
    embedder = MagicMock()
    embedder.embed.side_effect = embedloop.EmbedRejected("too long")
    postponed: list[list[str]] = []
    monkeypatch.setattr(
        embedloop.owedwork,
        "postpone",
        lambda cursor, project, queue, items, seconds: postponed.append(items),
    )
    assert loop.embed_summaries(MagicMock(), embedder, "alpha", 8) == 1
    assert postponed == [["a.py::run@L3", "a.py"]]


def test_a_lock_file_is_finished_unread_and_without_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its pins are nodes; its text would only crowd vector search."""
    read = MagicMock()
    monkeypatch.setattr(embedloop.trees, "of", read)
    monkeypatch.setattr(embedloop, "entity_starts", lambda *args: [])
    monkeypatch.setattr(embedloop, "existing_nodes", lambda *args: {"known"})
    finished: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        embedloop.embedjobs,
        "finish",
        lambda task, empty=False: finished.append((task["file_path"], empty)),
    )
    loop = EmbedLoop()
    stored: list[list[object]] = []
    monkeypatch.setattr(
        loop,
        "_store",
        lambda conn, task, node_id, rows, chars: stored.append(rows) or 0,
    )
    embedder = MagicMock()
    task = {"project": "alpha", "file_path": "crates/Cargo.lock"}
    assert loop.embed_file(MagicMock(), embedder, task, TARGET)
    read.assert_not_called()
    embedder.assert_not_called()
    assert stored == [[]]
    assert finished == [("crates/Cargo.lock", True)]


def test_a_paused_project_is_left_out_of_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One big project is held back while the others go on."""
    projects = [("alpha", "/a"), ("beta", "/b")]
    monkeypatch.setattr(embedloop, "list_readable_projects", lambda cursor: projects)
    monkeypatch.setattr(embedloop.trees, "of", lambda project: MagicMock())
    monkeypatch.setattr(
        embedloop.features,
        "resolve",
        lambda cursor, project, feature: embedloop.features.Feature(
            name=feature,
            allowed=True,
            enabled=True,
            server_url="http://gpu:8085",
            origins={},
            paused=project == "alpha",
        ),
    )
    assert set(EmbedLoop()._enabled(MagicMock())) == {"beta"}


def test_a_file_the_index_dropped_leaves_the_queue_unembedded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thousands of excluded files must not be sent to the model first."""
    monkeypatch.setattr(embedloop, "existing_nodes", lambda *args: set())
    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(
        embedloop.embedjobs, "drop_task", lambda _, *args: dropped.append(args)
    )
    read, embedder = MagicMock(), MagicMock()
    monkeypatch.setattr(embedloop.trees, "of", read)
    task = {"project": "alpha", "file_path": "src/gone.json"}
    assert EmbedLoop().embed_file(MagicMock(), embedder, task, TARGET)
    read.assert_not_called()
    embedder.embed.assert_not_called()
    assert dropped == [("alpha", "src/gone.json")]


def test_a_file_whose_agent_went_away_goes_back_unattempted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restarted agent must not spend the attempts of what was claimed."""
    monkeypatch.setattr(embedloop, "existing_nodes", lambda *args: {"known"})
    gone = MagicMock()
    gone.read.side_effect = embedloop.trees.TreeUnavailable("no agent")
    monkeypatch.setattr(embedloop.trees, "of", lambda project: gone)
    released: list[dict] = []
    monkeypatch.setattr(embedloop.embedjobs, "release", released.append)
    embedder = MagicMock()
    task = {"project": "alpha", "file_path": "src/a.py"}
    assert not EmbedLoop().embed_file(MagicMock(), embedder, task, TARGET)
    assert released == [task]
    embedder.embed.assert_not_called()

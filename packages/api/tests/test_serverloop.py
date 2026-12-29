"""What the dashboard is told of a model server no queue is dialling."""

from __future__ import annotations

import email.message
import urllib.error
from unittest.mock import MagicMock

import pytest

from enggraph.api import serverloop
from enggraph.core import serverstate
from enggraph.core.config import FEATURE_EMBEDDING
from enggraph.core.dial import Unreachable

URL = "http://alpha.example.com:8085"


@pytest.fixture
def dial(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Answer the probe instead of a server, the one server there is."""
    serverstate.clear()
    asked = MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(serverloop, "request_json", asked)
    monkeypatch.setattr(serverloop, "servers", lambda: {(FEATURE_EMBEDDING, URL)})
    return asked


def state() -> str:
    """Return what the dashboard reads."""
    return str(serverstate.read(FEATURE_EMBEDDING, URL)["state"])


def test_a_server_gone_while_the_queues_rest_is_noticed(dial: MagicMock) -> None:
    """The last answer is hours old on a paused queue."""
    serverstate.record(FEATURE_EMBEDDING, URL)
    loop = serverloop.ServerLoop()
    loop.tick()
    dial.assert_not_called()
    loop._every = 0
    dial.side_effect = Unreachable("no connection")
    loop.tick()
    assert state() == serverstate.DOWN
    dial.side_effect = None
    loop.tick()
    assert state() == serverstate.OK


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("read"),
        urllib.error.HTTPError(URL, 503, "loading", email.message.Message(), None),
    ],
)
def test_a_busy_server_is_there(dial: MagicMock, error: Exception) -> None:
    """It took the connection, so the queue may dial it."""
    dial.side_effect = error
    serverloop.probe(FEATURE_EMBEDDING, URL)
    assert state() == serverstate.OK


def test_a_refused_key_is_not_forgiven_by_being_there(dial: MagicMock) -> None:
    """Only the queue's own request can tell that the key is right again."""
    serverstate.record(FEATURE_EMBEDDING, URL, "refused the token (401)")
    serverloop.probe(FEATURE_EMBEDDING, URL)
    assert state() == serverstate.DOWN

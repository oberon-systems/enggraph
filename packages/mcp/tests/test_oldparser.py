"""The note an answer carries when an older parser read what it is built from."""

from __future__ import annotations

import json
from typing import Any

import pytest

from enggraph.mcp import handlers, oldparser, worker


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, list[str]]]:
    """Answer for the worker API: `a.py` of alpha is old."""
    calls: list[dict[str, list[str]]] = []

    def outdated(files: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
        calls.append(files)
        return (
            {"alpha": {"files": ["a.py"], "queued": True}}
            if "a.py" in files.get("alpha", [])
            else {}
        )

    monkeypatch.setattr(worker, "worker_configured", lambda: True)
    monkeypatch.setattr(worker, "outdated_files", outdated)
    return calls


def test_an_answer_names_the_old_files_beside_what_it_said(
    asked: list[dict[str, list[str]]],
) -> None:
    """The answer itself is left as it was."""
    answer = handlers.json_result(
        {
            "matches": [{"id": "a.py::run@L3", "file_path": "a.py"}, {"id": "src/"}],
            "others": [{"project": "beta", "id": "b.py"}],
        }
    )
    marked = oldparser.mark(answer, "alpha")
    assert asked == [{"alpha": ["a.py"], "beta": ["b.py"]}]
    assert marked["content"][0] == answer["content"][0]
    [note] = json.loads(marked["content"][1]["text"])["old_parser"]
    assert (note["project"], note["files"]) == ("alpha", ["a.py"])
    assert "queued to be read again" in note["note"]


def test_a_current_answer_is_left_alone(
    asked: list[dict[str, list[str]]],
) -> None:
    """No note where there is nothing to say."""
    answer = handlers.json_result([{"id": "c.py"}])
    assert oldparser.mark(answer, "alpha") is answer
    assert asked == [{"alpha": ["c.py"]}]


def test_a_worker_that_does_not_answer_costs_only_the_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer is still the answer."""

    def refuse(files: dict[str, list[str]]) -> dict[str, dict[str, Any]]:
        raise OSError("connection refused")

    monkeypatch.setattr(worker, "worker_configured", lambda: True)
    monkeypatch.setattr(worker, "outdated_files", refuse)
    answer = handlers.json_result([{"id": "a.py"}])
    assert oldparser.mark(answer, "alpha") is answer


def test_no_more_than_the_limit_is_asked_about() -> None:
    """Over every project together."""
    found = {name: {f"{at}.py" for at in range(150)} for name in ("alpha", "beta")}
    files = oldparser.asked(found)
    assert sum(map(len, files.values())) == oldparser.MAX_FILES

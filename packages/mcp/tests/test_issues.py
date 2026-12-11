"""get_issues: the filters it takes and the weight of a listing row."""

from __future__ import annotations

import json
from typing import Any

import pytest

from enggraph.mcp import handlers
from enggraph.mcp.errors import ToolError

ISSUE = {
    "id": "alpha/login-loses-session",
    "title": "Login loses the session",
    "summary": "Login loses the session",
    "detail": "Steps to reproduce",
    "about": "alpha",
    "kind": "bug",
    "severity": "high",
    "priority": "urgent",
    "status": "open",
    "commit": None,
    "plan_id": "login-fix",
    "resolution": None,
    "opened_at": "2026-12-01T00:00:00Z",
    "closed_at": None,
    "updated_at": "2026-12-01T00:00:00Z",
}


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[Any]]]:
    """Answer the issue select with one row, and every other read with nothing."""
    calls: list[tuple[str, list[Any]]] = []

    def query(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        calls.append((sql, list(params or [])))
        return [dict(ISSUE)] if "type = 'issue'" in sql else []

    monkeypatch.setattr(handlers.db, "query", query)
    return calls


def answer(result: Any) -> Any:  # noqa: ANN401
    """Parse the JSON a tool answered with."""
    return json.loads(result["content"][0]["text"])


def issue_select(calls: list[tuple[str, list[Any]]]) -> tuple[str, list[Any]]:
    """Return the statement that read the issues."""
    return next(call for call in calls if "type = 'issue'" in call[0])


def test_severity_and_priority_narrow_the_listing(
    sent: list[tuple[str, list[Any]]],
) -> None:
    """Each is matched on its own metadata key."""
    handlers.get_issues({"about": "*", "severity": "high", "priority": "urgent"}, None)
    sql, params = issue_select(sent)
    assert "metadata ->> 'severity' = $8" in sql
    assert "metadata ->> 'priority' = $9" in sql
    assert params[7:9] == ["high", "urgent"]

    sent.clear()
    handlers.get_issues({"about": "*"}, None)
    assert issue_select(sent)[1][7:9] == [None, None]


@pytest.mark.parametrize(
    ("key", "value"), [("severity", "urgent"), ("priority", "critical")]
)
def test_a_severity_or_priority_outside_its_vocabulary_is_refused(
    sent: list[tuple[str, list[Any]]], key: str, value: str
) -> None:
    """The same words save_issue takes, and nothing is read."""
    with pytest.raises(ToolError, match=f'"{key}" must be one of'):
        handlers.get_issues({"about": "*", key: value}, None)
    assert sent == []


def test_a_listing_row_names_its_plan_and_leaves_the_rest_out(
    sent: list[tuple[str, list[Any]]],
) -> None:
    """No detail, no nodes, no plan object, and no read to fill them."""
    (row,) = answer(handlers.get_issues({"about": "*"}, None))
    assert row["plan_id"] == "login-fix"
    assert {"detail", "nodes", "plan"}.isdisjoint(row)
    assert len(sent) == 1


def test_one_issue_is_read_in_full(sent: list[tuple[str, list[Any]]]) -> None:
    """Its detail, the nodes it is about and its plan come back."""
    (row,) = answer(
        handlers.get_issues({"issue_id": "alpha/login-loses-session"}, "alpha")
    )
    assert row["detail"] == "Steps to reproduce"
    assert row["nodes"] == []
    assert "plan" in row

"""An id no record has is read as an alias, or answered in words."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from enggraph.mcp import handlers

ISSUE = {"id": "alpha/alpha-login-loses-session", "title": "Login", "plan_id": None}
PLAN = {"id": "alpha-retry-queue", "title": "Retry queue"}
PROMPT = {"id": "prompt-retry-queue", "plan_id": "alpha-retry-queue"}


class Store:
    """Answer the reads of one record kind from a fixed set of ids."""

    def __init__(self, row: dict[str, Any], aliases: list[str]) -> None:
        """Hold the one row a full read finds, and what an alias lookup finds."""
        self.row = row
        self.aliases = aliases
        self.lookups: list[list[Any]] = []

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        """Serve the alias lookup, then a full read of the id it resolved to."""
        params = list(params or [])
        if sql.lstrip().startswith("SELECT id FROM"):
            self.lookups.append(params)
            return [{"id": one} for one in self.aliases]
        if "type = 'issue'" in sql:
            hit = params[1] == [self.row.get("id")]
        elif "FROM prompts" in sql and "plan_id = $3" in sql:
            hit = params[3] == self.row.get("id") and params[2] in (None, PLAN["id"])
        elif "metadata ->> 'about' AS project" in sql:
            hit = params[5] == self.row.get("id")
        else:
            return []
        return [dict(self.row)] if hit else []


def answer(result: Any) -> Any:  # noqa: ANN401
    """Parse the JSON a tool answered with."""
    return json.loads(result["content"][0]["text"])


def words(result: Any) -> str:  # noqa: ANN401
    """Return the text a tool answered with."""
    return result["content"][0]["text"]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    """Stand a store in for the database; each test sets what it holds."""
    held = Store({}, [])
    monkeypatch.setattr(handlers.db, "query", held.query)
    return held


def hold(store: Store, row: dict[str, Any], aliases: list[str]) -> None:
    """Fill the store with one record and the ids an alias lookup finds."""
    store.row = row
    store.aliases = aliases


def test_an_issue_is_found_by_the_end_of_its_slug(store: Store) -> None:
    """The lookup matches the slug's end and the title, in the read's scope."""
    hold(store, ISSUE, [ISSUE["id"]])
    (row,) = answer(handlers.get_issues({"issue_id": "login-loses-session"}, "alpha"))
    assert row["id"] == ISSUE["id"]
    assert row["resolved_from"] == "login-loses-session"
    (lookup,) = store.lookups
    assert lookup[2] == ["alpha/login-loses-session", "_global/login-loses-session"]
    assert lookup[3] == "login-loses-session"


def test_a_plan_is_found_by_its_short_name(store: Store) -> None:
    """A project prefix the caller left out is no miss."""
    hold(store, PLAN, [PLAN["id"]])
    (row,) = answer(handlers.get_plans({"plan_id": "retry-queue"}, "alpha"))
    assert row["id"] == PLAN["id"]
    assert row["resolved_from"] == "retry-queue"


def test_a_prompt_is_found_by_its_short_name(store: Store) -> None:
    """The same fallback as a plan's."""
    hold(store, PROMPT, [PROMPT["id"]])
    (row,) = answer(handlers.get_prompts({"prompt_id": "retry-queue"}, "alpha"))
    assert row["id"] == PROMPT["id"]
    assert row["resolved_from"] == "retry-queue"


@pytest.mark.parametrize(
    ("tool", "key", "noun"),
    [
        (handlers.get_issues, "issue_id", "issue"),
        (handlers.get_plans, "plan_id", "plan"),
        (handlers.get_prompts, "prompt_id", "prompt"),
    ],
)
def test_an_id_nothing_has_is_said_in_words(
    store: Store,
    tool: Callable[[dict[str, Any], str | None], dict[str, Any]],
    key: str,
    noun: str,
) -> None:
    """Not an empty list, which reads the same as a filter that left it out."""
    result = tool({key: "no-such"}, "alpha")
    assert not result.get("isError")
    assert words(result).startswith(f'No {noun} "no-such", by id or by alias.')


def test_an_alias_several_records_fit_names_them(store: Store) -> None:
    """No guess between them."""
    hold(store, PLAN, ["alpha-retry-queue", "beta-retry-queue"])
    text = words(handlers.get_plans({"plan_id": "retry-queue"}, "alpha"))
    assert "fits several: alpha-retry-queue, beta-retry-queue." in text


def test_an_id_another_filter_left_out_stays_an_empty_answer(store: Store) -> None:
    """The record exists, so no alias is tried in its place."""
    hold(store, PROMPT, ["prompt-retry-queue", "beta-prompt-retry-queue"])
    result = handlers.get_prompts(
        {"prompt_id": "prompt-retry-queue", "plan_id": "other"}, "alpha"
    )
    assert answer(result) == []

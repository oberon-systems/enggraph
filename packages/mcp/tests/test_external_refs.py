"""External references: what an address may carry, and how a reference is kept."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from enggraph.mcp import handlers, refs
from enggraph.mcp.errors import ToolError

URL = "https://grafana.example.com/d/alpha?orgId=1&var-service=alpha"
REF = {
    "id": "alpha/grafana-requests",
    "title": "Requests of alpha",
    "system": "grafana",
    "url": URL,
    "relation": "shown_in",
    "note": "Open the requests row",
    "about": "alpha",
    "checked_at": "2026-12-01T00:00:00Z",
}
Calls = list[tuple[str, list[Any]]]


class Recorder:
    """Answer the statements a write sends, and keep them."""

    def __init__(self, held: dict[str, int], exists: bool = False) -> None:
        """Say how many names and nodes the record holds after the write."""
        self.calls: Calls = []
        self.held = held
        self.exists = exists

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        """Record one statement and answer what a write reads back."""
        self.calls.append((sql, list(params or [])))
        if "FOR UPDATE" in sql:
            return [{"?column?": 1}] if self.exists else []
        if "AS nodes" in sql:
            return [dict(self.held)]
        return []


@pytest.fixture
def write(monkeypatch: pytest.MonkeyPatch) -> Iterator[Recorder]:
    """Run the writes on a recorder, and every plain read on nothing."""
    recorder = Recorder({"names": 1, "nodes": 0})

    @contextmanager
    def transaction() -> Iterator[Recorder]:
        yield recorder

    monkeypatch.setattr(handlers.db, "transaction", transaction)
    monkeypatch.setattr(handlers.db, "query", lambda sql, params=None: [])
    yield recorder


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Answer the reference select with one row and its names."""
    calls: Calls = []

    def query(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        calls.append((sql, list(params or [])))
        if "type = 'ref'" in sql and "SELECT id, name AS title" in sql:
            return [dict(REF)]
        if "FROM record_names" in sql:
            return [
                {
                    "record_id": REF["id"],
                    "kind": "metric",
                    "name": "alpha_requests_total",
                }
            ]
        return []

    monkeypatch.setattr(handlers.db, "query", query)
    monkeypatch.setattr(refs.db, "query", query)
    return calls


def answer(result: Any) -> Any:  # noqa: ANN401
    """Parse the JSON a tool answered with."""
    return json.loads(result["content"][0]["text"])


def statement(calls: Calls, needle: str) -> tuple[str, list[Any]]:
    """Return the first statement holding a piece of SQL."""
    return next(call for call in calls if needle in call[0])


def test_an_http_address_is_kept_as_given() -> None:
    """Grafana's own parameters are no credential."""
    assert refs.read_url(f"  {URL} ") == URL


@pytest.mark.parametrize(
    ("url", "said"),
    [
        ("ftp://files.example.com/alpha", "http or https"),
        ("https:///alpha", "http or https"),
        ("https://user:secret@grafana.example.com/d/alpha", "user info"),
        ("https://user@grafana.example.com/d/alpha", "user info"),
        ("https://grafana.example.com/d/alpha?api_key=x", '"api_key"'),
        ("https://grafana.example.com/d/alpha?X-Amz-Signature=x", '"X-Amz-Signature"'),
        ("https://rag.example.com/doc#access_token=x", '"access_token"'),
        ("https://docs.example.com/?password=x", '"password"'),
        ("https://example.com/" + "a" * 2048, "longer than"),
    ],
)
def test_an_address_carrying_a_credential_or_no_host_is_refused(
    url: str, said: str
) -> None:
    """The answer says why, so the secret is not tried again elsewhere."""
    with pytest.raises(ToolError, match=re.escape(said)):
        refs.read_url(url)


def test_a_system_is_one_word_in_lower_case() -> None:
    """Free text, held to the shape of a name."""
    assert refs.read_system(" Grafana ") == "grafana"
    with pytest.raises(ToolError, match="one word"):
        refs.read_system("the dashboards")


def test_names_are_stored_as_their_kind_normalizes_them() -> None:
    """The same rule as the link tables, so the two meet."""
    assert refs.read_names(
        [
            {"kind": "metric", "name": " Alpha_Requests_Total "},
            {"kind": "metric", "name": "alpha_requests_total"},
            {"kind": "pypi", "name": "Requests>=2"},
            {"kind": "host", "name": "Web-01.Example.com."},
            {"kind": "network", "name": "192.0.2.7/24"},
        ]
    ) == [
        ("metric", "alpha_requests_total"),
        ("pypi", "requests"),
        ("host", "web-01.example.com"),
        ("network", "192.0.2.0/24"),
    ]
    assert refs.read_names(None) is None


@pytest.mark.parametrize(
    ("names", "said"),
    [
        ([{"kind": "dashboard", "name": "x"}], "must be one of"),
        ([{"kind": "metric"}], "kind, name"),
        ([{"kind": "metric", "name": "  "}], "no metric name"),
        ([{"kind": "network", "name": "alpha"}], "no network name"),
        ([{"kind": "metric", "name": f"m{n}"} for n in range(21)], "at most 20"),
        ("alpha_requests_total", "must be an array"),
    ],
)
def test_names_a_reference_cannot_be_found_by_are_refused(
    names: Any,  # noqa: ANN401
    said: str,
) -> None:
    """Refused whole, before anything is written."""
    with pytest.raises(ToolError, match=said):
        refs.read_names(names)


def test_a_new_reference_writes_its_node_and_its_names(write: Recorder) -> None:
    """The names go in the transaction that writes the record."""
    result = handlers.save_external_ref(
        {
            "ref_id": "grafana-requests",
            "title": "Requests of alpha",
            "system": "Grafana",
            "url": URL,
            "names": [{"kind": "metric", "name": "Alpha_Requests_Total"}],
        },
        "alpha",
    )

    sql, params = statement(write.calls, "INSERT INTO nodes")
    assert "'ref'" in sql
    assert params[:3] == ["_refs", "alpha/grafana-requests", "Requests of alpha"]
    metadata = json.loads(params[4])
    assert metadata["system"] == "grafana"
    assert metadata["relation"] == "about"
    assert metadata["about"] == "alpha"
    _, named = statement(write.calls, "INSERT INTO record_names")
    assert named[2:] == [["metric"], ["alpha_requests_total"]]
    assert "Reference alpha/grafana-requests saved" in result["content"][0]["text"]


def test_a_new_reference_without_an_address_is_refused(write: Recorder) -> None:
    """Title, system and url are what a new one takes."""
    with pytest.raises(ToolError, match="takes system, url"):
        handlers.save_external_ref(
            {"ref_id": "grafana-requests", "title": "Requests of alpha"}, "alpha"
        )
    assert not any("INSERT INTO nodes" in sql for sql, _ in write.calls)


def test_a_reference_about_nothing_is_refused(write: Recorder) -> None:
    """Raised inside the transaction, so nothing of it is kept."""
    write.held = {"names": 0, "nodes": 0}
    with pytest.raises(ToolError, match="at least one node or one name"):
        handlers.save_external_ref(
            {
                "ref_id": "grafana-requests",
                "title": "Requests of alpha",
                "system": "grafana",
                "url": URL,
            },
            "alpha",
        )


def test_an_address_with_a_credential_is_refused_before_any_write(
    write: Recorder,
) -> None:
    """Nothing reaches the database."""
    with pytest.raises(ToolError, match='"token"'):
        handlers.save_external_ref(
            {
                "ref_id": "grafana-requests",
                "url": "https://grafana.example.com/d/alpha?token=x",
            },
            "alpha",
        )
    assert write.calls == []


def test_an_existing_reference_changes_only_what_is_given(write: Recorder) -> None:
    """Its names stay when none are given, and an empty note removes the note."""
    write.exists = True
    handlers.save_external_ref(
        {"ref_id": "grafana-requests", "relation": "alerts_in", "note": ""}, "alpha"
    )

    _, params = statement(write.calls, "UPDATE nodes")
    assert params[2:4] == [None, ""]
    assert json.loads(params[4])["relation"] == "alerts_in"
    assert "about" not in json.loads(params[4])
    assert not any("record_names" in sql and "DELETE" in sql for sql, _ in write.calls)


def test_a_listing_row_carries_its_names_and_no_note(sent: Calls) -> None:
    """The note and the nodes come with one reference read by id."""
    (row,) = answer(handlers.get_external_refs({"about": "*"}, None))
    assert row["names"] == [{"kind": "metric", "name": "alpha_requests_total"}]
    assert {"note", "nodes"}.isdisjoint(row)


def test_one_reference_is_read_in_full(sent: Calls) -> None:
    """Its note, its names and the nodes it is about."""
    (row,) = answer(
        handlers.get_external_refs({"ref_id": "alpha/grafana-requests"}, "alpha")
    )
    assert row["note"] == "Open the requests row"
    assert row["nodes"] == []
    assert row["names"] == [{"kind": "metric", "name": "alpha_requests_total"}]


def test_a_name_filter_is_normalized_by_its_kind(sent: Calls) -> None:
    """The name is matched as save_external_ref stored it."""
    handlers.get_external_refs(
        {"about": "*", "kind": "metric", "name": "Alpha_Requests_Total"}, None
    )
    _, params = statement(sent, "SELECT id, name AS title")
    assert params[4:6] == ["metric", "alpha_requests_total"]


def test_a_drop_takes_the_names_with_the_record(sent: Calls) -> None:
    """No record_names row outlives its reference."""
    handlers.drop_external_ref({"ref_id": "grafana-requests"}, "alpha")
    sql, params = statement(sent, "DELETE FROM nodes")
    assert "DELETE FROM record_names" in sql
    assert "DELETE FROM record_links" in sql
    assert params == ["_refs", "alpha/grafana-requests"]

"""The worker API: who may call it, and what it does with what it is told.

No database here, the way test_jobs fakes one: the queue functions are
monkeypatched at their `enggraph.api.workerapi` binding and the cursor is a mock.
What is worth testing is the boundary - the token, and the refusal to trust a
worker's answer or its expired lease.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock

import psycopg2
import pytest
from fastapi.testclient import TestClient

from enggraph.api import workerapi
from enggraph.core import failures, jobs, queue
from enggraph.core.selection import Level, Selection

TOKEN = "0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
LEASE = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Build an app with a token set and no database behind it."""
    monkeypatch.setattr(workerapi, "WORKER_API_TOKEN", TOKEN)
    # The suite is not the service: an app built here must not start indexing
    # trees of its own on a thread nothing in the test is waiting for.
    monkeypatch.setattr(workerapi, "SCHEDULER_ENABLED", False)
    # Nor may it start draining the embedding queue: that thread would reach
    # for a database and for whatever EMBED_* the developer has set.
    monkeypatch.setattr(workerapi, "EMBED_LOOP_ENABLED", False)
    monkeypatch.setattr(workerapi, "SUMMARIZE_LOOP_ENABLED", False)
    monkeypatch.setattr(workerapi, "STATS_LOOP_ENABLED", False)
    cursor = MagicMock()

    @contextmanager
    def transaction() -> Iterator[MagicMock]:
        yield cursor

    monkeypatch.setattr(workerapi, "transaction", transaction)
    app = workerapi.create_app()
    with TestClient(app) as testing:
        testing.cursor = cursor
        yield testing


def test_health_needs_no_token(client: TestClient) -> None:
    """The compose healthcheck cannot carry one."""
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer ", "Basic " + TOKEN, "Bearer wrong", "Bearer parole"],
)
def test_a_bad_header_is_refused(client: TestClient, header: str | None) -> None:
    """Including a non-ASCII one, which compare_digest would raise on."""
    headers = {} if header is None else {"Authorization": header}
    assert client.get("/jobs", headers=headers).status_code == 401


def test_the_docs_are_not_published(client: TestClient) -> None:
    """FastAPI cannot put them behind the token, so they stay off."""
    assert client.get("/docs").status_code == 404


def test_no_token_configured_refuses_to_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This service is published to the network and serves file text."""
    monkeypatch.setattr(workerapi, "WORKER_API_TOKEN", "")
    with pytest.raises(RuntimeError, match="WORKER_API_TOKEN"):
        workerapi.create_app()

    monkeypatch.setattr(workerapi, "WORKER_API_TOKEN", "short")
    with pytest.raises(RuntimeError, match="WORKER_API_TOKEN"):
        workerapi.create_app()


def test_an_oversize_reply_is_refused_before_it_is_shaped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker cannot stuff a megabyte into the summary cache."""
    locked = MagicMock()
    monkeypatch.setattr(workerapi.jobs, "lock_leased_task", locked)
    answer = client.post(
        "/tasks/1/result",
        headers=AUTH,
        json={
            "worker_id": "w",
            "lease_token": LEASE,
            "summary": "x" * (workerapi.WORKER_MAX_REPLY_CHARS + 1),
        },
    )
    assert answer.status_code == 413
    locked.assert_not_called()


def test_a_result_on_an_expired_lease_touches_nothing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task has already been given to someone else."""
    saved = MagicMock()
    monkeypatch.setattr(workerapi.jobs, "lock_leased_task", lambda *_: None)
    monkeypatch.setattr(jobs, "save_llm_summary", saved)
    monkeypatch.setattr(workerapi, "put_cached_summary", saved)
    answer = client.post(
        "/tasks/1/result",
        headers=AUTH,
        json={"worker_id": "w", "lease_token": LEASE, "summary": "Runs the thing."},
    )
    assert answer.status_code == 409
    saved.assert_not_called()


def test_an_answer_that_says_nothing_is_cached_but_not_applied(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files a small model is worst at must not be re-asked every pass."""
    monkeypatch.setattr(
        workerapi.jobs,
        "lock_leased_task",
        lambda *_: {
            "task_id": 1,
            "job_id": 1,
            "file_path": "CHANGELOG.md",
            "content_hash": "a" * 64,
            "attempts": 1,
            "project": "demo",
            "job_status": "running",
        },
    )
    cached = MagicMock()
    saved = MagicMock(return_value=True)
    monkeypatch.setattr(workerapi, "put_cached_summary", cached)
    monkeypatch.setattr(jobs, "save_llm_summary", saved)
    monkeypatch.setattr(workerapi.jobs, "finish_task", MagicMock())
    monkeypatch.setattr(workerapi.jobs, "finish_job_if_drained", MagicMock())
    monkeypatch.setattr(workerapi.jobs, "job_row", lambda *_: {"status": "running"})

    answer = client.post(
        "/tasks/1/result",
        headers=AUTH,
        json={"worker_id": "w", "lease_token": LEASE, "summary": "CHANGELOG.md"},
    )
    body = answer.json()
    assert answer.status_code == 200
    assert body["applied"] is False
    assert body["reason"] == jobs.NOT_USEFUL
    cached.assert_called_once()
    saved.assert_not_called()


def test_a_manual_summary_is_never_overwritten(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """save_llm_summary refuses it, and the answer says so rather than lying."""
    monkeypatch.setattr(
        workerapi.jobs,
        "lock_leased_task",
        lambda *_: {
            "task_id": 1,
            "job_id": 1,
            "file_path": "app.py",
            "content_hash": "a" * 64,
            "attempts": 1,
            "project": "demo",
            "job_status": "running",
        },
    )
    monkeypatch.setattr(workerapi, "put_cached_summary", MagicMock())
    monkeypatch.setattr(jobs, "save_llm_summary", MagicMock(return_value=False))
    monkeypatch.setattr(workerapi.jobs, "finish_task", MagicMock())
    monkeypatch.setattr(workerapi.jobs, "finish_job_if_drained", MagicMock())
    monkeypatch.setattr(workerapi.jobs, "job_row", lambda *_: {"status": "running"})

    body = client.post(
        "/tasks/1/result",
        headers=AUTH,
        json={
            "worker_id": "w",
            "lease_token": LEASE,
            "summary": "Serves the application over HTTP.",
        },
    ).json()
    assert body["applied"] is False
    assert "manual" in body["reason"]


def test_a_leased_directory_carries_its_own_prompt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker runs whatever system message a task names."""
    queue = workerapi.jobs
    job = {
        "id": 3,
        "project": "alpha",
        "status": "running",
        "input_chars": 2000,
        "lease_seconds": 300,
        "refresh": False,
    }
    listing = "- queue.py: Claims tasks."
    monkeypatch.setattr(queue, "job_row", lambda *_: job)
    monkeypatch.setattr(queue, "fail_spent", lambda *_: 0)
    monkeypatch.setattr(queue, "reclaim_expired", lambda *_: 0)
    monkeypatch.setattr(queue, "top_up", lambda *_: 0)
    monkeypatch.setattr(queue, "settle_cached", lambda *_: [])
    monkeypatch.setattr(
        queue,
        "claim_batch",
        lambda *_: [
            {
                "task_id": 5,
                "file_path": "src/alpha/",
                "node_id": "src/alpha/",
                "kind": "directory",
                "content_hash": "",
                "attempts": 1,
            }
        ],
    )
    monkeypatch.setattr(queue, "read_task_content", lambda *_: {5: (listing, "")})
    monkeypatch.setattr(queue, "set_task_hash", MagicMock())
    monkeypatch.setattr(queue, "finish_job_if_drained", MagicMock())
    monkeypatch.setattr(queue, "job_progress", lambda *_: {"pending": 0})
    monkeypatch.setattr(workerapi, "get_cached_summary", lambda *_: None)

    body = client.post(
        "/jobs/3/lease", headers=AUTH, json={"worker_id": "w", "batch": 4}
    ).json()
    leased = body["tasks"][0]
    assert leased["kind"] == "directory"
    assert leased["system"] == workerapi.SYSTEM_PROMPTS["directory"]
    assert leased["prompt"] == f"Directory: src/alpha/\n\n{listing}"


def test_a_lease_whose_agent_went_away_goes_back_whole(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote worker asking during a restart must not fail the batch."""
    queue = workerapi.jobs
    job = {
        "id": 3,
        "project": "alpha",
        "status": "running",
        "input_chars": 2000,
        "lease_seconds": 300,
        "refresh": True,
    }
    monkeypatch.setattr(queue, "job_row", lambda *_: job)
    monkeypatch.setattr(queue, "fail_spent", lambda *_: 0)
    monkeypatch.setattr(queue, "reclaim_expired", lambda *_: 0)
    monkeypatch.setattr(queue, "top_up", lambda *_: 0)
    monkeypatch.setattr(
        queue, "claim_batch", lambda *_: [{"task_id": 5, "file_path": "src/a.py"}]
    )
    monkeypatch.setattr(
        queue, "read_task_content", lambda *_: {5: ("", queue.sources.UNSERVED)}
    )
    back, failed = MagicMock(), MagicMock()
    monkeypatch.setattr(queue, "hand_back", back)
    monkeypatch.setattr(queue, "fail_and_mark", failed)
    monkeypatch.setattr(queue, "finish_job_if_drained", MagicMock())
    monkeypatch.setattr(queue, "job_progress", lambda *_: {"pending": 1})
    body = client.post(
        "/jobs/3/lease", headers=AUTH, json={"worker_id": "w", "batch": 4}
    ).json()
    assert body["tasks"] == []
    back.assert_called_once_with(3, body["lease_token"])
    failed.assert_not_called()


def test_a_project_can_be_registered_before_it_reads_anything(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The organization case: the row and the address exist, no tree does."""
    registered: list[tuple[str, str, str | None]] = []

    def record(
        cursor: object,
        project: str,
        root_path: str,
        project_type: str | None = None,
    ) -> None:
        registered.append((project, root_path, project_type))

    monkeypatch.setattr(workerapi, "register_project", record)
    monkeypatch.setattr(workerapi, "project_rows", lambda cursor, names: {})
    response = client.post(
        "/projects", headers=AUTH, json={"name": "Mono Repo", "project_type": "docs"}
    )
    assert response.status_code == 201
    # The name is cleaned by the rule that names every project, and the row
    # still needs a root_path the column will accept.
    assert registered == [("mono-repo", "registered://mono-repo", "docs")]
    assert "mounts" not in response.json()


def test_a_reserved_project_name_is_refused_rather_than_crashing(
    client: TestClient,
) -> None:
    """`_settings` and its siblings hold records, not a tree."""
    response = client.post("/projects", headers=AUTH, json={"name": "_settings"})
    assert response.status_code == 409
    assert "reserved" in response.json()["detail"]


def test_a_registered_path_becomes_the_tree_the_project_reads(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is derived from the path, and the path is stored as it is."""
    registered: list[tuple[str, str, str | None]] = []

    def record(
        cursor: object,
        project: str,
        root_path: str,
        project_type: str | None = None,
    ) -> None:
        registered.append((project, root_path, project_type))

    monkeypatch.setattr(workerapi, "register_project", record)
    monkeypatch.setattr(workerapi, "project_rows", lambda cursor, names: {})
    response = client.post(
        "/projects", headers=AUTH, json={"name": "", "root_path": "/src/alpha/"}
    )
    assert response.status_code == 201
    assert registered == [("alpha", "/src/alpha", None)]


def test_updating_formats_of_an_unserved_tree_is_refused(client: TestClient) -> None:
    """No agent serves it here, and finding formats reads the tree."""
    response = client.post("/projects/mono/formats", headers=AUTH)
    assert response.status_code == 409
    assert "no host agent is bound" in response.json()["detail"]


def test_the_settings_answer_levels_and_formats(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a project prunes is summed from its levels, beside its formats."""
    summed = Selection(None, (Level("global", "_settings", "build/\n"),))
    monkeypatch.setattr(workerapi, "resolve", lambda cursor, project: summed)
    client.cursor.fetchone.return_value = ([".py", "#!bash"], None)
    body = client.get("/projects/mono/settings", headers=AUTH).json()
    assert body == {
        "project": "mono",
        "readable": False,
        "ignore_levels": [
            {"origin": "global", "name": "_settings", "document": "build/\n"}
        ],
        "formats": [".py", "#!bash"],
        "formats_at": None,
    }


def test_a_project_already_indexing_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard `open_run` holds is the answer the dashboard already knew."""

    def refuse(
        cursor: object,
        project: str,
        project_type: str | None,
        fresh: bool,
    ) -> None:
        raise failures.Refusal("job 7 is already indexing this project")

    monkeypatch.setattr(workerapi.indexjobs, "open_run", refuse)
    answer = client.post("/index", json={"project": "alpha"}, headers=AUTH)
    assert answer.status_code == 409
    assert answer.json()["detail"] == "job 7 is already indexing this project"


def test_an_index_refusal_nobody_wrote_answers_a_code_and_an_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anything but a refusal of the stack's own is a library's, with its words."""

    def refuse(*_: object) -> None:
        raise RecursionError("maximum recursion depth exceeded in /srv/alpha")

    monkeypatch.setattr(workerapi.indexjobs, "open_run", refuse)
    answer = client.post("/index", json={"project": "alpha"}, headers=AUTH)
    assert answer.status_code == 409
    assert "/srv/alpha" not in answer.json()["detail"]
    assert "error id" in answer.json()["detail"]


def test_an_accepted_run_is_handed_to_a_thread(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row is answered with, and the work starts after the transaction."""
    started: list[tuple] = []
    monkeypatch.setattr(
        workerapi.indexjobs,
        "open_run",
        lambda cursor, project, project_type, fresh: {
            "id": 11,
            "project": project,
        },
    )
    monkeypatch.setattr(
        workerapi.indexjobs,
        "run_in_background",
        lambda *args: started.append(args),
    )
    answer = client.post(
        "/index", json={"project": "alpha", "root_path": "/src/alpha"}, headers=AUTH
    )
    assert answer.status_code == 202
    assert answer.json()["id"] == 11
    assert started == [(11, "alpha", "/src/alpha", None, False)]


def test_the_schedule_of_a_project_says_which_level_decided_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolution is the API's, so the dashboard never repeats it."""
    monkeypatch.setattr(
        workerapi.schedule,
        "resolve",
        lambda cursor, project: workerapi.schedule.Schedule(
            "auto", 60, 5, {"mode": "organization"}
        ),
    )
    monkeypatch.setattr(workerapi.indexjobs, "last_run", lambda cursor, project: None)
    body = client.get("/projects/mono/schedule", headers=AUTH).json()
    assert body["mode"] == "auto"
    assert body["watched"] is True
    assert body["origin"] == "organization"
    assert body["origins"]["mode"] == "organization"
    assert body["next_run"] is None


def test_the_schedules_listing_resolves_every_project_the_same_way(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing and the per-project answer are one rule, not two."""
    monkeypatch.setattr(
        workerapi,
        "list_readable_projects",
        lambda cursor: [("mono", "/mono"), ("alpha", "/src/alpha")],
    )
    monkeypatch.setattr(
        workerapi.schedule,
        "resolve",
        lambda cursor, project: workerapi.schedule.Schedule(
            "auto" if project == "mono" else "off",
            60,
            5,
            {"mode": "project" if project == "mono" else "global"},
        ),
    )
    body = client.get("/schedules", headers=AUTH).json()
    assert [one["project"] for one in body["schedules"]] == ["alpha", "mono"]
    listed = {one["project"]: one for one in body["schedules"]}
    assert listed["mono"]["mode"] == "auto"
    assert listed["mono"]["watched"] is True
    assert listed["mono"]["origin"] == "project"
    assert listed["alpha"]["mode"] == "off"
    assert listed["alpha"]["origin"] == "global"


def run_row(project: str, **fields: object) -> dict:
    """Build a row shaped like the one `open_run` answers with."""
    return {
        "id": 1,
        "project": project,
        "status": "running",
        "error": None,
        "started_at": "2026-09-08T15:00:00Z",
        "finished_at": None,
        **fields,
    }


def organization(
    monkeypatch: pytest.MonkeyPatch,
    modes: dict[str, str],
    members: list[str],
) -> None:
    """Make `acme` an organization holding some members.

    `modes` names what each member resolves to, so a test says only which of
    them are off.
    """
    monkeypatch.setattr(
        workerapi,
        "stored_type",
        lambda cursor, project: "organization" if project == "acme" else "codebase",
    )
    monkeypatch.setattr(workerapi, "list_members", lambda cursor, project: members)
    monkeypatch.setattr(
        workerapi.schedule,
        "resolve",
        lambda cursor, project: workerapi.schedule.Schedule(
            modes.get(project, "auto"), 30, 5, {"mode": "global"}
        ),
    )


def test_an_organization_indexes_every_project_it_holds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run per member; the organization reads no tree of its own."""
    started: list[tuple] = []
    opened: list[str] = []

    def open_run(
        cursor: object,
        project: str,
        project_type: str | None,
        fresh: bool,
    ) -> dict:
        opened.append(project)
        return run_row(project, id=len(opened))

    organization(monkeypatch, {}, ["delta", "beta"])
    monkeypatch.setattr(workerapi.indexjobs, "INDEX_MAX_RUNNING", 2)
    monkeypatch.setattr(workerapi.indexjobs, "open_run", open_run)
    monkeypatch.setattr(
        workerapi.indexjobs, "run_in_background", lambda *args: started.append(args)
    )
    answer = client.post("/index", json={"project": "acme"}, headers=AUTH)
    assert answer.status_code == 202
    assert opened == ["delta", "beta"]
    assert [one[1] for one in started] == ["delta", "beta"]
    assert answer.json()["status"] == "running"


def test_members_past_the_limit_are_queued(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runs opened in one fan-out count against the limit before they start."""
    started: list[tuple] = []
    organization(monkeypatch, {}, ["delta", "beta"])
    monkeypatch.setattr(workerapi.indexjobs, "INDEX_MAX_RUNNING", 1)
    monkeypatch.setattr(workerapi.indexjobs, "_live_runs", 0)
    monkeypatch.setattr(workerapi.indexjobs, "_waiting", {})
    monkeypatch.setattr(workerapi.indexjobs, "startable", lambda cursor, name: None)
    monkeypatch.setattr(
        workerapi.indexjobs,
        "open_run",
        lambda cursor, project, project_type, fresh: run_row(project),
    )
    monkeypatch.setattr(
        workerapi.indexjobs, "run_in_background", lambda *args: started.append(args)
    )
    monkeypatch.setattr(workerapi.indexjobs, "start_queued", lambda: None)
    answer = client.post("/index", json={"project": "acme"}, headers=AUTH)
    assert answer.status_code == 202
    assert [one[1] for one in started] == ["delta"]
    runs = {one["project"]: one["status"] for one in answer.json()["runs"]}
    assert runs == {"delta": "running", "beta": "queued"}
    assert [one.project for one in workerapi.indexjobs.waiting_runs()] == ["beta"]


def test_a_queued_project_is_answered_as_queued(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A press past the limit is accepted, and the button polls it as waiting."""
    monkeypatch.setattr(workerapi, "stored_type", lambda cursor, project: "codebase")
    monkeypatch.setattr(workerapi.indexjobs, "INDEX_MAX_RUNNING", 1)
    monkeypatch.setattr(workerapi.indexjobs, "_live_runs", 1)
    monkeypatch.setattr(workerapi.indexjobs, "_waiting", {})
    monkeypatch.setattr(workerapi.indexjobs, "startable", lambda cursor, name: None)
    answer = client.post(
        "/index", json={"project": "alpha", "root_path": "/src/alpha"}, headers=AUTH
    )
    assert answer.status_code == 202
    assert answer.json()["status"] == "queued"
    body = client.get("/projects/alpha/index", headers=AUTH).json()
    assert (body["status"], body["id"]) == ("queued", None)


def test_what_is_off_is_left_out_of_an_organization_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`off` is how a member asks to be indexed by hand only."""
    opened: list[str] = []
    organization(monkeypatch, {"beta": "off"}, ["delta", "beta"])
    monkeypatch.setattr(
        workerapi.indexjobs,
        "open_run",
        lambda cursor, project, project_type, fresh: (
            opened.append(project) or run_row(project)
        ),
    )
    monkeypatch.setattr(workerapi.indexjobs, "run_in_background", lambda *args: None)
    client.post("/index", json={"project": "acme"}, headers=AUTH)
    assert opened == ["delta"]


def test_an_organization_with_nothing_to_index_says_so(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every member off is a refusal, not an empty run."""
    organization(monkeypatch, {"delta": "off"}, ["delta"])
    answer = client.post("/index", json={"project": "acme"}, headers=AUTH)
    assert answer.status_code == 409
    assert "every" in answer.json()["detail"]


def test_a_member_already_indexing_is_skipped_not_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rest of the fan-out is what the caller asked for, and it runs."""

    def open_run(
        cursor: object,
        project: str,
        project_type: str | None,
        fresh: bool,
    ) -> dict:
        if project == "delta":
            raise failures.Refusal("job 7 is already indexing this project")
        return run_row(project)

    organization(monkeypatch, {}, ["delta", "beta"])
    monkeypatch.setattr(workerapi.indexjobs, "open_run", open_run)
    monkeypatch.setattr(workerapi.indexjobs, "run_in_background", lambda *args: None)
    answer = client.post("/index", json={"project": "acme"}, headers=AUTH)
    assert answer.status_code == 202
    body = answer.json()
    assert body["skipped"] == [
        {"project": "delta", "why": "job 7 is already indexing this project"}
    ]


def test_a_project_is_answered_by_its_last_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One row, newest first, which is what the dashboard polls."""
    asked: list[str] = []
    monkeypatch.setattr(workerapi, "stored_type", lambda cursor, project: "codebase")
    monkeypatch.setattr(
        workerapi.indexjobs,
        "recent_jobs",
        lambda cursor, project, limit: (
            asked.append(project) or [{"id": 3, "project": project, "status": "done"}]
        ),
    )
    body = client.get("/projects/mono/index", headers=AUTH)
    assert body.json()["id"] == 3
    assert asked == ["mono"]


def test_an_organization_is_answered_by_every_run_under_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed if anything under it failed, and each failure names its project."""
    rows = {
        "beta": {"status": "done", "error": None, "files": 2},
        "delta": {"status": "failed", "error": "no agent", "files": None},
    }
    monkeypatch.setattr(
        workerapi,
        "stored_type",
        lambda cursor, project: "organization" if project == "acme" else "codebase",
    )
    monkeypatch.setattr(
        workerapi, "list_members", lambda cursor, project: ["beta", "delta"]
    )
    monkeypatch.setattr(
        workerapi.indexjobs,
        "recent_jobs",
        lambda cursor, project, limit: [run_row(project, **rows[project])],
    )
    body = client.get("/projects/acme/index", headers=AUTH).json()
    assert body["status"] == "failed"
    assert body["error"] == "delta: no agent"
    assert body["files"] == 2
    assert [one["project"] for one in body["runs"]] == ["beta", "delta"]


def test_embedding_a_query_says_which_server_answered(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP server asks for this, and for nothing else, at search time."""

    class Answering:
        model = "nomic"
        chosen = "http://embedder:8080"
        primary = "http://embedder:8080"

        def embed_one(self, text: str) -> list[float]:
            return [0.25, 0.5]

    monkeypatch.setattr(workerapi, "Embedder", lambda **_: Answering())
    answer = client.post("/embed", json={"text": "how does auth work"}, headers=AUTH)
    assert answer.status_code == 200
    assert answer.json() == {
        "model": "nomic",
        "dimensions": 2,
        "server": "http://embedder:8080",
        "fell_back": False,
        "embedding": [0.25, 0.5],
    }


def test_a_query_answered_by_the_local_fallback_says_so(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A query is the one caller allowed to fall back, and it asks to."""
    asked: dict[str, object] = {}

    class Local:
        model = "nomic"
        chosen = "http://embedder:8080"
        primary = "http://gpu:8085"

        def embed_one(self, text: str) -> list[float]:
            return [0.25, 0.5]

    def build(**kwargs: object) -> Local:
        asked.update(kwargs)
        return Local()

    monkeypatch.setattr(workerapi, "Embedder", build)
    answer = client.post("/embed", json={"text": "auth"}, headers=AUTH)
    assert answer.status_code == 200
    assert answer.json()["fell_back"] is True
    assert asked["for_query"] is True


def test_no_embedding_server_is_a_503_rather_than_a_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller drops to its lexical half on this, which a 500 would not say."""

    class Refusing:
        model = "nomic"
        chosen = None

        def embed_one(self, text: str) -> list[float]:
            raise workerapi.EmbedError("MARKER at nowhere: timed out")

    monkeypatch.setattr(workerapi, "Embedder", lambda **_: Refusing())
    answer = client.post("/embed", json={"text": "anything"}, headers=AUTH)
    assert answer.status_code == 503
    detail = answer.json()["detail"]
    assert "no embedding server answered" in detail and "error id" in detail
    assert "MARKER" not in detail and "timed out" not in detail


def test_a_probe_names_a_skipped_address_without_what_it_said(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a remote server answers in refusing is the log's, not the page's."""

    class Second:
        model = "nomic"
        chosen = "http://beta:8080"
        urls = ["http://alpha:8080", "http://beta:8080"]
        refusals = {"http://alpha:8080": "http://alpha:8080 refused (404): MARKER"}

        def embed_one(self, text: str) -> list[float]:
            return [0.0, 1.0]

    monkeypatch.setattr(workerapi, "Embedder", lambda **_: Second())
    answer = client.post(
        "/embeddings/probe", json={"url": "http://alpha:8080"}, headers=AUTH
    )
    assert answer.status_code == 200 and "MARKER" not in answer.text
    assert answer.json()["skipped"] == [
        "http://alpha:8080 refused the embeddings route"
    ]


def test_probing_a_dead_url_is_an_answer_rather_than_an_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings page renders what it says; a 500 would render nothing."""

    class Refusing:
        model = "nomic"
        chosen = None
        urls = ["http://typo:8080"]

        def embed_one(self, text: str) -> list[float]:
            raise workerapi.EmbedError(
                "no embedding server answered at http://typo:8080"
            )

    monkeypatch.setattr(workerapi, "Embedder", lambda **_: Refusing())
    answer = client.post(
        "/embeddings/probe", json={"url": "http://typo:8080"}, headers=AUTH
    )
    assert answer.status_code == 200
    assert answer.json()["ok"] is False


def test_a_summary_job_is_refused_while_summarizing_is_switched_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch has to stop the work, not only hide the button that starts it."""
    client.cursor.fetchone.return_value = (1,)
    monkeypatch.setattr(
        workerapi.features,
        "resolve",
        lambda cursor, project, feature: workerapi.features.Feature(
            name=feature,
            allowed=False,
            enabled=False,
            server_url="",
            server_key="",
            key_saved_at="",
            batch=4,
            tick_seconds=30,
            budget_seconds=60,
            origins={"enabled": "global", "server_url": "global"},
        ),
    )
    answer = client.post("/jobs", json={"project": "alpha"}, headers=AUTH)
    assert answer.status_code == 409
    assert "switched off globally" in answer.json()["detail"]


def test_probing_a_chat_server_reports_what_it_runs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chat server is not an embeddings server, so it has a probe of its own."""

    class Answering:
        chosen = "http://gpu:8080"
        model = "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf"
        n_ctx = 8192
        urls = ["http://gpu:8080"]

        def props(self) -> dict[str, object]:
            return {}

    monkeypatch.setattr(workerapi, "Chat", lambda **_: Answering())
    answer = client.post(
        "/summaries/probe", json={"url": "http://gpu:8080"}, headers=AUTH
    )
    assert answer.status_code == 200
    assert answer.json() == {
        "ok": True,
        "server": "http://gpu:8080",
        "model": "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        "context": 8192,
    }


def test_a_chat_server_that_is_not_there_is_an_answer_not_an_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings page renders what it says; a 500 would render nothing."""

    class Refusing:
        chosen = None
        model = ""
        n_ctx = 0
        urls = ["http://typo:8080"]

        def props(self) -> dict[str, object]:
            raise workerapi.ChatError(
                "no llama.cpp server answered at http://typo:8080"
            )

    monkeypatch.setattr(workerapi, "Chat", lambda **_: Refusing())
    answer = client.post(
        "/summaries/probe", json={"url": "http://typo:8080"}, headers=AUTH
    )
    assert answer.status_code == 200
    assert answer.json()["ok"] is False


def test_failures_list_both_queues_for_one_project(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the project's failures tab shows, one list per skip bit."""
    listed = {
        workerapi.SKIP_SUMMARIZE: [("pkg/tests/__init__.py", "the file is empty")],
        workerapi.SKIP_EMBED: [("vendor/bundle.min.js", "too large")],
    }
    monkeypatch.setattr(
        workerapi, "list_skipped", lambda cursor, project, bit: listed[bit]
    )
    answer = client.get("/projects/eta/failures", headers=AUTH)
    assert answer.status_code == 200
    assert answer.json() == {
        "project": "eta",
        "summaries": [
            {"file_path": "pkg/tests/__init__.py", "error": "the file is empty"}
        ],
        "embeddings": [{"file_path": "vendor/bundle.min.js", "error": "too large"}],
    }


def test_grep_shares_the_limit_between_the_projects(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain pattern is fixed text, a loose one a regex over its words."""
    asked: list[tuple] = []

    def grep(
        project: str,
        pattern: str,
        lines: list[str],
        path: str | None,
        limit: int,
        fixed: bool = False,
    ) -> list[dict]:
        asked.append((project, pattern, lines, path, limit, fixed))
        lines_found = 5 if project == "alpha" else 1
        return [
            {"project": project, "path": "a.yaml", "line": number, "text": "x"}
            for number in range(1, lines_found + 1)
        ]

    monkeypatch.setattr(workerapi.textsearch, "grep", grep)
    monkeypatch.setattr(
        workerapi,
        "resolve",
        lambda cursor, project: Selection(None, (Level("project", project, "build/"),)),
    )
    served = type("Tree", (), {"available": lambda self: True})
    monkeypatch.setattr(workerapi.trees, "of", lambda project: served())
    answer = client.post(
        "/grep",
        json={
            "projects": ["alpha", "_settings", "beta", "gamma"],
            "pattern": "web-01",
            "limit": 4,
        },
        headers=AUTH,
    )
    assert answer.status_code == 200
    assert answer.json()["truncated"] is True
    found = [(one["project"], one["line"]) for one in answer.json()["matches"]]
    assert found == [("alpha", 1), ("alpha", 2), ("beta", 1), ("gamma", 1)]
    assert sorted(one[0] for one in asked) == ["alpha", "beta", "gamma"]
    assert asked[0][1:] == ("web-01", ["build/"], None, 4, True)

    asked.clear()
    client.post(
        "/grep",
        json={"projects": ["alpha"], "pattern": "web_01", "loose": True},
        headers=AUTH,
    )
    assert asked[0][1] == r"web[\W_]*01"
    assert asked[0][5] is False


def test_ranges_are_answered_in_the_order_asked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text of each range comes back beside it, read from the tree."""
    monkeypatch.setattr(
        workerapi.textsearch.sources,
        "read",
        lambda project, path, limit=0: ("one\ntwo\nthree\n", ""),
    )
    answer = client.post(
        "/content/ranges",
        json={
            "ranges": [
                {"project": "alpha", "path": "a.py", "start": 2, "end": 3},
                {"project": "alpha", "path": "a.py", "start": 1, "end": 1},
            ]
        },
        headers=AUTH,
    )
    assert [one["text"] for one in answer.json()["ranges"]] == ["two\nthree", "one"]


def test_a_drop_forgets_the_queues_of_the_project(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows go in one transaction; the queue keys and the list cache follow."""
    forgotten: list[str] = []
    dropped = {"project": "alpha", "deleted": {"nodes": 3}}
    monkeypatch.setattr(workerapi, "drop_project", lambda cursor, name: dropped)
    monkeypatch.setattr(workerapi.queue, "forget_project", forgotten.append)
    monkeypatch.setattr(workerapi.listcache, "forget", forgotten.append)
    answer = client.post("/projects/alpha/drop", headers=AUTH)
    assert answer.status_code == 200
    assert answer.json() == dropped
    assert forgotten == ["alpha", "alpha"]


def test_a_refused_drop_is_a_conflict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held or indexing project says why rather than failing."""

    def refuse(cursor: object, name: str) -> dict[str, object]:
        raise failures.Refusal(f"project {name!r} is being indexed")

    monkeypatch.setattr(workerapi, "drop_project", refuse)
    answer = client.post("/projects/alpha/drop", headers=AUTH)
    assert answer.status_code == 409
    assert "being indexed" in answer.json()["detail"]


def test_the_listing_counts_in_what_valkey_lost(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry missing from the hash is counted from the database and stored."""
    warmed: list[bool] = []
    monkeypatch.setattr(
        workerapi.listcache, "warm_in_background", lambda: warmed.append(True)
    )
    answer = client.get("/listing", headers=AUTH)
    assert answer.status_code == 200
    assert answer.json() == {"counts": []}
    assert warmed == [True]


QUEUE_TOKEN = "q" * 32


def test_the_queue_token_opens_the_job_routes_alone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker outside the stack drops no project and reads no file."""
    monkeypatch.setattr(workerapi, "WORKER_QUEUE_TOKEN", QUEUE_TOKEN)
    headers = {"Authorization": f"Bearer {QUEUE_TOKEN}"}
    for method, path in (
        ("POST", "/projects"),
        ("POST", "/projects/alpha/drop"),
        ("POST", "/projects/alpha/rename"),
        ("GET", "/content?project=alpha&path=README.md"),
        ("POST", "/summaries/probe"),
        ("POST", "/embeddings/probe"),
        ("GET", "/listing"),
    ):
        answer = client.request(method, path, headers=headers, json={})
        assert answer.status_code == 403, path
    for method, path in (
        ("GET", "/projects"),
        ("POST", "/jobs"),
        ("POST", "/jobs/1/lease"),
        ("POST", "/tasks/1/failure"),
    ):
        assert workerapi.queue_route(method, path), path
    assert not workerapi.queue_route("GET", "/jobsx")


def test_an_unset_queue_token_matches_nothing(client: TestClient) -> None:
    """An empty setting is no token, whatever header arrives."""
    assert not workerapi.same_token("", "")
    assert client.get("/jobs", headers={"Authorization": "Bearer "}).status_code == 401


def test_a_weak_queue_token_refuses_to_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short, or the shared token under another name, is a mistake."""
    monkeypatch.setattr(workerapi, "WORKER_API_TOKEN", TOKEN)
    for weak in ("short", TOKEN):
        monkeypatch.setattr(workerapi, "WORKER_QUEUE_TOKEN", weak)
        with pytest.raises(RuntimeError, match="WORKER_QUEUE_TOKEN"):
            workerapi.create_app()


@pytest.mark.parametrize("url", ["file:///etc/hosts", "gopher://alpha.example.com"])
def test_a_probe_takes_a_web_address_only(client: TestClient, url: str) -> None:
    """Refused before any client is built from it."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    for name in ("summaries", "embeddings"):
        answer = client.post(f"/{name}/probe", headers=headers, json={"url": url})
        assert answer.status_code == 422


def test_a_refused_probe_does_not_carry_the_remote_answer(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an address said goes to the log, not back to the caller."""

    class Silent:
        urls = ["http://alpha.example.com"]

        def __init__(self, **kwargs: object) -> None:
            pass

        def props(self) -> None:
            raise workerapi.ChatError("HTTP 200: internal page body")

    monkeypatch.setattr(workerapi, "Chat", Silent)
    answer = client.post(
        "/summaries/probe",
        headers={"Authorization": f"Bearer {TOKEN}"},
        json={"url": "http://alpha.example.com"},
    )
    assert answer.json()["ok"] is False
    assert "internal page body" not in answer.text


def test_a_driver_refusal_answers_a_code_and_an_id(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The driver's words name tables and constraints; the log keeps them."""
    text = 'duplicate key value violates unique constraint "projects_pkey"'
    client.cursor.execute.side_effect = psycopg2.IntegrityError(text)
    answer = client.post("/projects", headers=AUTH, json={"name": "alpha"})
    assert answer.status_code == 409
    detail = answer.json()["detail"]
    assert "duplicate key" not in detail
    error_id = detail.rsplit("error id ", 1)[1].rstrip(")")
    assert error_id in caplog.text


def test_a_nul_in_a_string_is_the_callers_mistake(client: TestClient) -> None:
    """psycopg2 refuses the string itself, which used to be a bare 500."""
    refused = ValueError("A string literal cannot contain NUL (0x00) characters.")
    client.cursor.execute.side_effect = refused
    answer = client.get("/health")
    assert answer.status_code == 422
    assert answer.json() == {"detail": "a string holds a NUL character"}


@pytest.mark.parametrize("route", ["lease", "heartbeat"])
def test_a_lease_cannot_be_held_for_ever(client: TestClient, route: str) -> None:
    """A lease of a trillion seconds would keep its tasks from everyone else."""
    body = {
        "worker_id": "w",
        "lease_seconds": 10**12,
        "lease_token": "00000000-0000-0000-0000-000000000001",
    }
    answer = client.post(f"/jobs/1/{route}", headers=AUTH, json=body)
    assert answer.status_code == 422


def test_a_job_takes_no_more_than_its_window(client: TestClient) -> None:
    """A larger limit would queue every owed node of a project at once."""
    body = {"project": "alpha", "limit": workerapi.SUMMARY_JOB_WINDOW + 1}
    assert client.post("/jobs", headers=AUTH, json=body).status_code == 422


def test_a_search_over_slow_trees_stops_at_its_deadline(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two hundred trees at their own timeout each would be hours."""
    asked: list[str] = []
    monkeypatch.setattr(workerapi, "GREP_SECONDS", -1)
    monkeypatch.setattr(
        workerapi.textsearch, "grep", lambda project, *_, **__: asked.append(project)
    )
    body = {"projects": ["alpha", "beta"], "pattern": "x"}
    answer = client.post("/grep", headers=AUTH, json=body)
    assert answer.json() == {
        "matches": [],
        "truncated": True,
        "unavailable": [],
        "not_reached": ["alpha", "beta"],
    }
    assert asked == []


def test_a_search_starts_no_tree_its_agent_timeout_would_overrun(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller waits GREP_SECONDS, not GREP_SECONDS and one more tree."""
    asked: list[str] = []
    monkeypatch.setattr(
        workerapi, "GREP_SECONDS", workerapi.agenthub.OP_SECONDS["grep"] - 1
    )
    monkeypatch.setattr(
        workerapi.textsearch, "grep", lambda project, *_, **__: asked.append(project)
    )
    body = {"projects": ["alpha", "beta"], "pattern": "x"}
    answer = client.post("/grep", headers=AUTH, json=body)
    assert answer.json() == {
        "matches": [],
        "truncated": True,
        "unavailable": [],
        "not_reached": ["alpha", "beta"],
    }
    assert asked == []


@pytest.mark.parametrize(
    ("held", "limit", "kept"),
    [
        ([9, 1, 9], 7, [3, 1, 3]),
        ([1, 9], 4, [1, 3]),
        ([9, 9, 9], 2, [1, 1, 0]),
        ([2, 0], 5, [2, 0]),
        ([], 5, []),
    ],
)
def test_what_a_project_leaves_goes_to_the_others(
    held: list[int], limit: int, kept: list[int]
) -> None:
    """The limit is filled whenever there are matches to fill it."""
    found = [[{"at": at}] * count for at, count in enumerate(held)]
    share = workerapi.fair_share(found, limit)
    assert [share.count({"at": at}) for at in range(len(held))] == kept


def test_a_slow_tree_leaves_what_there_was_no_time_for(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking again helps for those, and not for a tree without an agent."""

    class Tree:
        def __init__(self, project: str) -> None:
            self.project = project

        def available(self) -> bool:
            return self.project != "beta"

    def grep(*_: object, **__: object) -> list[dict[str, object]]:
        time.sleep(0.2)
        return []

    monkeypatch.setattr(workerapi, "GREP_TREES", 1)
    monkeypatch.setattr(
        workerapi, "GREP_SECONDS", workerapi.agenthub.OP_SECONDS["grep"] + 0.1
    )
    monkeypatch.setattr(workerapi.trees, "of", Tree)
    monkeypatch.setattr(workerapi, "resolve", lambda *_: Selection(None, ()))
    monkeypatch.setattr(workerapi.textsearch, "grep", grep)
    body = {"projects": ["beta", "alpha", "gamma"], "pattern": "x"}
    answer = client.post("/grep", headers=AUTH, json=body)
    assert answer.json() == {
        "matches": [],
        "truncated": True,
        "unavailable": ["beta"],
        "not_reached": ["gamma"],
    }


def test_a_tree_whose_agent_times_out_is_named_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One slow agent leaves the other trees' matches in the answer."""

    class Tree:
        def __init__(self, project: str) -> None:
            self.project = project

        def available(self) -> bool:
            return True

    def grep(project: str, *_: object, **__: object) -> list[dict[str, object]]:
        if project == "alpha":
            raise workerapi.trees.TreeUnavailable("grep took over 70 s")
        return [{"project": project, "path": "a.txt", "line": 1, "text": "x"}]

    monkeypatch.setattr(workerapi.trees, "of", Tree)
    monkeypatch.setattr(workerapi, "resolve", lambda *_: Selection(None, ()))
    monkeypatch.setattr(workerapi.textsearch, "grep", grep)
    body = {"projects": ["alpha", "beta"], "pattern": "x"}
    answer = client.post("/grep", headers=AUTH, json=body)
    assert answer.json() == {
        "matches": [{"project": "beta", "path": "a.txt", "line": 1, "text": "x"}],
        "truncated": False,
        "unavailable": ["alpha"],
        "not_reached": [],
    }


def test_a_search_names_the_trees_nobody_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No match in a tree whose agent is away is not the same as not there."""

    class Tree:
        def __init__(self, project: str) -> None:
            self.project = project

        def available(self) -> bool:
            return self.project == "alpha"

    monkeypatch.setattr(workerapi.trees, "of", Tree)
    monkeypatch.setattr(workerapi, "resolve", lambda *_: Selection(None, ()))
    monkeypatch.setattr(workerapi.textsearch, "grep", lambda *_, **__: [])
    body = {"projects": ["alpha", "beta"], "pattern": "x"}
    answer = client.post("/grep", headers=AUTH, json=body)
    assert answer.json() == {
        "matches": [],
        "truncated": False,
        "unavailable": ["beta"],
        "not_reached": [],
    }


def test_a_body_that_does_not_read_is_answered_with_where_and_not_what(
    client: TestClient,
) -> None:
    """Neither the decoder's words nor the value sent come back."""
    headers = {**AUTH, "content-type": "application/json"}
    broken = client.post("/embed", headers=headers, content="{")
    assert broken.status_code == 422
    assert "Expecting" not in broken.text and "JSON decode" not in broken.text
    assert "error id" in broken.json()["detail"]
    wrong = client.post("/embed", headers=AUTH, json={"text": ["MARKER"]})
    assert wrong.status_code == 422
    assert "MARKER" not in wrong.text and "valid string" not in wrong.text
    assert wrong.json()["fields"] == ["body.text"]
    assert wrong.json()["detail"].startswith("the request is not valid (error id ")


def test_a_number_or_a_name_past_any_bound_is_refused_as_one(
    client: TestClient,
) -> None:
    """Never a 500 from the queue or a 503 from the driver."""
    huge = "9" * 30
    for path in (
        f"/jobs?offset={huge}",
        f"/jobs/{huge}",
        f"/jobs/{huge}/files",
        f"/content?project={'a' * 300}&path=a.py",
        f"/content?project=alpha&path={'a' * 5000}",
    ):
        assert client.get(path, headers=AUTH).status_code == 422, path
    body = {"text": "x", "project": "a" * 300}
    assert client.post("/embed", headers=AUTH, json=body).status_code == 422


def test_a_project_being_described_again_does_not_read_as_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old summaries are still there, so the graph alone says all is done."""
    level = {"total": 5, "described": 5, "manual": 1, "skipped": 0}
    stored = {
        "files": 10,
        "described": 8,
        "manual": 2,
        "skipped": 0,
        "levels": {"directories": level, "entities": {**level, "described": 1}},
    }
    monkeypatch.setattr(workerapi.stats, "read", lambda *_: stored)
    waiting = {"files": 3, "directories": 0, "entities": 2}
    monkeypatch.setattr(workerapi.jobs, "waiting_by_level", lambda _: waiting)
    now = workerapi.summary_coverage_now("alpha", 7)
    assert (now["described"], now["waiting"]) == (5, 3)
    assert now["levels"]["directories"]["described"] == 4
    assert now["levels"]["entities"]["described"] == 1
    assert workerapi.summary_coverage_now("alpha", None)["described"] == 8


@pytest.mark.parametrize("path", ["/summaries", "/embeddings"])
def test_only_a_reader_of_the_gauges_keeps_them_fresh(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Every page polls the servers for its lamps, and that costs no count."""
    monkeypatch.setattr(workerapi, "list_readable_projects", lambda cursor: [])
    assert client.get(f"{path}?gauges=false", headers=AUTH).status_code == 200
    assert not queue.gauges_watched()
    assert client.get(path, headers=AUTH).status_code == 200
    assert queue.gauges_watched()

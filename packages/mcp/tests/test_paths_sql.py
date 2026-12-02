"""The search of names and paths on a real database.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Everything is written in a transaction that is rolled back.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import psycopg2
import pytest
from psycopg2.extras import execute_values

from enggraph.core import db
from enggraph.mcp import paths

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]

ORGANIZATION = "named-org"
FILES = {
    "named-one": [
        "README.md",
        "data/nodes/web-07.example.com.yaml",
        "modules/gateway/init.pp",
        "modules/gateway/gateway.conf.erb",
        "modules/a_b/100%.txt",
        "modules/axb/1000.txt",
        "config/.env.example",
        "credentials/web-07.txt",
        *[f"live/stack-{at:02d}/terragrunt.hcl" for at in range(21)],
        *[f"many/part-{at:02d}.md" for at in range(21)],
        "other/part.md",
    ],
    "named-two": ["src/web_07_example_com.py", "src/gateway.py"],
}


@pytest.fixture(scope="module")
def session() -> Iterator[db.Session]:
    """Lend a database holding two projects and an organization of one."""
    conn = psycopg2.connect(DATABASE_URL)
    rows = []
    for project, files in FILES.items():
        folders = {"./"}
        for path in files:
            parts = path.split("/")[:-1]
            folders |= {"/".join(parts[: at + 1]) + "/" for at in range(len(parts))}
            name = path.rsplit("/", 1)[-1]
            rows.append((project, path, name, "file", path, f"About {name}"))
            # Not a file or a directory, so it must not be found.
            rows.append((project, f"{path}::gateway()", "gateway()", "function", path))
        for one in folders:
            name = project if one == "./" else f"{one.rstrip('/').rsplit('/', 1)[-1]}/"
            rows.append((project, one, name, "directory", None))
    try:
        with conn.cursor() as cursor:
            execute_values(
                cursor,
                "INSERT INTO projects (name, root_path, type) VALUES %s",
                [(name, f"/srv/{name}", "codebase") for name in FILES]
                + [(ORGANIZATION, f"registered://{ORGANIZATION}", "organization")],
            )
            cursor.execute(
                "INSERT INTO org_members (organization, project) VALUES (%s, %s)",
                (ORGANIZATION, "named-two"),
            )
            execute_values(
                cursor,
                "INSERT INTO nodes (project, id, name, type, file_path, summary)"
                " VALUES %s",
                [(*row, None)[:6] for row in rows],
            )
        yield db.Session(conn)
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def ask(session: db.Session, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """Return a search over the two projects that answers paths and the note."""
    monkeypatch.setattr(paths.db, "query", session.query)

    def search(
        pattern: str,
        loose: bool = False,
        glob: str = "",
        named: str = "named-one",
    ) -> tuple[list[str], str | None]:
        _, answer = paths.look(named, None, paths.wanted(pattern, loose, glob))
        return [row["path"] for row in answer["paths"]], answer.get("paths_note")

    return search


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("web-07.example.com", ["data/nodes/web-07.example.com.yaml"]),
        ("GATEWAY", ["modules/gateway/", "modules/gateway/gateway.conf.erb"]),
        ("modules/gateway/i", ["modules/gateway/init.pp"]),
        ("nodes/", ["data/nodes/", "data/nodes/web-07.example.com.yaml"]),
        ("a_b", ["modules/a_b/"]),
        ("100%", ["modules/a_b/100%.txt"]),
        ("env.example", []),
        ("named-one", []),
        ("nosuchname", []),
    ],
)
def test_a_pattern_is_found_in_names_or_in_paths(
    ask: Any,  # noqa: ANN401
    pattern: str,
    expected: list[str],
) -> None:
    """Letters match as written, and a denied name or the root never does."""
    assert ask(pattern) == (expected, None)


def test_what_separates_the_words_can_differ(ask: Any) -> None:  # noqa: ANN401
    """`loose` reads them as the search of the text does."""
    found = ["data/nodes/web-07.example.com.yaml"]
    assert ask("web_07_example_com") == ([], None)
    assert ask("web_07_example_com", loose=True) == (found, None)


def test_a_glob_keeps_files_alone(ask: Any) -> None:  # noqa: ANN401
    """Directories go, and the files are narrowed by the glob."""
    found = ["modules/gateway/gateway.conf.erb", "modules/gateway/init.pp"]
    assert ask("modules/gateway", glob="**/gateway/*") == (found, None)
    assert ask("modules/gateway", glob="!*.erb") == (found[1:], None)
    last = ["live/stack-20/terragrunt.hcl"]
    assert ask("terragrunt.hcl", glob="live/stack-{20,99}/**") == (last, None)


def test_past_the_limit_the_whole_matches_stay(ask: Any) -> None:  # noqa: ANN401
    """A name without its extension and the end of a path are whole."""
    assert ask("part") == (["other/part.md"], paths.SOME_NOTE)
    assert ask("part", loose=True) == (["other/part.md"], paths.SOME_NOTE)
    assert ask("many/") == (["many/"], paths.SOME_NOTE)
    assert ask("live/") == (["live/"], paths.SOME_NOTE)


def test_too_many_files_of_one_name_list_nothing(ask: Any) -> None:  # noqa: ANN401
    """None of the 21 is nearer than the others."""
    assert ask("terragrunt.hcl") == ([], paths.MANY_NOTE)


def test_an_organization_searches_its_members(ask: Any) -> None:  # noqa: ANN401
    """Only the projects of the scope are searched."""
    assert ask("gateway", named=ORGANIZATION) == (["src/gateway.py"], None)
    assert ask("init.pp", named=ORGANIZATION) == ([], None)


def test_the_scope_lists_its_projects_without_a_name_search(
    session: db.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search with a regex still needs its projects."""
    monkeypatch.setattr(paths.db, "query", session.query)
    assert paths.look(ORGANIZATION, None, None)[0] == ["named-two"]

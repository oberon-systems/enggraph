"""Tests for the files and directories search_text finds by name or path."""

from __future__ import annotations

import re
from typing import Any

import pytest

from enggraph.mcp import handlers, paths

FILES = [
    "README.md",
    "infra/circuits/web/config.yaml",
    "infra/circuits/web/main.tf",
    "infra/modules/compute/main.tf",
    "src/auth/service.ts",
    "src/config.ts",
    "src/payments/service.ts",
    "src/users/repository.ts",
    "worker/__init__.py",
    "worker/queue/__init__.py",
]
TS = [one for one in FILES if one.endswith(".ts")]


def kept(glob: str) -> list[str]:
    """Return the files a glob keeps."""
    rule = paths.glob_rule(glob)
    if rule is None:
        return []
    operator, regex = rule
    return [one for one in FILES if bool(re.search(regex, one)) is (operator == "~")]


# What a host agent kept for these globs over the eval corpus.
@pytest.mark.parametrize(
    ("glob", "expected"),
    [
        ("*.ts", TS),
        ("src/**", TS),
        ("**/*.ts", TS),
        ("config.yaml", ["infra/circuits/web/config.yaml"]),
        ("/README.md", ["README.md"]),
        ("/service.ts", []),
        ("infra", []),
        ("infra/", []),
        ("infra/*", []),
        ("!**/*.ts", [one for one in FILES if one not in TS]),
        ("!src", [one for one in FILES if one not in TS]),
        ("!src/", [one for one in FILES if one not in TS]),
        ("**/{auth,users}/*.ts", ["src/auth/service.ts", "src/users/repository.ts"]),
        ("src/[ap]*/service.ts", ["src/auth/service.ts", "src/payments/service.ts"]),
        ("src/[!a]*/service.ts", ["src/payments/service.ts"]),
        ("worker/*/__init__.py", ["worker/queue/__init__.py"]),
        ("worker/**/__init__.py", ["worker/__init__.py", "worker/queue/__init__.py"]),
        (
            "**/circuits/**/main.tf",
            ["infra/circuits/web/main.tf"],
        ),
        ("src/config.?s", ["src/config.ts"]),
        ("src/config\\.ts", ["src/config.ts"]),
        ("**", FILES),
        ("# a comment", FILES),
        ("src/[a", []),
        ("src/{auth", []),
        ("src/auth}", []),
        ("src/[z-a]", []),
        ("src\\", []),
    ],
)
def test_a_glob_keeps_the_files_the_agent_keeps(glob: str, expected: list[str]) -> None:
    """The same rules as one gitignore line, and a bad glob keeps nothing."""
    assert kept(glob) == expected


@pytest.mark.parametrize(
    ("path", "denied"),
    [
        ("config/.env", True),
        ("config/.env.local", True),
        ("keys/server.PEM", True),
        ("home/id_rsa.pub", True),
        ("credentials/readme.md", True),
        ("src/environment.ts", False),
        ("docs/pem.md", False),
    ],
)
def test_a_name_the_agent_never_opens_is_denied(path: str, denied: bool) -> None:
    """As in the search of the text, a denied directory hides what is below it."""
    assert bool(re.search(paths.DENIED, path, re.IGNORECASE)) is denied


def test_the_wildcards_of_a_pattern_are_letters() -> None:
    """A percent sign or an underscore finds only itself."""
    asked = paths.wanted("100%_done", False, "")
    assert asked is not None
    assert asked.params[0] == r"%100\%\_done%"
    assert asked.some == "n.name ILIKE $3"


def test_a_slash_searches_the_path() -> None:
    """Without one the pattern is part of a name."""
    asked = paths.wanted("tf/rds", False, "")
    assert asked is not None
    assert asked.some.startswith("COALESCE(n.file_path, n.id) ILIKE")


@pytest.mark.parametrize(
    ("pattern", "loose", "glob"),
    [("/", False, ""), ("x" * 256, False, ""), ("-_-", True, ""), ("a", False, "b/")],
)
def test_what_no_path_can_match_is_not_asked(
    pattern: str, loose: bool, glob: str
) -> None:
    """There is nothing to search for, or no file to keep."""
    assert paths.wanted(pattern, loose, glob) is None


def hit(path: str, whole: bool = False, project: str = "alpha") -> dict[str, Any]:
    """Return a row as the statement returns it."""
    return {
        "project": project,
        "type": "directory" if path.endswith("/") else "file",
        "id": path,
        "path": path,
        "summary": None,
        "summary_source": "auto",
        "whole": whole,
    }


class Asked:
    """A database that answers one list of hits after another."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        """Take the hits of each statement."""
        self.answers = list(answers)

    def query(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        """Answer the next statement."""
        return [{"projects": ["alpha", "beta"], "hits": self.answers.pop(0)}]


def looked(
    monkeypatch: pytest.MonkeyPatch, *answers: list[dict[str, Any]]
) -> dict[str, Any]:
    """Look for a name in a database that answers these hits."""
    database = Asked(*answers)
    monkeypatch.setattr(paths.db, "query", database.query)
    projects, answer = paths.look(None, None, paths.wanted("rds", False, ""))
    assert projects == ["alpha", "beta"]
    assert database.answers == []
    return answer


def test_up_to_the_limit_every_match_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole matches come first, and no note is needed."""
    hits = [hit(f"a/rds-{at:02d}.tf") for at in range(19)] + [hit("z/rds/", True)]
    answer = looked(monkeypatch, hits)
    assert [row["path"] for row in answer["paths"]][:2] == ["z/rds/", "a/rds-00.tf"]
    assert len(answer["paths"]) == 20
    assert "paths_note" not in answer


def test_past_the_limit_only_whole_matches_are_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list is never cut, so the parts are left out and a note says so."""
    many = [hit(f"a/rds-{at:02d}.tf") for at in range(21)]
    whole = [hit("b/rds/", True), hit("a/rds.tf", True)]
    answer = looked(monkeypatch, many, whole)
    assert [row["path"] for row in answer["paths"]] == ["a/rds.tf", "b/rds/"]
    assert answer["paths_note"] == paths.SOME_NOTE


@pytest.mark.parametrize("whole", [0, 21])
def test_no_or_too_many_whole_matches_list_nothing(
    monkeypatch: pytest.MonkeyPatch, whole: int
) -> None:
    """Twenty rows out of hundreds of one name would be chosen at random."""
    many = [hit(f"{at:02d}/rds.tf", True) for at in range(21)]
    answer = looked(monkeypatch, many, many[:whole])
    assert answer == {"paths": [], "paths_note": paths.MANY_NOTE}


def test_an_empty_summary_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A summary comes with where it is from, and is absent otherwise."""
    told = {**hit("a.tf"), "summary": "A stack.", "summary_source": "llm"}
    answer = looked(monkeypatch, [told, hit("b.tf")])
    assert answer["paths"][0]["summary_source"] == "llm"
    assert set(answer["paths"][1]) == {"project", "type", "id", "path"}


def grepped(monkeypatch: pytest.MonkeyPatch, **args: Any) -> tuple[str, list[Any]]:  # noqa: ANN401
    """Call the tool with stand-ins, and return its answer and what was looked for."""
    asked: list[Any] = []

    def look(
        named: str | None, kind: str | None, wanted: paths.Wanted | None
    ) -> tuple[list[str], dict[str, Any]]:
        asked.append(wanted)
        return ["alpha"], {"paths": []}

    monkeypatch.setattr(handlers.paths, "look", look)
    monkeypatch.setattr(
        handlers,
        "grep_trees",
        lambda ask: {
            "matches": [],
            "truncated": False,
            "unavailable": [],
            "not_reached": [],
        },
    )
    answer = handlers.search_text({"pattern": "web", "project": "*", **args}, None)
    return answer["content"][0]["text"], asked


def test_a_regex_searches_no_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its answer has no paths, because none were looked for."""
    text, asked = grepped(monkeypatch, regex=True)
    assert asked == [None]
    assert '"paths"' not in text


@pytest.mark.parametrize("args", [{}, {"loose": True}, {"loose": True, "regex": True}])
def test_text_and_loose_text_search_names(
    monkeypatch: pytest.MonkeyPatch, args: dict[str, bool]
) -> None:
    """`loose` wins over `regex`, as it does in the search of the text."""
    text, asked = grepped(monkeypatch, **args)
    assert asked[0] is not None
    assert '"paths": []' in text

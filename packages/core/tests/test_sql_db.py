"""The indexer's SQL, run against a migrated schema.

Skipped unless EVAL_DATABASE_URL names a throwaway database (`make eval-up`).
Every statement is prepared, and the embedding queue is driven end to end
inside a transaction that is rolled back, over the in-process Valkey.
"""

from __future__ import annotations

import ast
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg2
import pytest
from psycopg2.extensions import connection as Connection
from psycopg2.extensions import cursor as Cursor

from enggraph.core import (
    db,
    embedjobs,
    gitlinks,
    hierarchy,
    jobs,
    owedwork,
    queue,
    storage,
)
from enggraph.core.config import EMBED_DIM
from enggraph.core.nodetext import ENTITY, FILE, Node

DATABASE_URL = os.environ.get("EVAL_DATABASE_URL")
PACKAGES = Path(__file__).resolve().parents[2]
BACKUP = PACKAGES.parent / "scripts" / "backup.sh"
STATEMENT = re.compile(r"^\s*(SELECT|WITH|INSERT|UPDATE|DELETE)\s")
PLACEHOLDER = re.compile(r"%\((\w+)\)s|%s|%%")
# Values are inlined by psycopg2, so a bare placeholder can be untypeable for
# PREPARE while being fine at runtime; those are skipped, not failed.
UNTYPEABLE = {"42P18", "42725"}

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(DATABASE_URL is None, reason="EVAL_DATABASE_URL is not set"),
]


def statements() -> list[tuple[str, str]]:
    """Every literal SQL statement in the package, as (location, text)."""
    found = []
    for path in sorted(PACKAGES.glob("*/src/**/*.py")):
        # A revision is run once by the migration, not prepared by a service.
        if "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        # An f-string fragment is half a statement; only whole literals count.
        fragments = {
            id(part)
            for joined in ast.walk(tree)
            if isinstance(joined, ast.JoinedStr)
            for part in joined.values
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and id(node) not in fragments
                and isinstance(node.value, str)
                and STATEMENT.match(node.value)
            ):
                found.append((f"{path.name}:{node.lineno}", node.value))
    return found


def numbered(sql: str) -> str:
    """Rewrite psycopg2 placeholders into the $n form PREPARE takes."""
    names: dict[str, int] = {}
    count = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        if match.group(0) == "%%":
            return "%"
        name = match.group(1)
        if name is not None and name in names:
            return f"${names[name]}"
        count += 1
        if name is not None:
            names[name] = count
        return f"${count}"

    return PLACEHOLDER.sub(replace, sql).rstrip().rstrip(";")


@pytest.fixture(scope="module")
def connection() -> Iterator[Connection]:
    """One connection to the eval database for the module."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def cursor(connection: Connection) -> Iterator[Cursor]:
    """Yield a cursor, rolling back and deallocating afterwards."""
    cur = connection.cursor()
    try:
        yield cur
    finally:
        connection.rollback()
        cur.execute("DEALLOCATE ALL;")
        connection.rollback()
        cur.close()


def enqueue(cursor: Cursor, project: str, model: str) -> int:
    """Queue what a project owes, as a tick of the embedding loop does."""
    embedjobs.fill_owed(cursor, project, model)
    return embedjobs.enqueue_owed(cursor, project, model)


def embed(cursor: Cursor, task: dict[str, str]) -> None:
    """Write the vectors of one claimed file, as the embedding loop does."""
    storage.replace_file_embeddings(
        cursor,
        task["project"],
        task["file_path"],
        task["content_hash"],
        "model-a",
        [(0, 1, 3, "body", [0.1] * EMBED_DIM)],
    )
    owedwork.file_embedded(
        cursor, task["project"], task["file_path"], task["content_hash"]
    )
    embedjobs.finish(task)


def test_statements_are_found() -> None:
    """The collector sees the package's SQL at all."""
    assert len(statements()) > 30


@pytest.mark.parametrize(("where", "sql"), statements())
def test_statement_prepares(cursor: Cursor, where: str, sql: str) -> None:
    """Every literal statement parses and resolves against the schema."""
    try:
        cursor.execute(f"PREPARE checked AS {numbered(sql)}")
    except psycopg2.Error as error:
        if error.pgcode in UNTYPEABLE:
            pytest.skip(f"{where}: placeholder types need values")
        raise AssertionError(f"{where}: {error}") from error


def test_queue_reaches_full_coverage(cursor: Cursor) -> None:
    """Every file is queued, embedded and counted, hashed or not."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "src/hashed.py", "hashed")
    storage.upsert_file_hash(cursor, project, "src/hashed.py", "abc", "r1")
    # No hash: the case the queue once could never pick up.
    storage.upsert_file_node(cursor, project, "src/unhashed.py", "unhashed")

    assert enqueue(cursor, project, "model-a") == 2
    assert enqueue(cursor, project, "model-a") == 0

    tasks = embedjobs.claim([project], 10, 60)
    assert sorted(task["file_path"] for task in tasks) == [
        "src/hashed.py",
        "src/unhashed.py",
    ]
    assert embedjobs.queue_depth(project)["running"] == 2

    for task in tasks:
        embed(cursor, task)

    coverage = storage.embedding_coverage(cursor, "model-a", {})[project]
    assert coverage["files"] == coverage["indexed_files"] == 2
    assert coverage["chunks"] == 2
    assert embedjobs.queue_depth(project)["done"] == 2
    assert enqueue(cursor, project, "model-a") == 0


def test_model_switch_requeues(cursor: Cursor) -> None:
    """A new model makes finished files work again."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "src/a.py", "a")
    enqueue(cursor, project, "model-a")
    for task in embedjobs.claim([project], 10, 60):
        embedjobs.finish(task)

    assert enqueue(cursor, project, "model-b") == 1


def test_chunker_revision_requeues(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunks cut by an older chunker make the file work again."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "src/a.py", "a")
    enqueue(cursor, project, "model-a")
    for task in embedjobs.claim([project], 10, 60):
        embed(cursor, task)
    assert enqueue(cursor, project, "model-a") == 0

    monkeypatch.setattr(embedjobs, "CHUNKER_REVISION", embedjobs.CHUNKER_REVISION + 1)
    assert enqueue(cursor, project, "model-a") == 1


def test_a_constant_cuts_no_entity_and_is_owed_no_summary(cursor: Cursor) -> None:
    """Constants and fields carry a line, yet only symbols are entities."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "a.py", "a")
    for key, kind in (
        ("run()@L1", "function"),
        ("LIMIT@L5", "constant"),
        (".port@L7", "field"),
    ):
        storage.upsert_extracted_node(
            cursor, project, f"a.py::{key}", key.split("@")[0], kind, "a.py", "", {}
        )
    run = ("a.py::run()@L1", "a.py")
    assert storage.entity_lines(cursor, project, "a.py") == [(run[0], 1)]
    assert [line for line, _ in storage.entity_starts(cursor, project, "a.py")] == [1]
    assert storage.list_entities_without_llm_summary(cursor, project) == [run]
    jobs.fill_owed(cursor, project)
    assert jobs.owed_entities(cursor, project, False, ("", ""), 10) == [run]


def test_a_model_summary_is_owed_again_once_its_file_changed(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its file and what that holds, but not what a person wrote or another file."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    monkeypatch.setattr(jobs.nodetext, "read", lambda *_: ("text", ""))
    run = {"name": "run", "type": "function", "line": "3", "end_line": "9"}
    paths = ["a.sh", "b.sh", "own.sh"]
    for path in paths:
        storage.upsert_file_node(cursor, project, path, path)
        storage.upsert_file_hash(cursor, project, path, "1" * 32, "r")
    storage.upsert_entity_node(cursor, project, "a.sh", run)
    cursor.execute(
        'UPDATE nodes SET metadata = metadata || \'{"summary_source": "manual"}\''
        " WHERE project = %s AND id = 'own.sh';",
        (project,),
    )

    def owed() -> list[str]:
        start = ("", "")
        files = jobs.owed_files(cursor, project, False, start, 10)
        entities = jobs.owed_entities(cursor, project, False, start, 10)
        return [node_id for node_id, _ in [*files, *entities]]

    def describe() -> None:
        nodes = [
            Node(one, kind, one.partition("::")[0])
            for one, kind in (("a.sh", FILE), ("b.sh", FILE), ("a.sh::run", ENTITY))
        ]
        jobs.note_hashes(cursor, project, nodes)
        for node in nodes:
            text = "Builds the release image and pushes it."
            assert jobs.apply_summary(cursor, project, node, text, "d")[0]

    assert owed() == ["a.sh", "b.sh", "a.sh::run"]
    describe()
    assert owed() == []
    storage.upsert_file_hash(cursor, project, "a.sh", "2" * 32, "r")
    storage.upsert_file_hash(cursor, project, "own.sh", "2" * 32, "r")
    assert owed() == ["a.sh", "a.sh::run"]
    describe()
    assert owed() == []


def test_a_summary_of_a_text_read_before_the_last_index_is_owed(
    cursor: Cursor,
) -> None:
    """The file moved while the model answered, so the answer is already old."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "a.sh", "a")
    storage.upsert_file_hash(cursor, project, "a.sh", "1" * 32, "r")
    node = Node("a.sh", FILE, "a.sh")
    jobs.note_hashes(cursor, project, [node])
    storage.upsert_file_hash(cursor, project, "a.sh", "2" * 32, "r")
    jobs.apply_summary(cursor, project, node, "Builds the release image.", "d")
    assert jobs.owed_files(cursor, project, False, ("", ""), 10) == [("a.sh", "a.sh")]


def test_a_summary_older_than_the_hash_is_owed_once_its_file_changes(
    cursor: Cursor,
) -> None:
    """An unchanged file is left alone, however old its summary is."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "a.sh", "a")
    storage.upsert_file_hash(cursor, project, "a.sh", "1" * 32, "r")
    assert storage.save_llm_summary(cursor, project, "a.sh", "Builds an image.")
    storage.upsert_file_hash(cursor, project, "a.sh", "1" * 32, "r")
    assert jobs.owed_files(cursor, project, False, ("", ""), 10) == []
    assert storage.summary_coverage(cursor, [project])[project]["described"] == 1
    storage.upsert_file_hash(cursor, project, "a.sh", "2" * 32, "r")
    assert jobs.owed_files(cursor, project, False, ("", ""), 10) == [("a.sh", "a.sh")]
    assert storage.summary_coverage(cursor, [project])[project]["described"] == 0


def test_an_entity_its_parser_spanned_is_owed_a_summary(cursor: Cursor) -> None:
    """A shell function names no line in its id, so its node keeps the lines."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "run.sh", "run")
    spanned = {"name": "write_env", "type": "function", "line": "3", "end_line": "9"}
    storage.upsert_entity_node(cursor, project, "run.sh", spanned)
    storage.upsert_entity_node(
        cursor, project, "run.sh", {"name": "main", "type": "function"}
    )
    node = ("run.sh::write_env", "run.sh")
    assert storage.entity_lines(cursor, project, "run.sh") == [(node[0], 3)]
    assert storage.entity_end(cursor, project, node[0]) == 9
    assert storage.entity_end(cursor, project, "run.sh::main") is None
    assert storage.list_entities_without_llm_summary(cursor, project) == [node]
    jobs.fill_owed(cursor, project)
    assert jobs.owed_entities(cursor, project, False, ("", ""), 10) == [node]

    storage.upsert_entity_node(
        cursor, project, "run.sh", {"name": "write_env", "type": "function"}
    )
    assert storage.entity_lines(cursor, project, "run.sh") == []


def test_a_file_read_again_is_refreshed_without_the_rest_of_its_project(
    cursor: Cursor,
) -> None:
    """Its new entities take its community, and only its nodes get words."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "run.sh", "Runs alpha.")
    storage.upsert_file_node(cursor, project, "other.sh", "Runs beta.")
    storage.store_communities(cursor, project, {4: ["run.sh"], 5: ["other.sh"]})
    storage.upsert_entity_node(
        cursor, project, "run.sh", {"name": "main", "type": "function"}
    )
    assert storage.inherit_communities(cursor, project, ["run.sh"]) == 1
    cursor.execute(
        "SELECT metadata ->> 'community' FROM nodes WHERE project = %s AND id = %s;",
        (project, "run.sh::main"),
    )
    assert cursor.fetchone() == ("4",)

    assert storage.refresh_file_summary_words(cursor, project, ["run.sh"], []) == 2
    cursor.execute(
        "SELECT node_id FROM summary_words WHERE project = %s ORDER BY 1;",
        (project,),
    )
    assert [row[0] for row in cursor.fetchall()] == ["run.sh"]


def marked(cursor: Cursor, project: str, name: str) -> list[str]:
    """Return the items a project owes one queue."""
    return [row.item for row in owedwork.owed(cursor, project, name)]


def clear_marks(cursor: Cursor, project: str) -> None:
    """Drop everything a project owes, as if every queue had drained."""
    cursor.execute("DELETE FROM owed_work WHERE project = %s;", (project,))


def test_an_indexed_file_owes_every_queue_and_only_what_changed(
    cursor: Cursor,
) -> None:
    """A file parsed again at one hash is owed summaries, but no file vectors."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "src/a.py", "a")
    storage.upsert_file_hash(cursor, project, "src/a.py", "1" * 32, "r1")
    assert marked(cursor, project, owedwork.SUMMARY) == ["src/", "src/a.py"]
    assert marked(cursor, project, owedwork.SUMMARY_VECTORS) == ["src/a.py"]
    (row,) = owedwork.owed(cursor, project, owedwork.FILE_VECTORS)
    assert (row.item, row.content_hash) == ("src/a.py", "1" * 32)

    clear_marks(cursor, project)
    storage.upsert_file_hash(cursor, project, "src/a.py", "1" * 32, "r2")
    assert marked(cursor, project, owedwork.FILE_VECTORS) == []
    assert "src/a.py" in marked(cursor, project, owedwork.SUMMARY)


def test_a_file_embedded_at_an_older_hash_is_still_owed(cursor: Cursor) -> None:
    """It changed while the server answered, so the answer is already old."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_hash(cursor, project, "a.py", "1" * 32, "r")
    storage.upsert_file_hash(cursor, project, "a.py", "2" * 32, "r")
    owedwork.file_embedded(cursor, project, "a.py", "1" * 32)
    assert marked(cursor, project, owedwork.FILE_VECTORS) == ["a.py"]
    owedwork.file_embedded(cursor, project, "a.py", "2" * 32)
    assert marked(cursor, project, owedwork.FILE_VECTORS) == []


def test_a_mark_made_again_outlives_the_settling_of_the_first(cursor: Cursor) -> None:
    """What was read as done was judged before the second change."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    owedwork.mark(cursor, project, owedwork.SUMMARY, ["a.py", "b.py"])
    seen = [
        (row.item, row.marked_at)
        for row in owedwork.owed(cursor, project, owedwork.SUMMARY)
    ]
    owedwork.mark(cursor, project, owedwork.SUMMARY, ["b.py"])
    owedwork.settle(cursor, project, owedwork.SUMMARY, seen)
    assert marked(cursor, project, owedwork.SUMMARY) == ["b.py"]
    owedwork.postpone(cursor, project, owedwork.SUMMARY, ["b.py"], 60)
    assert not owedwork.owes(cursor, project, owedwork.SUMMARY)


def test_summaries_are_owed_up_to_the_root_and_then_nothing_is(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A described file owes the listing above it, one level at a time."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    monkeypatch.setattr(jobs.nodetext.sources, "read", lambda *_, **__: ("text", ""))
    storage.upsert_file_node(cursor, project, "src/a.sh", "a")
    storage.upsert_file_hash(cursor, project, "src/a.sh", "1" * 32, "r")
    hierarchy.rebuild(cursor, project)
    jobs.fill_owed(cursor, project)

    def describe(text: str) -> list[str]:
        """Describe everything owed, round by round; return what was."""
        done: list[str] = []
        for _ in range(5):
            jobs.settle_owed(cursor, project)
            owed = jobs.owed_nodes(cursor, project, False)
            for node_id, kind, path, _ in sorted(owed, key=lambda one: one[3]):
                node = Node(node_id, kind, path)
                jobs.note_hashes(cursor, project, [node])
                shown, _ = jobs.nodetext.read(cursor, project, node, 0)
                digest = jobs.content_key(shown)
                jobs.apply_summary(cursor, project, node, text, digest)
                done.append(node_id)
            if not owed:
                break
        return done

    assert describe("Builds the release image.") == ["src/a.sh", "src/", "./"]
    assert marked(cursor, project, owedwork.SUMMARY) == []
    storage.upsert_file_hash(cursor, project, "src/a.sh", "2" * 32, "r")
    assert describe("Pushes the release image.") == ["src/a.sh", "src/", "./"]
    assert marked(cursor, project, owedwork.SUMMARY) == []

    storage.upsert_file_node(cursor, project, "src/b.sh", "b")
    storage.upsert_file_node(cursor, project, "c.sh", "c")
    hierarchy.rebuild(cursor, project)
    clear_marks(cursor, project)
    storage.prune_missing_files(cursor, project, ["src/a.sh", "c.sh"])
    assert marked(cursor, project, owedwork.SUMMARY) == ["src/"]


def test_a_summary_vector_is_owed_until_it_is_written(cursor: Cursor) -> None:
    """The mark of a file stands for every summary the file holds."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "a.py", "Runs alpha.")
    storage.upsert_extracted_node(
        cursor, project, "a.py::run()@L3", "run()", "function", "a.py", "Runs.", {}
    )
    rows = [("a.py", "Runs alpha.", 0, "a.py"), ("a.py::run()@L3", "Runs.", 3, "a.py")]
    assert storage.summaries_owed(cursor, project, "model-a", ["a.py"]) == rows
    assert storage.fill_owed_summary_vectors(cursor, project, "model-a") == 2
    assert owedwork.filled(cursor, project, owedwork.SUMMARY_VECTORS, "model-a")
    assert not owedwork.filled(cursor, project, owedwork.SUMMARY_VECTORS, "model-b")
    storage.replace_summary_embedding(
        cursor, project, "a.py", "Runs alpha.", "model-a", 0, [0.1] * EMBED_DIM
    )
    assert storage.summaries_owed(cursor, project, "model-a", ["a.py"]) == rows[1:]


def test_failure_sets_the_skip_bit(cursor: Cursor) -> None:
    """A spent file is skipped until retried."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "src/bad.py", "bad")
    enqueue(cursor, project, "model-a")

    (task,) = embedjobs.claim([project], 10, 60)
    embedjobs.fail(cursor, task, "boom", max_attempts=1)

    assert embedjobs.queue_depth(project)["failed"] == 1
    coverage = storage.embedding_coverage(cursor, "model-a", {}, [project])
    assert list(coverage) == [project]
    assert coverage[project]["skipped"] == 1
    assert list(storage.summary_coverage(cursor, [project])) == [project]
    assert queue.owed_recounts()[0] == {project}
    assert enqueue(cursor, project, "model-a") == 0
    assert embedjobs.retry_failed(cursor, project) == 1
    assert enqueue(cursor, project, "model-a") == 1
    assert embedjobs.queue_depth(project)["pending"] == 1


def test_project_links_join_one_provider_only(cursor: Cursor) -> None:
    """One other provider links a name; a manual export outlives a run."""
    suffix = uuid.uuid4().hex[:8]
    alpha, beta, gamma = (f"{name}-{suffix}" for name in ("alpha", "beta", "gamma"))
    for project in (alpha, beta, gamma):
        storage.ensure_project(cursor, project, f"/srv/{project}")

    storage.replace_project_links(
        cursor,
        alpha,
        [("image", f"worker-{suffix}", "worker/"), ("npm", f"api-{suffix}", "./")],
        [],
    )
    cursor.execute(
        "INSERT INTO provided_names (project, kind, name, node_id, origin) "
        "VALUES (%s, 'image', %s, './', 'manual');",
        (alpha, f"built-by-ci-{suffix}"),
    )
    storage.replace_project_links(cursor, gamma, [("npm", f"api-{suffix}", "./")], [])
    storage.replace_project_links(
        cursor,
        beta,
        [],
        [
            ("image", f"worker-{suffix}", "compose.yml::service.job", "uses_image"),
            ("image", f"built-by-ci-{suffix}", "compose.yml::service.ci", "uses_image"),
            ("npm", f"api-{suffix}", "package.json", "depends_on"),
        ],
    )
    # A second run of alpha must keep the export declared by hand.
    storage.replace_project_links(
        cursor,
        alpha,
        [("image", f"worker-{suffix}", "worker/"), ("npm", f"api-{suffix}", "./")],
        [],
    )

    cursor.execute(
        "SELECT name, target_project, target_id FROM project_links "
        "WHERE source_project = %s ORDER BY name;",
        (beta,),
    )
    assert cursor.fetchall() == [
        (f"built-by-ci-{suffix}", alpha, "./"),
        (f"worker-{suffix}", alpha, "worker/"),
    ]
    assert storage.count_project_links(cursor, beta) == (2, 1)

    storage.replace_project_links(cursor, alpha, [("npm", f"api-{suffix}", "./")], [])
    assert storage.count_project_links(cursor, beta) == (1, 1)


def test_no_table_holds_a_foreign_key(cursor: Cursor) -> None:
    """Tables refer to each other by value; the code does what a cascade did."""
    cursor.execute(
        "SELECT table_name, constraint_name FROM information_schema.table_constraints"
        " WHERE constraint_type = 'FOREIGN KEY' AND table_schema = current_schema();"
    )
    assert cursor.fetchall() == []


def test_the_name_and_id_indexes_of_nodes_hold_the_project(cursor: Cursor) -> None:
    """The two that held every project together are gone."""
    cursor.execute(
        "SELECT indexname FROM pg_indexes"
        " WHERE schemaname = 'public' AND tablename = 'nodes'"
        "   AND indexdef LIKE '%gin_trgm_ops%' ORDER BY indexname;"
    )
    assert [row[0] for row in cursor.fetchall()] == [
        "idx_nodes_file_name_trgm",
        "idx_nodes_file_path_trgm",
        "idx_nodes_project_id_trgm",
        "idx_nodes_project_name_trgm",
    ]


def test_every_table_naming_a_project_is_dropped(cursor: Cursor) -> None:
    """A table left out of the drop would keep rows of a project that is gone."""
    cursor.execute(
        "SELECT DISTINCT c.table_name, c.column_name"
        "  FROM information_schema.columns AS c"
        "  JOIN information_schema.tables AS t USING (table_schema, table_name)"
        " WHERE c.table_schema = current_schema() AND t.table_type = 'BASE TABLE'"
        "   AND c.column_name IN"
        "       ('project', 'organization', 'source_project', 'target_project');"
    )
    found = {(str(table), str(column)) for table, column in cursor.fetchall()}
    kept = {("projects", "project"), ("index_jobs", "project")}
    assert found - kept == set(storage.PROJECT_COLUMNS)
    restore = BACKUP.read_text(encoding="utf-8")
    missing = [t for t in storage.PROJECT_TABLES if f"DELETE FROM {t} " not in restore]
    assert missing == []


def test_a_drop_leaves_no_row_behind(cursor: Cursor) -> None:
    """Every row the project had goes with it, and nothing of another project."""
    alpha, beta = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("alpha", "beta"))
    for project in (alpha, beta):
        storage.ensure_project(cursor, project, f"/srv/{project}")
        storage.upsert_file_node(cursor, project, "src/a.py", "a")
        storage.upsert_file_hash(cursor, project, "src/a.py", "abc", "r1")
        storage.replace_file_embeddings(
            cursor,
            project,
            "src/a.py",
            "abc",
            "model-a",
            [(0, 1, 3, "body", [0.1] * EMBED_DIM)],
        )
    storage.write_ignore(cursor, alpha, "*.log")
    cursor.execute(
        "INSERT INTO declared_links (source_project, target_project, relation_type)"
        " VALUES (%s, %s, 'depends_on');",
        (beta, alpha),
    )

    storage.drop_project(cursor, alpha)

    for table, column in storage.PROJECT_COLUMNS:
        cursor.execute(
            f"SELECT count(*) FROM {table} WHERE {column} = %s;",  # noqa: S608
            (alpha,),
        )
        assert cursor.fetchone() == (0,), f"{table}.{column}"
    cursor.execute("SELECT count(*) FROM chunks WHERE project = %s;", (beta,))
    assert cursor.fetchone() == (1,)


def test_a_binding_follows_a_rename_and_goes_with_a_drop(cursor: Cursor) -> None:
    """A project takes its export's binding along; the export itself stays."""
    alpha, beta = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("alpha", "beta"))
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    cursor.execute(
        "INSERT INTO project_sources (project, agent_id, export, host_path)"
        " VALUES (%s, %s, 'gamma', '/srv/gamma');",
        (alpha, str(uuid.uuid4())),
    )

    storage.rename_project(cursor, alpha, beta)
    cursor.execute("SELECT count(*) FROM project_sources WHERE project = %s;", (beta,))
    assert cursor.fetchone() == (1,)

    storage.drop_project(cursor, beta)
    cursor.execute("SELECT count(*) FROM project_sources WHERE project = %s;", (beta,))
    assert cursor.fetchone() == (0,)


def test_a_record_follows_a_rename_and_outlives_a_drop(cursor: Cursor) -> None:
    """A prompt and a roadmap, like a plan: kept by name, never taken by a drop."""
    alpha, beta = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("alpha", "beta"))
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    cursor.execute(
        "INSERT INTO prompts (id, plan_id, about, title, content)"
        " VALUES (%s, 'plan', %s, 'title', 'content');",
        (f"prompt-{alpha}", alpha),
    )

    cursor.execute(
        "INSERT INTO roadmaps (id, about, title) VALUES (%s, %s, 'title');",
        (f"roadmap-{alpha}", alpha),
    )

    storage.rename_project(cursor, alpha, beta)
    storage.drop_project(cursor, beta)

    cursor.execute("SELECT about FROM prompts WHERE id = %s;", (f"prompt-{alpha}",))
    assert cursor.fetchone() == (beta,)
    cursor.execute("SELECT about FROM roadmaps WHERE id = %s;", (f"roadmap-{alpha}",))
    assert cursor.fetchone() == (beta,)


def test_a_reference_takes_its_names_along_a_rename(cursor: Cursor) -> None:
    """The names of a reference are keyed by its id, which a rename re-scopes."""
    alpha, beta = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("alpha", "beta"))
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    cursor.execute(
        "INSERT INTO projects (name, root_path, type)"
        " VALUES ('_refs', 'refs://agent', 'refs') ON CONFLICT (name) DO NOTHING;"
    )
    cursor.execute(
        "INSERT INTO nodes (project, id, name, type, metadata)"
        " VALUES ('_refs', %s, 'panel', 'ref', jsonb_build_object('about', %s::text));",
        (f"{alpha}/panel", alpha),
    )
    cursor.execute(
        "INSERT INTO record_names (record_project, record_id, kind, name)"
        " VALUES ('_refs', %s, 'metric', 'alpha_requests_total');",
        (f"{alpha}/panel",),
    )

    renamed = storage.rename_project(cursor, alpha, beta)
    storage.drop_project(cursor, beta)

    assert renamed["refs"] == 1
    cursor.execute(
        "SELECT record_id FROM record_names WHERE record_project = '_refs'"
        " AND record_id IN (%s, %s);",
        (f"{alpha}/panel", f"{beta}/panel"),
    )
    assert cursor.fetchall() == [(f"{beta}/panel",)]


def test_a_chunk_for_a_node_that_is_gone_is_refused(cursor: Cursor) -> None:
    """What the key refused, the writer refuses: no chunk outlives its node."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    with pytest.raises(storage.NodeGone):
        storage.replace_file_embeddings(
            cursor,
            project,
            "src/gone.py",
            "abc",
            "model-a",
            [(0, 1, 3, "body", [0.1] * EMBED_DIM)],
        )


def test_an_edge_redrawn_by_another_producer_outlives_the_first(
    cursor: Cursor,
) -> None:
    """A language moving extractor keeps the edges both of them draw."""
    alpha = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    storage.upsert_file_node(cursor, alpha, "src/a.ts", "", source="code")
    symbol = "src/a.ts::Foo@L1"
    storage.upsert_extracted_node(
        cursor, alpha, symbol, "Foo", "class", "src/a.ts", "", {"source": "code"}
    )
    storage.insert_edge(
        cursor, alpha, "src/a.ts", symbol, "contains", {"source": "graphifyy"}
    )
    storage.replace_edges_from(
        cursor,
        alpha,
        "code",
        ["contains"],
        ["src/a.ts"],
        [("src/a.ts", symbol, "contains", {"weight": 1.0})],
    )
    storage.clear_producer_artifacts(cursor, alpha, "graphifyy")
    cursor.execute(
        "SELECT metadata ->> 'source' FROM edges WHERE project = %s;", (alpha,)
    )
    assert cursor.fetchall() == [("code",)]


def summary_words(cursor: Cursor, project: str) -> list[str]:
    """Return the node ids a project has summary words for."""
    cursor.execute(
        "SELECT node_id FROM summary_words WHERE project = %s ORDER BY node_id;",
        (project,),
    )
    return [str(row[0]) for row in cursor.fetchall()]


def test_summary_words_are_kept_for_what_a_search_matches(cursor: Cursor) -> None:
    """A file always, a symbol once a model or a person wrote about it."""
    alpha = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    storage.upsert_file_node(cursor, alpha, "src/a.py", "Reads the queue depth")
    storage.upsert_file_node(cursor, alpha, "src/empty.py", "")
    storage.upsert_extracted_node(
        cursor, alpha, "src/a.py::depth", "depth", "function", "src/a.py", "Doc", {}
    )

    assert storage.refresh_summary_words(cursor, alpha) == 1
    assert summary_words(cursor, alpha) == ["src/a.py"]
    cursor.execute(
        "SELECT count(*) FROM summary_words_filled WHERE project = %s;", (alpha,)
    )
    assert cursor.fetchone() == (1,)

    assert storage.save_llm_summary(cursor, alpha, "src/a.py::depth", "Counts jobs")
    assert summary_words(cursor, alpha) == ["src/a.py", "src/a.py::depth"]
    cursor.execute(
        "SELECT count(*) FROM summary_words WHERE project = %s"
        " AND words @@ to_tsquery('simple', 'jobs');",
        (alpha,),
    )
    assert cursor.fetchone() == (1,)


def test_summary_words_follow_a_summary_and_leave_with_the_node(
    cursor: Cursor,
) -> None:
    """A rewritten summary is owed again; a deleted node takes its row."""
    alpha = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    storage.upsert_file_node(cursor, alpha, "src/a.py", "Reads the queue depth")
    storage.upsert_file_node(cursor, alpha, "src/b.py", "Writes the report")
    assert storage.refresh_summary_words(cursor, alpha) == 2
    assert storage.refresh_summary_words(cursor, alpha) == 0

    storage.upsert_file_node(cursor, alpha, "src/a.py", "Reads the retry count")
    assert storage.fill_summary_words(cursor, alpha) == 1

    cursor.execute(
        "DELETE FROM nodes WHERE project = %s AND id = %s RETURNING id;",
        (alpha, "src/b.py"),
    )
    assert storage.drop_dependents(cursor, alpha) == 1
    assert summary_words(cursor, alpha) == ["src/a.py"]


def test_a_large_drop_goes_in_batches_and_misses_nothing(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One statement over every id took more memory than the database has."""
    monkeypatch.setattr(storage, "DROP_BATCH", 2)
    alpha = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    paths = [f"src/{name}.py" for name in "abcde"]
    for path in paths:
        storage.upsert_file_node(cursor, alpha, path, f"Reads {path}")
    storage.refresh_summary_words(cursor, alpha)
    cursor.execute(
        "DELETE FROM nodes WHERE project = %s AND id <> 'src/c.py' RETURNING id;",
        (alpha,),
    )
    assert storage.drop_dependents(cursor, alpha) == 4
    assert summary_words(cursor, alpha) == ["src/c.py"]
    assert storage.existing_nodes(cursor, alpha, paths) == {"src/c.py"}


def test_a_project_is_filled_a_batch_at_a_time(cursor: Cursor) -> None:
    """Recorded as filled by the batch that finds nothing more to write."""
    alpha = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, alpha, f"/srv/{alpha}")
    storage.upsert_file_node(cursor, alpha, "src/a.py", "Reads the queue depth")
    storage.upsert_file_node(cursor, alpha, "src/b.py", "Writes the report")
    cursor.execute(
        "INSERT INTO summary_words_filled (project)"
        " SELECT name FROM projects WHERE name <> %s AND NOT (name = ANY(%s))"
        " ON CONFLICT (project) DO NOTHING;",
        (alpha, list(storage.RECORD_PROJECTS)),
    )

    assert storage.advance_summary_words(cursor, 1) == (alpha, 1, False)
    assert storage.advance_summary_words(cursor, 1) == (alpha, 1, False)
    assert storage.advance_summary_words(cursor, 1) == (alpha, 0, True)
    assert storage.advance_summary_words(cursor, 1) is None


def test_the_pool_keeps_every_connection_it_opened() -> None:
    """Three lent at once come back, and are lent again instead of reopened."""
    kept = db.KeptPool(1, 3, DATABASE_URL)
    try:
        lent = [kept.getconn() for _ in range(3)]
        for conn in lent:
            kept.putconn(conn)
        again = [kept.getconn() for _ in range(3)]
        assert {id(conn) for conn in again} == {id(conn) for conn in lent}
        assert not any(conn.closed for conn in again)
        for conn in again:
            kept.putconn(conn)
        assert kept.minconn == 1
    finally:
        kept.closeall()


def test_a_prepared_statement_outlives_a_rollback() -> None:
    """What the record of prepared names rests on: a rollback keeps them."""
    conn = psycopg2.connect(DATABASE_URL)
    try:
        conn.autocommit = False
        session = db.Session(conn)
        assert session.prepared("kept_check", "SELECT $1::int + 1 AS n", [1]) == [
            {"n": 2}
        ]
        conn.rollback()
        assert session.prepared("kept_check", "SELECT $1::int + 1 AS n", [2]) == [
            {"n": 3}
        ]
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_prepared_statements WHERE name = 'kept_check'"
            )
            assert cursor.fetchone() == (1,)
    finally:
        conn.rollback()
        conn.close()


class OnCursor:
    """The pooled helpers of `db`, run on the test's own cursor instead."""

    def __init__(self, cursor: Cursor) -> None:
        """Run everything on this cursor, inside the test's transaction."""
        self.cursor = cursor

    def query(self, sql: str, params: tuple[object, ...] = ()) -> list[db.Row]:
        """Run one statement and return its rows."""
        return self.run(sql, params)[0]

    def run(
        self, sql: str, params: tuple[object, ...] = ()
    ) -> tuple[list[db.Row], int]:
        """Run one statement and return its rows and how many it touched."""
        self.cursor.execute(db.translate(sql), db.named(params))
        return db._rows(self.cursor), self.cursor.rowcount  # noqa: SLF001

    @contextmanager
    def transaction(self) -> Iterator[OnCursor]:
        """Lend itself: the test's transaction is the one rolled back."""
        yield self


def test_a_commit_is_kept_per_node_and_shown_while_it_holds(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shown under its file hash and HEAD, asked for again once either moves."""
    project = f"alpha-{uuid.uuid4().hex[:8]}"
    storage.ensure_project(cursor, project, f"/srv/{project}")
    storage.upsert_file_node(cursor, project, "a.py", "a")
    storage.upsert_file_hash(cursor, project, "a.py", "abc", "r1")
    run = "a.py::run()@L2"
    storage.upsert_extracted_node(
        cursor, project, run, "run", "function", "a.py", "", {}
    )
    lent = OnCursor(cursor)
    monkeypatch.setattr(gitlinks.db, "query", lent.query)
    monkeypatch.setattr(gitlinks.db, "transaction", lent.transaction)
    first = "a" * 40

    file_hash, nodes, bare = gitlinks.spans(project, "a.py")
    assert (file_hash, sorted(nodes), bare) == (
        "abc",
        [("a.py", 1, gitlinks.FILE_END), (run, 2, gitlinks.FILE_END)],
        [],
    )
    storage.upsert_file_node(cursor, project, "b.md", "b")
    storage.upsert_file_hash(cursor, project, "b.md", "bcd", "r1")
    for name in ("Usage", "loose"):
        storage.upsert_entity_node(
            cursor, project, "b.md", {"name": name, "type": "heading"}
        )
    pieces = ((4, 6, "alpha beta"), (8, 9, "gamma"))
    storage.save_value_chunks(cursor, project, [("b.md::Usage", pieces)], "section")
    assert gitlinks.spans(project, "b.md") == (
        "bcd",
        [("b.md", 1, gitlinks.FILE_END), ("b.md::Usage", 4, 9)],
        ["b.md::loose"],
    )
    states = [("a.py", "committed", first), (run, "uncommitted", None)]
    gone = [("a.py::gone()@L9", "committed", first)]
    assert gitlinks.write(project, "abc", first, states + gone) == 2
    gitlinks.keep_head(project, first)
    shown = {"a.py": first[:12], run: "uncommitted"}
    assert gitlinks.commits(project, ["a.py", run]) == shown

    storage.upsert_file_hash(cursor, project, "a.py", "def", "r1")
    assert gitlinks.commits(project, ["a.py", run]) == {}
    assert set(queue.client().smembers(gitlinks.files_key(project))) == {"a.py"}

    storage.clear_file_artifacts(cursor, project, "a.py")
    cursor.execute("SELECT node_id FROM node_git_links WHERE project = %s;", (project,))
    assert cursor.fetchall() == [("a.py",)]


class Kept:
    """A connection whose commits stay inside the test's transaction."""

    def __init__(self, connection: Connection) -> None:
        """Take the connection the fixture rolls back."""
        self.connection = connection

    def cursor(self) -> Cursor:
        """Open a cursor on the same transaction."""
        return self.connection.cursor()

    def commit(self) -> None:
        """Leave the transaction open."""

    def rollback(self) -> None:
        """Fail: nothing here is expected to be undone as a whole."""
        raise AssertionError("the re-read failed")

    def close(self) -> None:
        """Leave the connection to the fixture."""


def test_an_old_file_is_read_again_without_the_rest_of_its_project(
    cursor: Cursor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its entities, edges and revision are today's; its neighbours keep theirs."""
    from enggraph.core import trees
    from enggraph.indexer import codegraph, indexer

    project = f"alpha-{uuid.uuid4().hex[:8]}"
    texts = {
        "a.py": "def run():\n    return 1\n",
        "b.py": "from a import run\n\n\ndef main():\n    return run()\n",
        "deploy.yaml": "kind: Service\nmetadata:\n  name: alpha\n",
        "changed.py": "def new():\n    return 2\n",
    }
    read: list[str] = []

    class Held:
        def available(self) -> bool:
            return True

        def is_file(self, rel_path: str) -> bool:
            return rel_path in texts

        def read(self, rel_path: str) -> tuple[str | None, str]:
            read.append(rel_path)
            return texts.get(rel_path), ""

    monkeypatch.setattr(trees, "of", lambda name: Held())
    monkeypatch.setattr(indexer, "get_db_connection", lambda: Kept(cursor.connection))
    storage.ensure_project(cursor, project, f"/srv/{project}")
    for rel_path, text in texts.items():
        storage.upsert_file_node(cursor, project, rel_path, "old")
        digest = "0" * 32 if rel_path == "changed.py" else indexer.compute_hash(text)
        storage.upsert_file_hash(cursor, project, rel_path, digest, "old")

    done = indexer.reread_files(project, ["b.py", "a.py", "deploy.yaml", "changed.py"])
    assert sorted(done) == ["a.py", "b.py", "deploy.yaml"]
    assert storage.parsed_revisions(cursor, project, list(texts)) == {
        "a.py": codegraph.file_revision("a.py"),
        "b.py": codegraph.file_revision("b.py"),
        "changed.py": "old",
        "deploy.yaml": codegraph.file_revision("deploy.yaml"),
    }
    cursor.execute(
        "SELECT source_id, target_id FROM edges "
        "WHERE project = %s AND relation_type = 'calls';",
        (project,),
    )
    [(caller, called)] = cursor.fetchall()
    assert caller.startswith("b.py::main")
    assert called.startswith("a.py::run")

    read.clear()
    assert indexer.reread_files(project, ["deploy.yaml", "gone.yaml"]) == [
        "deploy.yaml"
    ]
    assert set(read) == {"deploy.yaml"}

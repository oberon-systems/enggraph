"""Every statement the indexer sends to PostgreSQL.

One database holds several projects, so every statement here is scoped to one.
The scope is passed in rather than read from the configuration: the caller
already knows which tree it is walking, and a module level default is exactly
what would let one project's re-index quietly delete another's rows.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
from collections.abc import Iterator
from typing import Any

import psycopg2
from psycopg2.extensions import connection as Connection
from psycopg2.extensions import cursor as Cursor

from enggraph.core import failures, owedwork, queue
from enggraph.core.config import (
    BUILTIN_PROJECT_TYPES,
    CHUNKER_REVISION,
    DEFAULT_PROJECT_TYPE,
    ENTITY_SEPARATOR,
    MAX_NAME_LENGTH,
    MAX_NODE_ID_LENGTH,
    MAX_REFERENCE_KIND_LENGTH,
    MAX_TYPE_LENGTH,
    ORGANIZATION_PROJECT_TYPE,
    SOURCE_NATIVE,
    SUMMARY_WORDS_BATCH,
)
from enggraph.core.failures import Refusal
from enggraph.core.identifiers import (
    ROOT_ID,
    entity_node_id,
    parent_of,
    project_name,
    truncate,
)

LOG = logging.getLogger(__name__)
# What wrote the edges between a directory and what it holds.
EDGE_SOURCE = "hierarchy"

# The built-in projects holding what an agent wrote about a codebase. A plan
# carries the project it is about in its metadata alone; a memory, a
# suggestion and an issue carry it in their node id as well, as `<about>/<slug>`.
MEMORY_PROJECT = "_memory"
PLANS_PROJECT = "_plans"
SUGGESTIONS_PROJECT = "_suggestions"
ISSUES_PROJECT = "_issues"
REFS_PROJECT = "_refs"
RECORD_PROJECTS = (
    MEMORY_PROJECT,
    PLANS_PROJECT,
    SUGGESTIONS_PROJECT,
    ISSUES_PROJECT,
    REFS_PROJECT,
)
SCOPED_RECORD_PROJECTS = (
    MEMORY_PROJECT,
    SUGGESTIONS_PROJECT,
    ISSUES_PROJECT,
    REFS_PROJECT,
)

# Every column naming a project. No table holds a key, so a drop and a rename
# walk this list; tests/test_sql_db.py fails when a table is missing from it.
PROJECT_COLUMNS = (
    ("nodes", "project"),
    ("edges", "project"),
    ("chunks", "project"),
    ("indexed_files", "project"),
    ("parsed_files", "project"),
    ("link_revisions", "project"),
    ("project_link_revisions", "project"),
    ("cached_summaries", "project"),
    ("settings", "project"),
    ("org_members", "organization"),
    ("org_members", "project"),
    ("agent_skills", "project"),
    ("skill_switches", "project"),
    ("provided_names", "project"),
    ("taken_names", "project"),
    ("network_names", "project"),
    ("route_paths", "project"),
    ("declared_links", "source_project"),
    ("declared_links", "target_project"),
    ("record_links", "project"),
    ("summary_words", "project"),
    ("summary_words_filled", "project"),
    ("code_references", "project"),
    ("project_sources", "project"),
    ("node_git_links", "project"),
    ("owed_work", "project"),
    ("owed_work_filled", "project"),
)
# route_paths.method and route_paths.full_path are VARCHAR(16) and (1024).
MAX_METHOD_LENGTH = 16
MAX_ROUTE_PATH_LENGTH = 1024
PROJECT_TABLES = tuple(dict.fromkeys(table for table, _ in PROJECT_COLUMNS))
# How many community assignments one statement carries.
COMMUNITY_BATCH = 5000
# How many edges the clustering reads from the server at a time.
EDGE_PAIRS_BATCH = 50000
# Records that name a project and outlive it, as plans do: a rename follows
# the name, a drop leaves them.
ABOUT_COLUMNS = (("prompts", "about"), ("roadmaps", "about"))
# A root naming a directory on another agent's host, which only that agent reads.
AGENT_ROOT_PREFIX = "agent:"


def registered_root(project: str) -> str:
    """Return the root a project reading no directory is recorded under.

    projects.root_path is NOT NULL UNIQUE, so a project with nothing to read
    still needs one, and where it was registered is the honest answer.
    """
    return f"registered://{project}"


def agent_root(agent_name: str, host_path: str) -> str:
    """Return the root of a project whose directory another host's project holds."""
    return f"{AGENT_ROOT_PREFIX}{agent_name}:{host_path}"


def rescope_record(node_id: str, about: str) -> str:
    """Re-scope the id of a memory, a suggestion or an issue to another project.

    The same rule the SQL uses, so the collision check and the update that
    follows it cannot disagree about the id a record is about to take.
    """
    tail = node_id.split("/", 1)[1] if "/" in node_id else node_id
    return f"{about}/{tail}"


def get_db_url() -> str:
    """Read DATABASE_URL, or say which variable is missing."""
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set")
    return db_url


def get_db_connection() -> Connection:
    """Open a connection using DATABASE_URL."""
    return psycopg2.connect(get_db_url())


def project_root(cursor: Cursor, project: str) -> str | None:
    """Return the host directory a project reads, or None when it has no row."""
    cursor.execute("SELECT root_path FROM projects WHERE name = %s;", (project,))
    row = cursor.fetchone()
    return str(row[0]) if row is not None else None


def path_owner(cursor: Cursor, root_path: str) -> str | None:
    """Return the project a host directory already belongs to, if any."""
    cursor.execute("SELECT name FROM projects WHERE root_path = %s;", (root_path,))
    row = cursor.fetchone()
    return str(row[0]) if row is not None else None


def stored_type(cursor: Cursor, project: str) -> str | None:
    """Return what kind of project this is, or None when there is no row.

    Named for the column rather than for the argument every other function
    here calls `project_type`, which is the type a caller is asking to store.
    """
    cursor.execute("SELECT type FROM projects WHERE name = %s;", (project,))
    row = cursor.fetchone()
    return str(row[0]) if row is not None else None


def project_rows(cursor: Cursor, names: list[str]) -> dict[str, dict[str, object]]:
    """Read what a listing says about each of these projects.

    One statement rather than one per name: an organization listing its
    members asks this about all of them at once. `stale_seconds` is measured
    by the database, so a clock elsewhere cannot make an index run look older
    or fresher than it is.
    """
    if not names:
        return {}
    cursor.execute(
        """
        SELECT
            name,
            description,
            root_path,
            indexed_at,
            EXTRACT(EPOCH FROM (NOW() - indexed_at))
          FROM projects WHERE name = ANY(%s);
        """,
        (names,),
    )
    return {
        str(name): {
            "description": None if text is None else str(text),
            "root_path": str(root_path),
            "indexed_at": indexed_at,
            "stale_seconds": None if stale is None else int(stale),
        }
        for name, text, root_path, indexed_at, stale in cursor.fetchall()
    }


def list_owned(cursor: Cursor, organization: str) -> list[str]:
    """Read the projects that were moved into an organization, not added."""
    cursor.execute(
        """
        SELECT project FROM org_members
         WHERE organization = %s AND owned ORDER BY created_at, project;
        """,
        (organization,),
    )
    return [str(name) for (name,) in cursor.fetchall()]


def list_members(cursor: Cursor, organization: str) -> list[str]:
    """Read the projects an organization holds, in the order they joined."""
    cursor.execute(
        """
        SELECT project FROM org_members
         WHERE organization = %s ORDER BY created_at, project;
        """,
        (organization,),
    )
    return [str(name) for (name,) in cursor.fetchall()]


def list_memberships(cursor: Cursor, project: str) -> list[str]:
    """Read the organizations a project is part of."""
    cursor.execute(
        """
        SELECT organization FROM org_members
         WHERE project = %s ORDER BY created_at, organization;
        """,
        (project,),
    )
    return [str(name) for (name,) in cursor.fetchall()]


def owner_of(cursor: Cursor, project: str) -> str | None:
    """Return the organization a project was moved into, if it was.

    A project has at most one - the partial unique index says so - and it is
    what decides where the project is listed: under that organization, rather
    than beside the projects nothing holds.
    """
    cursor.execute(
        "SELECT organization FROM org_members WHERE project = %s AND owned;",
        (project,),
    )
    row = cursor.fetchone()
    return str(row[0]) if row is not None else None


def require_unheld(cursor: Cursor, project: str, what: str) -> None:
    """Refuse to dissolve a project some organization still lists.

    Membership is a reference rather than ownership, so nothing here follows
    it quietly: an organization pointing at a name that stopped existing would
    answer a search with a hole, and which organizations lose the project is a
    decision rather than a consequence.
    """
    holders = list_memberships(cursor, project)
    if holders:
        raise Refusal(
            f"project {project!r} is part of "
            f"{', '.join(repr(name) for name in holders)}; take it out of "
            f"{'those organizations' if len(holders) > 1 else 'that organization'} "
            f"before {what}"
        )


def add_member(
    cursor: Cursor, organization: str, project: str, owned: bool = False
) -> None:
    """Add one project to an organization, leaving the project untouched.

    Nothing moves and nothing is copied whichever way this is called: the
    member keeps its name, its tree, its node ids and its graph.

    `owned` is the difference between a project added to an organization and
    one moved into it. Added, it is a reference: the project stays a project of
    its own, listed beside the others, and belongs to as many organizations as
    are relevant to it. Moved, the organization is where it lives: it is listed
    there instead. Which listing it appears in is the whole of it.
    """
    if organization == project:
        raise Refusal(f"project {organization!r} cannot be part of itself")
    types: dict[str, str] = {}
    for name in (organization, project):
        cursor.execute("SELECT type FROM projects WHERE name = %s;", (name,))
        row = cursor.fetchone()
        if row is None:
            raise Refusal(f"no project named {name!r}")
        types[name] = str(row[0])
    if types[organization] != ORGANIZATION_PROJECT_TYPE:
        raise Refusal(
            f"project {organization!r} is a {types[organization]}, not an "
            f"{ORGANIZATION_PROJECT_TYPE}; only an "
            f"{ORGANIZATION_PROJECT_TYPE} holds other projects"
        )
    if types[project] in BUILTIN_PROJECT_TYPES:
        raise Refusal(
            f"project {project!r} holds agent {types[project]}, not an "
            "indexed tree; there is nothing to search in it"
        )
    if organization in list_members(cursor, project):
        raise Refusal(
            f"project {project!r} already holds {organization!r}; one of the "
            "two has to be the organization"
        )
    owner = owner_of(cursor, project)
    if owner is not None and owner != organization:
        raise Refusal(
            f"project {project!r} was moved into {owner!r} and is listed "
            f"there; take it out of {owner!r} first, and it is a project of "
            "its own again"
        )
    cursor.execute(
        """
        INSERT INTO org_members (organization, project, owned)
        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING;
        """,
        (organization, project, owned),
    )


def drop_member(cursor: Cursor, organization: str, project: str) -> None:
    """Take one project out of an organization, leaving the project itself."""
    cursor.execute(
        """
        DELETE FROM org_members
         WHERE organization = %s AND project = %s;
        """,
        (organization, project),
    )


def set_memberships(cursor: Cursor, project: str, organizations: list[str]) -> None:
    """Move a project into these organizations, out of the ones not named.

    Adding is a project joining one more organization, as a reference, and it
    stays a project of its own in the projects list. This is it moving in: the
    organization becomes where it lives and where it is listed. Both are rows
    and nothing else - the tree, the node ids and the graph of a
    project are not what its membership is about, and neither is indexed
    again.

    An organization already holding it is not let go of here. Leaving one is a
    decision about that organization - a search stops reaching the project, and
    the settings it inherited stop applying - so it is taken by taking the
    project out, on either page, and not as a side effect of joining another.
    """
    wanted = list(dict.fromkeys(organizations))
    held = list_memberships(cursor, project)
    leaving = [name for name in held if name not in wanted]
    if leaving:
        raise Refusal(
            f"project {project!r} is part of "
            f"{', '.join(repr(name) for name in leaving)}; take it out of "
            f"{'those' if len(leaving) > 1 else 'that one'} first, or add it "
            "to another organization as well"
        )
    for name in wanted:
        if name not in held:
            add_member(cursor, name, project, owned=True)


def read_records_about(cursor: Cursor, project: str) -> list[tuple[str, str]]:
    """Read what an agent wrote about a project, as (holder, node id)."""
    cursor.execute(
        """
        SELECT project, id FROM nodes
         WHERE project = ANY(%s) AND metadata ->> 'about' = %s;
        """,
        (list(RECORD_PROJECTS), project),
    )
    return [(str(holder), str(node)) for holder, node in cursor.fetchall()]


def count_records(records: list[tuple[str, str]]) -> dict[str, int]:
    """Count records by the built-in project holding them."""
    return {
        "memories": sum(1 for holder, _ in records if holder == MEMORY_PROJECT),
        "plans": sum(1 for holder, _ in records if holder == PLANS_PROJECT),
        "suggestions": sum(1 for holder, _ in records if holder == SUGGESTIONS_PROJECT),
        "issues": sum(1 for holder, _ in records if holder == ISSUES_PROJECT),
        "refs": sum(1 for holder, _ in records if holder == REFS_PROJECT),
    }


def check_record_scope(
    cursor: Cursor, records: list[tuple[str, str]], donor: str, target: str
) -> None:
    """Refuse a re-scope that would overwrite a record the target already holds.

    A memory, a suggestion and an issue are keyed `<about>/<slug>`, so
    following a name means taking a new id, and that id may be someone else's.
    """
    taken: list[str] = []
    for holder in SCOPED_RECORD_PROJECTS:
        wanted = [
            rescope_record(node, target) for name, node in records if name == holder
        ]
        if not wanted:
            continue
        cursor.execute(
            "SELECT id FROM nodes WHERE project = %s AND id = ANY(%s);",
            (holder, wanted),
        )
        taken.extend(str(row[0]) for row in cursor.fetchall())
    if taken:
        raise Refusal(
            f"{', '.join(sorted(taken))} already exists under {target!r}; drop "
            f"or rename it before moving {donor!r} into it"
        )


def rename_project(cursor: Cursor, project: str, wanted: str) -> dict[str, object]:
    """Give a project another name, and move every row that names it.

    The name is the project's identity: it keys the graph, addresses the MCP
    server at `/mcp/<name>` and tags every
    record an agent wrote about the project. Nothing is re-read and nothing is
    re-derived - node ids are relative to a directory, not to the project, so
    the graph is the same graph under a new key.

    No table holds a key, so every row naming the project is moved here: the
    tables of PROJECT_COLUMNS, the index runs, and the records, which carry the
    name in `metadata ->> 'about'` and in their own ids.
    """
    new_name = project_name(wanted, "")
    if new_name == project:
        raise Refusal(f"project {project!r} is already called that")
    stored = stored_type(cursor, project)
    if stored is None:
        raise Refusal(f"no project named {project!r}")
    if stored in BUILTIN_PROJECT_TYPES:
        raise Refusal(
            f"project {project!r} holds agent {stored}, not an indexed tree; "
            "its name is what the tools address it by and is not a choice"
        )
    cursor.execute("SELECT 1 FROM projects WHERE name = %s;", (new_name,))
    if cursor.fetchone() is not None:
        raise Refusal(
            f"project {new_name!r} already exists; a name belongs to one "
            "project, so drop that one or pick another name"
        )
    cursor.execute(
        "SELECT 1 FROM index_jobs WHERE project = %s AND status = 'running';",
        (project,),
    )
    if cursor.fetchone() is not None:
        raise Refusal(
            f"project {project!r} is being indexed; wait for that run to "
            "finish, because it writes rows under the name being changed"
        )

    # A record about a name no project row carries is legitimate - a plan
    # outlives the codebase it names - so the new name may be spoken for even
    # though no project holds it.
    records = read_records_about(cursor, project)
    check_record_scope(cursor, records, project, new_name)

    cursor.execute(
        "UPDATE projects SET name = %s WHERE name = %s;", (new_name, project)
    )
    for table, column in PROJECT_COLUMNS:
        cursor.execute(
            f"UPDATE {table} SET {column} = %s WHERE {column} = %s;",  # noqa: S608
            (new_name, project),
        )
    cursor.execute(
        "UPDATE index_jobs SET project = %s WHERE project = %s;",
        (new_name, project),
    )
    cursor.execute(
        """
        UPDATE nodes
           SET metadata = jsonb_set(metadata, '{about}', to_jsonb(%s::text))
         WHERE project = %s AND metadata ->> 'about' = %s;
        """,
        (new_name, PLANS_PROJECT, project),
    )
    for table, column in ABOUT_COLUMNS:
        cursor.execute(
            f"UPDATE {table} SET {column} = %s WHERE {column} = %s;",  # noqa: S608
            (new_name, project),
        )
    cursor.execute(
        """
        UPDATE record_links AS r
           SET record_id = %s || substring(r.record_id
                                           from position('/' in r.record_id) + 1)
          FROM nodes AS n
         WHERE n.project = r.record_project AND n.id = r.record_id
           AND n.project = ANY(%s) AND n.metadata ->> 'about' = %s;
        """,
        (f"{new_name}/", list(SCOPED_RECORD_PROJECTS), project),
    )
    cursor.execute(
        """
        UPDATE record_names AS r
           SET record_id = %s || substring(r.record_id
                                           from position('/' in r.record_id) + 1)
          FROM nodes AS n
         WHERE n.project = r.record_project AND n.id = r.record_id
           AND n.project = ANY(%s) AND n.metadata ->> 'about' = %s;
        """,
        (f"{new_name}/", list(SCOPED_RECORD_PROJECTS), project),
    )
    cursor.execute(
        """
        UPDATE nodes
           SET id = %s || substring(id from position('/' in id) + 1),
               metadata = jsonb_set(metadata, '{about}', to_jsonb(%s::text))
         WHERE project = ANY(%s) AND metadata ->> 'about' = %s;
        """,
        (f"{new_name}/", new_name, list(SCOPED_RECORD_PROJECTS), project),
    )
    # A project registered before it read anything carries the synthetic root
    # built from the name that just changed.
    cursor.execute(
        "UPDATE projects SET root_path = %s WHERE name = %s AND root_path = %s;",
        (registered_root(new_name), new_name, registered_root(project)),
    )
    return {
        "project": new_name,
        "was": project,
        "root_path": project_root(cursor, new_name),
        **count_records(records),
    }


def drop_project(cursor: Cursor, project: str) -> dict[str, object]:
    """Delete a project and every row naming it; returns the count per table.

    What an agent wrote about it stays, in the built-in projects that hold it,
    and so does the history of its index runs.
    """
    stored = stored_type(cursor, project)
    if stored is None:
        raise Refusal(f"no project named {project!r}")
    if stored in BUILTIN_PROJECT_TYPES:
        raise Refusal(
            f"project {project!r} holds agent {stored}, not an indexed tree, "
            "and is not dropped"
        )
    require_unheld(cursor, project, "dropping it")
    cursor.execute(
        "SELECT 1 FROM index_jobs WHERE project = %s AND status = 'running';",
        (project,),
    )
    if cursor.fetchone() is not None:
        raise Refusal(
            f"project {project!r} is being indexed; wait for that run to "
            "finish, because it writes rows under the name being dropped"
        )
    cursor.execute(
        """
        DELETE FROM skill_switches
         WHERE skill_id IN (SELECT id FROM agent_skills WHERE project = %s);
        """,
        (project,),
    )
    deleted: dict[str, int] = {table: 0 for table in PROJECT_TABLES}
    deleted["skill_switches"] = cursor.rowcount
    for table, column in PROJECT_COLUMNS:
        cursor.execute(
            f"DELETE FROM {table} WHERE {column} = %s;",  # noqa: S608
            (project,),
        )
        deleted[table] += cursor.rowcount
    cursor.execute("DELETE FROM projects WHERE name = %s;", (project,))
    return {"project": project, "deleted": deleted}


def read_ignore(cursor: Cursor, project: str) -> str | None:
    """Read one level's ignore document, verbatim; None when it says nothing."""
    cursor.execute(
        "SELECT ignore_patterns FROM settings WHERE project = %s;",
        (project,),
    )
    row = cursor.fetchone()
    return None if row is None else row[0]


def write_ignore(cursor: Cursor, project: str, document: str | None) -> None:
    """Store one level's ignore document, verbatim; None clears it."""
    cursor.execute(
        """
        INSERT INTO settings (project, ignore_patterns)
        VALUES (%s, %s)
        ON CONFLICT (project) DO UPDATE SET
            ignore_patterns = EXCLUDED.ignore_patterns,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, document),
    )


def clear_settings(cursor: Cursor, project: str) -> None:
    """Drop one settings row, so the level above it takes over again."""
    cursor.execute("DELETE FROM settings WHERE project = %s;", (project,))


def read_settings_json(cursor: Cursor, project: str) -> dict:
    """Read the settings object of one level, without any fallback.

    The ignore document is a column of its own; everything else a
    level says - the indexing schedule today - is one JSONB object, so a new
    knob is a key rather than a migration.
    """
    cursor.execute(
        "SELECT settings FROM settings WHERE project = %s;",
        (project,),
    )
    row = cursor.fetchone()
    if row is None or not isinstance(row[0], dict):
        return {}
    return row[0]


def write_settings_json(
    cursor: Cursor, project: str, key: str, value: dict | None
) -> None:
    """Store or drop one key of a level's settings, leaving the rest alone.

    The row is created when it does not exist: a project may say when it is
    indexed while saying nothing about what is indexed. `None` removes the key
    rather than storing an empty object, because that is what sends the
    question back to the level above.
    """
    if value is None:
        cursor.execute(
            """
            UPDATE settings
               SET settings = settings - %s, updated_at = CURRENT_TIMESTAMP
             WHERE project = %s;
            """,
            (key, project),
        )
        return
    cursor.execute(
        """
        INSERT INTO settings (project, settings)
        VALUES (%s, %s::jsonb)
        ON CONFLICT (project) DO UPDATE SET
            settings = settings.settings || EXCLUDED.settings,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, json.dumps({key: value})),
    )


def add_formats(cursor: Cursor, project: str, formats: list[str]) -> list[str]:
    """Add the formats a scan found to a project's list, and return the list."""
    cursor.execute(
        """
        UPDATE projects
           SET formats = ARRAY(
                   SELECT DISTINCT f FROM unnest(formats || %s::text[]) AS f
                    ORDER BY f
               ),
               formats_at = CURRENT_TIMESTAMP
         WHERE name = %s
        RETURNING formats;
        """,
        (formats, project),
    )
    row = cursor.fetchone()
    return list(row[0]) if row else []


def check_project_identity(cursor: Cursor, project: str, root_path: str) -> None:
    """Refuse a name/path pairing that would merge or orphan a graph.

    Both directions are checked, and neither is repaired silently. A name
    pointing at a new path means two checkouts share a directory name, and
    letting the second one through would merge two unrelated codebases into
    one graph. A path arriving under a new name means a rename, which is
    legitimate but has to move the existing rows rather than orphan them, so
    it is refused here rather than half done.
    """
    cursor.execute("SELECT type FROM projects WHERE name = %s;", (project,))
    row = cursor.fetchone()
    # A built-in project holds records written through the MCP tools; there
    # is no tree behind it, and an index run would prune every one of them.
    if row is not None and row[0] in BUILTIN_PROJECT_TYPES:
        raise Refusal(
            f"project {project!r} holds agent {row[0]}, not an indexed tree; "
            f"indexing into it would delete every record it holds"
        )

    stored_root = project_root(cursor, project)
    if stored_root is not None and stored_root != root_path:
        known = RuntimeError(f"{project!r}: {stored_root!r} asked as {root_path!r}")
        error_id = failures.note(LOG, "a project is indexed from elsewhere", known)
        raise Refusal(
            f"project {project!r} is already indexed from another directory "
            f"(error id {error_id}); pass PROJECT_NAME to index this one under "
            "another name"
        )

    owner = path_owner(cursor, root_path)
    if owner is not None and owner != project:
        known = RuntimeError(f"{root_path!r} is {owner!r}, asked as {project!r}")
        error_id = failures.note(LOG, "a directory is indexed under a name", known)
        raise Refusal(
            "this directory is already indexed under another name (error id "
            f"{error_id}); rename that project before indexing it as {project!r}"
        )


def ensure_project(
    cursor: Cursor, project: str, root_path: str, project_type: str | None = None
) -> None:
    """Register the project being indexed, or refresh when it was.

    `project_type` categorises the project for the cross-project MCP search.
    None means "leave whatever is stored alone", so a plain re-index does not
    demote a project that was registered as something other than the default.
    """
    check_project_identity(cursor, project, root_path)
    # A project registered before it read anything carries the synthetic root
    # and has no tree to walk. Registering `root_path` as its tree here is
    # exactly what its owner avoided by onboarding it empty.
    if project_root(cursor, project) == registered_root(project):
        raise Refusal(
            f"project {project!r} reads no directory yet; give it one on its "
            "own page in the dashboard before indexing it"
        )
    cursor.execute(
        """
        INSERT INTO projects (name, root_path, indexed_at, type)
        VALUES (%s, %s, CURRENT_TIMESTAMP, COALESCE(%s, %s))
        ON CONFLICT (name) DO UPDATE SET
            indexed_at = CURRENT_TIMESTAMP,
            type = COALESCE(%s, projects.type);
        """,
        (project, root_path, project_type, DEFAULT_PROJECT_TYPE, project_type),
    )


def register_project(
    cursor: Cursor, project: str, root_path: str, project_type: str | None = None
) -> None:
    """Record a tree as a project without claiming it has been indexed.

    Onboarding writes the row so the tree is listed and offered an
    index run; the graph itself comes later. `indexed_at` is therefore left
    alone in both branches - NULL on the insert, untouched on the update - so
    a project already indexed keeps its freshness when it is onboarded again.

    `root_path` may be the synthetic `registered://<name>`, which is a project
    onboarded before it has a tree to read - an organization, or one waiting
    for the path it will be given.
    """
    check_project_identity(cursor, project, root_path)
    cursor.execute(
        """
        INSERT INTO projects (name, root_path, indexed_at, type)
        VALUES (%s, %s, NULL, COALESCE(%s, %s))
        ON CONFLICT (name) DO UPDATE SET
            type = COALESCE(%s, projects.type);
        """,
        (project, root_path, project_type, DEFAULT_PROJECT_TYPE, project_type),
    )


def list_projects(cursor: Cursor) -> list[tuple[str, str, str, int]]:
    """Read every indexed project with its root, its type and its node count."""
    cursor.execute(
        """
        SELECT p.name, p.root_path, p.type, COUNT(n.id)
          FROM projects AS p
          LEFT JOIN nodes AS n ON n.project = p.name
         GROUP BY p.name, p.root_path, p.type
         ORDER BY p.name;
        """
    )
    return cursor.fetchall()


def list_readable_projects(cursor: Cursor) -> list[tuple[str, str]]:
    """Read every project whose tree can be read here, as (name, path).

    A project registered before it has a tree carries the synthetic
    `registered://<name>` root, and an organization keeps it for good: neither
    is a directory anything can walk. An `agent:` root counts once it is bound.
    """
    cursor.execute("SELECT project FROM project_sources;")
    bound = {row[0] for row in cursor.fetchall()}
    return [
        (name, root_path)
        for name, root_path in list_indexable_projects(cursor)
        if root_path != registered_root(name)
        and (not root_path.startswith(AGENT_ROOT_PREFIX) or name in bound)
    ]


def list_indexable_projects(cursor: Cursor) -> list[tuple[str, str]]:
    """Read every project that stands for a tree, as (name, host path).

    The built-in projects hold records written through the MCP tools, and an
    index run over one of them would prune every record it found, so they are
    not offered to anything that indexes on its own.
    """
    cursor.execute(
        """
        SELECT name, root_path FROM projects
         WHERE NOT (type = ANY(%s)) ORDER BY name;
        """,
        (list(BUILTIN_PROJECT_TYPES),),
    )
    return [(str(name), str(root_path)) for name, root_path in cursor.fetchall()]


def upsert_file_node(
    cursor: Cursor,
    project: str,
    rel_path: str,
    summary: str,
    source: str = SOURCE_NATIVE,
) -> None:
    """Insert or refresh the node standing for a file.

    A summary written through the MCP `save_node_summary` tool is marked
    manual in the metadata and survives re-indexing; the generated one does
    not, so it keeps up with the file.

    `source` records which producer found the file. It is merged rather than
    replaced so a node that already carries a manual summary keeps the rest of
    its metadata.
    """
    cursor.execute(
        """
        INSERT INTO nodes (
            project, id, name, type, file_path, summary, metadata
        )
        VALUES (
            %s, %s, %s, 'file', %s, %s,
            JSONB_BUILD_OBJECT('summary_source', 'auto', 'source', %s)
        )
        ON CONFLICT (project, id) DO UPDATE SET
            name = EXCLUDED.name,
            type = 'file',
            file_path = EXCLUDED.file_path,
            metadata = nodes.metadata || JSONB_BUILD_OBJECT('source', %s),
            summary = CASE
                WHEN COALESCE(
                    nodes.metadata ->> 'summary_source', 'auto'
                ) = 'auto'
                THEN EXCLUDED.summary
                ELSE nodes.summary
            END;
        """,
        (
            project,
            truncate(rel_path, MAX_NODE_ID_LENGTH),
            truncate(posixpath.basename(rel_path), MAX_NAME_LENGTH),
            rel_path,
            summary,
            source,
            source,
        ),
    )


# One statement over every id of a large prune took more memory than the
# database is given.
DROP_BATCH = 5000


def drop_dependents(cursor: Cursor, project: str) -> int:
    """Delete what hangs on the nodes the last DELETE returned; count the nodes.

    Edges, chunks, summary words, route paths, commits and owed work. Run
    after the nodes are gone, so a chunk written under a node's lock is seen.
    A directory that listed one of them is owed a new summary.
    """
    ids = [str(row[0]) for row in cursor.fetchall()]
    for start in range(0, len(ids), DROP_BATCH):
        some = ids[start : start + DROP_BATCH]
        cursor.execute(
            """
            WITH gone AS (
                DELETE FROM edges
                 WHERE project = %s
                   AND (source_id = ANY(%s) OR target_id = ANY(%s))
                RETURNING source_id, metadata ->> 'source' AS source
            )
            SELECT DISTINCT source_id FROM gone WHERE source = %s;
            """,
            (project, some, some, EDGE_SOURCE),
        )
        listing = {str(row[0]) for row in cursor.fetchall()}
        cursor.execute(
            "DELETE FROM owed_work WHERE project = %s AND item = ANY(%s);",
            (project, some),
        )
        owedwork.mark(cursor, project, owedwork.SUMMARY, listing - set(some))
        cursor.execute(
            "DELETE FROM chunks WHERE project = %s AND node_id = ANY(%s);",
            (project, some),
        )
        cursor.execute(
            "DELETE FROM summary_words WHERE project = %s AND node_id = ANY(%s);",
            (project, some),
        )
        cursor.execute(
            "DELETE FROM route_paths WHERE project = %s AND node_id = ANY(%s);",
            (project, some),
        )
        cursor.execute(
            "DELETE FROM node_git_links WHERE project = %s AND node_id = ANY(%s);",
            (project, some),
        )
    return len(ids)


def existing_nodes(cursor: Cursor, project: str, node_ids: list[str]) -> set[str]:
    """Return which of the ids named are still nodes of the project."""
    cursor.execute(
        "SELECT id FROM nodes WHERE project = %s AND id = ANY(%s);",
        (project, node_ids),
    )
    return {str(row[0]) for row in cursor.fetchall()}


def clear_file_artifacts(cursor: Cursor, project: str, rel_path: str) -> None:
    """Drop what a previous run derived from a file.

    Without this an entity or a call that was deleted from the source stays in
    the graph forever, because every write below is an upsert.
    """
    file_id = truncate(rel_path, MAX_NODE_ID_LENGTH)
    cursor.execute(
        """
        DELETE FROM nodes
        WHERE project = %s AND file_path = %s AND type <> 'file'
        RETURNING id;
        """,
        (project, rel_path),
    )
    drop_dependents(cursor, project)
    cursor.execute(
        "DELETE FROM edges WHERE project = %s AND source_id = %s;",
        (project, file_id),
    )
    cursor.execute(
        "DELETE FROM code_references WHERE project = %s AND file_path = %s;",
        (project, rel_path),
    )


def prune_orphans(cursor: Cursor, project: str) -> int:
    """Delete placeholder nodes nothing points at any more.

    An import or a call that was removed from the source leaves its external
    node behind, and releases before entity ids were file scoped wrote entity
    nodes without a file_path. Both are dead weight in every search result.
    """
    cursor.execute(
        """
        DELETE FROM nodes
        WHERE project = %s AND ((
            type IN ('external_import', 'external_symbol')
            AND NOT EXISTS (
                SELECT 1 FROM edges
                 WHERE project = nodes.project
                   AND target_id = nodes.id
            )
        ) OR (
            file_path IS NULL
            AND type NOT IN (
                'file', 'directory', 'external_import', 'external_symbol'
            )
        ))
        RETURNING id;
        """,
        (project,),
    )
    return drop_dependents(cursor, project)


def prune_missing_files(cursor: Cursor, project: str, known_paths: list[str]) -> int:
    """Delete everything derived from a file that is no longer in the tree.

    A re-index only visits the files it finds, so a file that was renamed or
    deleted is never reached by the per-file cleanup and its nodes outlive it.
    The set of files just discovered is the only thing that knows they are
    gone.
    """
    if not known_paths:
        return 0
    cursor.execute(
        "DELETE FROM nodes WHERE project = %s AND file_path IS NOT NULL "
        "AND NOT (file_path = ANY(%s)) RETURNING id;",
        (project, known_paths),
    )
    removed = drop_dependents(cursor, project)
    cursor.execute(
        "DELETE FROM indexed_files WHERE project = %s AND NOT (file_path = ANY(%s));",
        (project, known_paths),
    )
    cursor.execute(
        "DELETE FROM parsed_files WHERE project = %s AND NOT (file_path = ANY(%s));",
        (project, known_paths),
    )
    cursor.execute(
        "DELETE FROM code_references WHERE project = %s AND NOT (file_path = ANY(%s));",
        (project, known_paths),
    )
    return removed


def ensure_external_node(
    cursor: Cursor, project: str, node_id: str, node_type: str
) -> None:
    """Create a placeholder node for a target defined outside the project."""
    cursor.execute(
        """
        INSERT INTO nodes (project, id, name, type)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (project, id) DO NOTHING;
        """,
        (project, node_id, truncate(node_id, MAX_NAME_LENGTH), node_type),
    )


def upsert_entity_node(
    cursor: Cursor,
    project: str,
    rel_path: str,
    entity: dict[str, str],
    source: str = SOURCE_NATIVE,
) -> None:
    """Insert or refresh the node standing for something a file declares.

    An entity whose id names no line keeps the lines it spans, when its parser
    gives them, as `line` and `end_line`.
    """
    cursor.execute(
        """
        INSERT INTO nodes (project, id, name, type, file_path, metadata)
        VALUES (%s, %s, %s, %s, %s, JSONB_STRIP_NULLS(JSONB_BUILD_OBJECT(
            'source', %s, 'line', %s::int, 'end_line', %s::int)))
        ON CONFLICT (project, id) DO UPDATE SET
            name = EXCLUDED.name,
            type = EXCLUDED.type,
            file_path = EXCLUDED.file_path,
            metadata = (nodes.metadata - 'line' - 'end_line') || EXCLUDED.metadata;
        """,
        (
            project,
            entity_node_id(rel_path, entity["name"]),
            truncate(entity["name"], MAX_NAME_LENGTH),
            truncate(entity["type"], MAX_TYPE_LENGTH),
            rel_path,
            source,
            entity.get("line"),
            entity.get("end_line"),
        ),
    )


def upsert_extracted_node(
    cursor: Cursor,
    project: str,
    node_id: str,
    name: str,
    node_type: str,
    file_path: str | None,
    summary: str,
    metadata: dict[str, object],
) -> None:
    """Insert or refresh a node whose id was chosen by the caller.

    `upsert_entity_node` derives the id from the owning file and the entity
    name, which is enough for the infrastructure parsers. The code extractor
    names a symbol by its label and line, so it builds the id and passes it
    in here.
    """
    cursor.execute(
        """
        INSERT INTO nodes (
            project, id, name, type, file_path, summary, metadata
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s::JSONB)
        ON CONFLICT (project, id) DO UPDATE SET
            name = EXCLUDED.name,
            type = EXCLUDED.type,
            file_path = EXCLUDED.file_path,
            metadata = nodes.metadata || EXCLUDED.metadata,
            summary = CASE
                WHEN COALESCE(
                    nodes.metadata ->> 'summary_source', 'auto'
                ) = 'auto'
                THEN EXCLUDED.summary
                ELSE nodes.summary
            END;
        """,
        (
            project,
            truncate(node_id, MAX_NODE_ID_LENGTH),
            truncate(name, MAX_NAME_LENGTH),
            truncate(node_type, MAX_TYPE_LENGTH),
            file_path,
            summary,
            json.dumps(metadata),
        ),
    )


def clear_producer_artifacts(cursor: Cursor, project: str, source: str) -> int:
    """Drop what one producer wrote, leaving the other producer's rows alone.

    File nodes are kept: they are the anchor both producers and the MCP
    summary tools address, and re-creating them would drop a manual summary
    that is supposed to outlive re-indexing. Their entities go, because an
    entity deleted from the source has no other way out of the graph.
    """
    cursor.execute(
        """
        DELETE FROM edges
        WHERE project = %s AND metadata ->> 'source' = %s;
        """,
        (project, source),
    )
    cursor.execute(
        """
        DELETE FROM nodes
        WHERE project = %s AND metadata ->> 'source' = %s AND type <> 'file'
        RETURNING id;
        """,
        (project, source),
    )
    return drop_dependents(cursor, project)


def file_source(cursor: Cursor, project: str, rel_path: str) -> str | None:
    """Return the producer that last wrote a file's node, None for no node."""
    cursor.execute(
        "SELECT metadata ->> 'source' FROM nodes "
        "WHERE project = %s AND id = %s AND type = 'file';",
        (project, truncate(rel_path, MAX_NODE_ID_LENGTH)),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def get_file_hash(
    cursor: Cursor, project: str, rel_path: str
) -> tuple[str, str | None] | None:
    """Return the stored content hash of a file and the parser revision beside it."""
    cursor.execute(
        """
        SELECT h.hash, p.revision
          FROM indexed_files AS h
          LEFT JOIN parsed_files AS p
            ON p.project = h.project AND p.file_path = h.file_path
         WHERE h.project = %s AND h.file_path = %s;
        """,
        (project, rel_path),
    )
    result = cursor.fetchone()
    return (str(result[0]), result[1]) if result else None


def save_llm_summary(
    cursor: Cursor,
    project: str,
    node_id: str,
    summary: str,
    input_hash: str | None = None,
    file_hash: str | None = None,
) -> bool:
    """Replace a generated summary with the model's. Returns whether it was.

    A summary written through `save_node_summary` is marked manual and is not
    touched. Everything else is, which is what lets the backfill improve a
    summary a plain index run wrote from the head of the file. `input_hash`
    records what a directory was described from and `file_hash` the indexed
    hash of the file a node was, so it is described again only once that changes.
    """
    cursor.execute(
        """
        UPDATE nodes
           SET summary = %s,
               metadata = metadata || JSONB_STRIP_NULLS(JSONB_BUILD_OBJECT(
                   'summary_source', 'llm',
                   'summary_input', %s::text,
                   'summary_file_hash', %s::text))
         WHERE project = %s AND id = %s
           AND COALESCE(metadata ->> 'summary_source', 'auto') <> 'manual';
        """,
        (
            summary,
            input_hash,
            file_hash,
            project,
            truncate(node_id, MAX_NODE_ID_LENGTH),
        ),
    )
    if cursor.rowcount == 0:
        return False
    stored = truncate(node_id, MAX_NODE_ID_LENGTH)
    save_summary_words(cursor, project, [stored])
    summary_written(cursor, project, stored)
    queue.recount(project)
    return True


def summary_written(cursor: Cursor, project: str, node_id: str) -> None:
    """Owe what a new summary changes: its vector, and the listing it stands in."""
    if ENTITY_SEPARATOR not in node_id and node_id != ROOT_ID:
        owedwork.mark(cursor, project, owedwork.SUMMARY, [parent_of(node_id)])
    owedwork.mark(cursor, project, owedwork.SUMMARY_VECTORS, [node_id])


# A constant or a field carries a line in its id, yet no model describes it
# and no chunk or entity text is cut at it.
VALUE_TYPES = ["constant", "field"]

# The skip bitmask on a file node: which queues leave the file alone. A bit is
# set when a queue gives up on the file and cleared by a retry.
SKIP_SUMMARIZE = 1
SKIP_EMBED = 2
SKIP_NAMES = {SKIP_SUMMARIZE: "summarize", SKIP_EMBED: "embed"}


def mark_skip(
    cursor: Cursor,
    project: str,
    rel_path: str,
    bit: int,
    reason: str,
    node_id: str | None = None,
) -> None:
    """Set one queue's skip bit on a file, with the reason it gave up.

    Matched on the path, as both queues select files, rather than on the node
    id, which a project assembled from several trees prefixes with an alias.
    A directory or an entity is matched on the `node_id` it is given instead.
    """
    # A savepoint, so a row the database refuses to rewrite costs this mark
    # alone rather than the whole transaction of the queue that asked.
    cursor.execute("SAVEPOINT mark_skip;")
    try:
        cursor.execute(
            """
            UPDATE nodes
               SET metadata = metadata || JSONB_BUILD_OBJECT(
                       'skip', COALESCE((metadata ->> 'skip')::int, 0) | %s,
                       'skip_reason',
                       COALESCE(metadata -> 'skip_reason', '{}'::jsonb)
                           || JSONB_BUILD_OBJECT(%s::text, %s::text)
                   )
             WHERE project = %s AND (
                 CASE WHEN %s::text IS NULL
                      THEN type = 'file' AND file_path = %s
                      ELSE id = %s END
             );
            """,
            (bit, SKIP_NAMES[bit], reason, project, node_id, rel_path, node_id),
        )
    except psycopg2.Error as error:
        cursor.execute("ROLLBACK TO SAVEPOINT mark_skip;")
        LOG.warning(
            "Could not skip %s of %s for %s: %s",
            rel_path,
            project,
            SKIP_NAMES[bit],
            str(error).splitlines()[0] if str(error) else type(error).__name__,
        )
        return
    cursor.execute("RELEASE SAVEPOINT mark_skip;")
    if cursor.rowcount:
        queue.recount(project)
        LOG.info(
            "Skipping %s of %s for %s: %s", rel_path, project, SKIP_NAMES[bit], reason
        )
    else:
        LOG.warning(
            "No file node %s in %s to skip for %s", rel_path, project, SKIP_NAMES[bit]
        )


def clear_skip(cursor: Cursor, project: str | None, bit: int) -> int:
    """Clear one queue's skip bit on every node of a project, or of all of them."""
    cursor.execute(
        """
        UPDATE nodes
           SET metadata = metadata || JSONB_BUILD_OBJECT(
                   'skip', (metadata ->> 'skip')::int & ~%s,
                   'skip_reason',
                   COALESCE(metadata -> 'skip_reason', '{}'::jsonb) - %s::text
               )
         WHERE (%s::text IS NULL OR project = %s)
           AND (COALESCE((metadata ->> 'skip')::int, 0) & %s) <> 0
        RETURNING project, COALESCE(file_path, id);
        """,
        (bit, SKIP_NAMES[bit], project, project, bit),
    )
    rows = cursor.fetchall()
    owed: dict[str, list[str]] = {}
    for name, item in rows:
        owed.setdefault(str(name), []).append(str(item))
    for name, items in sorted(owed.items()):
        if bit == SKIP_SUMMARIZE:
            owedwork.mark(cursor, name, owedwork.SUMMARY, items)
        else:
            hashes = file_hashes(cursor, name, items)
            owedwork.mark_files(
                cursor, name, [(item, hashes.get(item, "")) for item in items]
            )
    if rows:
        queue.recount(project)
    return len(rows)


def file_hashes(cursor: Cursor, project: str, paths: list[str]) -> dict[str, str]:
    """Return the stored content hash of each of these files that has one."""
    cursor.execute(
        "SELECT file_path, hash FROM indexed_files "
        "WHERE project = %s AND file_path = ANY(%s);",
        (project, paths),
    )
    return {str(path): str(digest) for path, digest in cursor.fetchall()}


def list_skipped(cursor: Cursor, project: str, bit: int) -> list[tuple[str, str]]:
    """Return (file path or node id, reason) for every node one queue gave up on."""
    cursor.execute(
        """
        SELECT CASE WHEN type = 'file' THEN file_path ELSE id END AS shown,
               COALESCE(metadata -> 'skip_reason' ->> %s, '')
          FROM nodes
         WHERE project = %s AND (type <> 'file' OR file_path IS NOT NULL)
           AND (COALESCE((metadata ->> 'skip')::int, 0) & %s) <> 0
         ORDER BY shown;
        """,
        (SKIP_NAMES[bit], project, bit),
    )
    return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]


def list_files_without_llm_summary(
    cursor: Cursor, project: str, refresh: bool = False
) -> list[str]:
    """List the file nodes no model has described yet.

    `refresh` widens it to every file node the model may write to, which is
    all of them but the ones a human wrote through `save_node_summary`.
    """
    cursor.execute(
        """
        SELECT file_path FROM nodes
         WHERE project = %s AND type = 'file' AND file_path IS NOT NULL
           AND COALESCE(metadata ->> 'summary_source', 'auto')
               = ANY(CASE WHEN %s THEN ARRAY['auto', 'llm'] ELSE ARRAY['auto'] END)
         ORDER BY file_path;
        """,
        (project, refresh),
    )
    return [row[0] for row in cursor.fetchall()]


def list_entities_without_llm_summary(
    cursor: Cursor, project: str, refresh: bool = False
) -> list[tuple[str, str]]:
    """List (id, file path) of the entities with a line no model has described."""
    cursor.execute(
        """
        SELECT id, file_path FROM nodes
         WHERE project = %s AND file_path IS NOT NULL
           AND type NOT IN ('file', 'directory')
           AND (id ~ '@L[0-9]+$' OR metadata ? 'line')
           AND type <> ALL(%s)
           AND COALESCE(metadata ->> 'summary_source', 'auto')
               = ANY(CASE WHEN %s THEN ARRAY['auto', 'llm'] ELSE ARRAY['auto'] END)
         ORDER BY file_path, id;
        """,
        (project, VALUE_TYPES, refresh),
    )
    return [(str(row[0]), str(row[1])) for row in cursor.fetchall()]


def get_cached_summary(cursor: Cursor, project: str, content_hash: str) -> str | None:
    """Retrieve the summary the model wrote for this exact text, if any."""
    cursor.execute(
        """
        SELECT summary FROM cached_summaries
        WHERE project = %s AND content_hash = %s;
        """,
        (project, content_hash),
    )
    result = cursor.fetchone()
    return result[0] if result else None


def put_cached_summary(
    cursor: Cursor, project: str, content_hash: str, summary: str
) -> None:
    """Store what the model answered, so the next run reads it instead."""
    cursor.execute(
        """
        INSERT INTO cached_summaries (project, content_hash, summary, updated_at)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (project, content_hash) DO UPDATE SET
            summary = EXCLUDED.summary,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, content_hash, summary),
    )


def upsert_file_hash(
    cursor: Cursor, project: str, rel_path: str, file_hash: str, revision: str
) -> None:
    """Store the content hash of a file and the revision of the parser that read it.

    A model summary older than the hash kept beside it is of the text before
    this one, so it takes the hash being replaced and is owed again. Run once
    the nodes of the file are written: what they owe is recorded here.
    """
    cursor.execute(
        """
        UPDATE nodes AS n
           SET metadata = n.metadata
                          || JSONB_BUILD_OBJECT('summary_file_hash', i.hash)
          FROM indexed_files AS i
         WHERE i.project = %s AND i.file_path = %s AND i.hash <> %s
           AND n.project = i.project AND n.file_path = i.file_path
           AND n.metadata ->> 'summary_source' = 'llm'
           AND NOT n.metadata ? 'summary_file_hash';
        """,
        (project, rel_path, file_hash),
    )
    owedwork.mark(cursor, project, owedwork.SUMMARY, [rel_path, parent_of(rel_path)])
    # Vectors only for other text: a file parsed again at one hash keeps its own.
    cursor.execute(
        """
        INSERT INTO owed_work (project, queue, item, content_hash, marked_at)
        SELECT %s, %s, %s, %s, CLOCK_TIMESTAMP()
         WHERE NOT EXISTS (
                 SELECT 1 FROM indexed_files
                  WHERE project = %s AND file_path = %s AND hash = %s
               )
           AND NOT EXISTS (
                 SELECT 1 FROM nodes
                  WHERE project = %s AND id = %s
                    AND (COALESCE((metadata ->> 'skip')::int, 0) & %s) <> 0
               )
        ON CONFLICT (project, queue, item) DO UPDATE SET
            content_hash = EXCLUDED.content_hash,
            marked_at = EXCLUDED.marked_at;
        """,
        (
            project,
            owedwork.FILE_VECTORS,
            rel_path,
            file_hash,
            project,
            rel_path,
            file_hash,
            project,
            truncate(rel_path, MAX_NODE_ID_LENGTH),
            SKIP_EMBED,
        ),
    )
    owedwork.mark(cursor, project, owedwork.SUMMARY_VECTORS, [rel_path])
    cursor.execute(
        """
        INSERT INTO indexed_files (project, file_path, hash, updated_at)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (project, file_path) DO UPDATE SET
            hash = EXCLUDED.hash,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, rel_path, file_hash),
    )
    cursor.execute(
        """
        INSERT INTO parsed_files (project, file_path, revision, updated_at)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (project, file_path) DO UPDATE SET
            revision = EXCLUDED.revision,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, rel_path, revision),
    )


def get_link_revision(cursor: Cursor, project: str) -> str | None:
    """Return the revision of the code that last linked a project's edges."""
    cursor.execute(
        "SELECT revision FROM link_revisions WHERE project = %s;", (project,)
    )
    result = cursor.fetchone()
    return str(result[0]) if result else None


def set_link_revision(cursor: Cursor, project: str, revision: str) -> None:
    """Store the revision of the code that linked a project's edges."""
    cursor.execute(
        """
        INSERT INTO link_revisions (project, revision, updated_at)
        VALUES (%s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (project) DO UPDATE SET
            revision = EXCLUDED.revision,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, revision),
    )


def get_project_link_revision(cursor: Cursor, project: str) -> str | None:
    """Return the revision of the code that last recorded a project's links."""
    cursor.execute(
        "SELECT revision FROM project_link_revisions WHERE project = %s;", (project,)
    )
    result = cursor.fetchone()
    return str(result[0]) if result else None


def set_project_link_revision(cursor: Cursor, project: str, revision: str) -> None:
    """Store the revision of the code that recorded a project's links."""
    cursor.execute(
        """
        INSERT INTO project_link_revisions (project, revision, updated_at)
        VALUES (%s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (project) DO UPDATE SET
            revision = EXCLUDED.revision,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (project, revision),
    )


def adopt_legacy_hash(
    cursor: Cursor,
    project: str,
    rel_path: str,
    legacy: str,
    file_hash: str,
    revision: str,
) -> None:
    """Move a file stored under the old all-parsers hash to its content hash.

    Its chunks move along, so a file that did not change is not embedded again.
    """
    upsert_file_hash(cursor, project, rel_path, file_hash, revision)
    cursor.execute(
        """
        UPDATE chunks SET content_hash = %s
         WHERE project = %s AND node_id = %s AND kind = 'source'
           AND content_hash = %s;
        """,
        (file_hash, project, truncate(rel_path, MAX_NODE_ID_LENGTH), legacy),
    )


def get_file_entities(
    cursor: Cursor, project: str, rel_path: str
) -> list[dict[str, str]]:
    """Retrieve existing entities for a file."""
    cursor.execute(
        """
        SELECT id, name, type FROM nodes
        WHERE project = %s AND file_path = %s AND type <> 'file';
        """,
        (project, rel_path),
    )
    return [{"id": row[0], "name": row[1], "type": row[2]} for row in cursor.fetchall()]


def entities_named(
    cursor: Cursor, project: str, names: list[str]
) -> list[tuple[str, str, str]]:
    """Return (name, id, file path) of the entities of a project under these names."""
    if not names:
        return []
    cursor.execute(
        """
        SELECT name, id, file_path FROM nodes
         WHERE project = %s AND name = ANY(%s)
           AND type <> 'file' AND file_path IS NOT NULL
         ORDER BY file_path, id;
        """,
        (project, names),
    )
    return [(str(row[0]), str(row[1]), str(row[2])) for row in cursor.fetchall()]


def parsed_revisions(
    cursor: Cursor, project: str, rel_paths: list[str]
) -> dict[str, str]:
    """Return the parser revision stored for each of these files that has one."""
    cursor.execute(
        "SELECT file_path, revision FROM parsed_files "
        "WHERE project = %s AND file_path = ANY(%s);",
        (project, rel_paths),
    )
    return {str(row[0]): str(row[1]) for row in cursor.fetchall()}


def insert_edge(
    cursor: Cursor,
    project: str,
    source_id: str,
    target_id: str,
    relation_type: str,
    metadata: dict[str, object] | None = None,
) -> None:
    """Record one relation, ignoring a repeat of an edge already stored."""
    cursor.execute(
        """
        INSERT INTO edges (
            project, source_id, target_id, relation_type, metadata
        )
        VALUES (%s, %s, %s, %s, %s::JSONB)
        ON CONFLICT DO NOTHING;
        """,
        (
            project,
            source_id,
            target_id,
            truncate(relation_type, MAX_TYPE_LENGTH),
            json.dumps(metadata or {"source": SOURCE_NATIVE}),
        ),
    )


def iter_nodes(
    cursor: Cursor, project: str
) -> list[tuple[str, str, str, str | None, str | None]]:
    """Read every node, for rebuilding the graph outside the database."""
    cursor.execute(
        """
        SELECT id, name, type, file_path, summary,
               COALESCE(metadata ->> 'community', '')
          FROM nodes
         WHERE project = %s AND type <> 'directory';
        """,
        (project,),
    )
    return cursor.fetchall()


def iter_node_files(cursor: Cursor, project: str) -> list[tuple[str, str | None]]:
    """Read the id and the file of every node the graph is clustered over."""
    cursor.execute(
        "SELECT id, file_path FROM nodes WHERE project = %s AND type <> 'directory';",
        (project,),
    )
    return [(str(row[0]), row[1]) for row in cursor.fetchall()]


def iter_edge_pairs(cursor: Cursor, project: str) -> Iterator[tuple[str, str]]:
    """Stream the two ends of every edge the graph is clustered over."""
    with cursor.connection.cursor(name="edge_pairs") as streamed:
        streamed.itersize = EDGE_PAIRS_BATCH
        streamed.execute(
            """
            SELECT source_id, target_id
              FROM edges
             WHERE project = %s
               AND source_id IS NOT NULL AND target_id IS NOT NULL
               AND COALESCE(metadata ->> 'source', '') <> 'hierarchy';
            """,
            (project,),
        )
        for source_id, target_id in streamed:
            yield str(source_id), str(target_id)


def iter_edges(cursor: Cursor, project: str) -> list[tuple[str, str, str, str]]:
    """Read every edge, for rebuilding the graph outside the database."""
    cursor.execute(
        """
        SELECT source_id, target_id, relation_type,
               COALESCE(metadata ->> 'confidence', 'EXTRACTED')
          FROM edges
         WHERE project = %s
           AND COALESCE(metadata ->> 'source', '') <> 'hierarchy';
        """,
        (project,),
    )
    return cursor.fetchall()


def store_communities(
    cursor: Cursor, project: str, communities: dict[int, list[str]]
) -> int:
    """Write the community each node was clustered into back onto the node.

    Clustering runs over the merged graph, so this is what lets a node found
    by one producer share a community with nodes found by the other.
    """
    pairs = [
        (node_id, str(community_id))
        for community_id, members in communities.items()
        for node_id in members
    ]
    # Only the nodes whose community moved: rewriting every row made each run
    # a full-table update of nodes, whatever changed.
    for start in range(0, len(pairs), COMMUNITY_BATCH):
        batch = pairs[start : start + COMMUNITY_BATCH]
        cursor.execute(
            """
            UPDATE nodes AS n
               SET metadata = n.metadata || JSONB_BUILD_OBJECT('community', u.community)
              FROM UNNEST(%s::text[], %s::text[]) AS u (id, community)
             WHERE n.project = %s AND n.id = u.id
               AND n.metadata ->> 'community' IS DISTINCT FROM u.community;
            """,
            ([pair[0] for pair in batch], [pair[1] for pair in batch], project),
        )
    return len(pairs)


def inherit_communities(cursor: Cursor, project: str, file_paths: list[str]) -> int:
    """Put the entities these files hold that have no community into their file's.

    What a run that read a few files again does in place of clustering the
    whole project: those entities were written anew and carry none.
    """
    cursor.execute(
        """
        UPDATE nodes AS n
           SET metadata = n.metadata
               || JSONB_BUILD_OBJECT('community', f.metadata ->> 'community')
          FROM nodes AS f
         WHERE n.project = %s AND n.file_path = ANY(%s) AND n.type <> 'file'
           AND NOT n.metadata ? 'community'
           AND f.project = n.project AND f.file_path = n.file_path
           AND f.type = 'file' AND f.metadata ? 'community';
        """,
        (project, file_paths),
    )
    return int(cursor.rowcount)


def vector_literal(vector: list[float]) -> str:
    """Render a vector the way pgvector parses it.

    Written by hand rather than through the pgvector adapter: this stack has
    exactly two statements that carry a vector, and a dependency the image
    would have to build for that is not worth the two casts.
    """
    return "[" + ",".join(repr(float(value)) for value in vector) + "]"


class NodeGone(RuntimeError):
    """The node a chunk is written for was deleted by an index run."""


def lock_node(cursor: Cursor, project: str, node_id: str) -> None:
    """Hold a node's row until commit, so deleting it waits for its chunks."""
    cursor.execute(
        "SELECT 1 FROM nodes WHERE project = %s AND id = %s FOR KEY SHARE;",
        (project, node_id),
    )
    if cursor.fetchone() is None:
        raise NodeGone(f"{project}/{node_id} is no longer in the graph")


def replace_file_embeddings(
    cursor: Cursor,
    project: str,
    node_id: str,
    content_hash: str,
    model: str,
    rows: list[tuple[int, int, int, str, list[float]]],
    chunk_chars: int = 0,
) -> int:
    """Write one file's chunks, replacing whatever it had. Returns the count.

    Replaced rather than merged: a file that lost half its lines would
    otherwise keep the chunks that used to hold them, and they would go on
    matching a query about code the file no longer contains. The text gives
    the chunk its words and is not stored: it is read from the tree.
    """
    lock_node(cursor, project, node_id)
    cursor.execute(
        "DELETE FROM chunks WHERE project = %s AND node_id = %s AND kind = 'source';",
        (project, node_id),
    )
    for index, start_line, end_line, text, vector in rows:
        cursor.execute(
            """
            INSERT INTO chunks (
                project, node_id, chunk_index, start_line, end_line,
                words, content_hash, model, chunk_chars, chunker,
                embedding, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, lexical_words(%s), %s, %s, %s, %s,
                %s::vector, CURRENT_TIMESTAMP
            );
            """,
            (
                project,
                node_id,
                index,
                start_line,
                end_line,
                text,
                content_hash,
                model,
                chunk_chars,
                CHUNKER_REVISION,
                vector_literal(vector),
            ),
        )
    queue.recount(project)
    return len(rows)


def summaries_owed(
    cursor: Cursor, project: str, model: str, items: list[str]
) -> list[tuple[str, str, int, str]]:
    """Return (id, summary, line, path) of the nodes here with no current vector.

    An item is a node id, or a path standing for the file and what it holds.
    """
    cursor.execute(
        """
        SELECT n.id, n.summary,
               COALESCE(SUBSTRING(n.id FROM '@L([0-9]+)$')::int, 0),
               COALESCE(n.file_path, n.id)
          FROM nodes AS n
          LEFT JOIN chunks AS e
            ON e.project = n.project AND e.node_id = n.id AND e.kind = 'summary'
         WHERE n.project = %s AND (n.id = ANY(%s) OR n.file_path = ANY(%s))
           AND COALESCE(n.summary, '') <> ''
           AND n.type NOT IN ('external_import', 'external_symbol')
           AND (e.node_id IS NULL OR e.content_hash <> MD5(n.summary)
                OR e.model <> %s)
         ORDER BY n.id;
        """,
        (project, items, items, model),
    )
    return [
        (str(row[0]), str(row[1]), int(row[2]), str(row[3]))
        for row in cursor.fetchall()
    ]


def fill_owed_summary_vectors(cursor: Cursor, project: str, model: str) -> int:
    """Record every summary of a project with no vector by this model; count them.

    Reads the whole project, so it runs once for a project and a model.
    """
    if not owedwork.start_fill(cursor, project):
        return 0
    cursor.execute(
        """
        INSERT INTO owed_work (project, queue, item)
        SELECT n.project, %s, n.id
          FROM nodes AS n
          LEFT JOIN chunks AS e
            ON e.project = n.project AND e.node_id = n.id AND e.kind = 'summary'
         WHERE n.project = %s AND COALESCE(n.summary, '') <> ''
           AND n.type NOT IN ('external_import', 'external_symbol')
           AND (e.node_id IS NULL OR e.content_hash <> MD5(n.summary)
                OR e.model <> %s)
        ON CONFLICT DO NOTHING;
        """,
        (owedwork.SUMMARY_VECTORS, project, model),
    )
    found = cursor.rowcount
    owedwork.finish_fill(cursor, project, owedwork.SUMMARY_VECTORS, model)
    return found


def replace_summary_embedding(
    cursor: Cursor,
    project: str,
    node_id: str,
    summary: str,
    model: str,
    line: int,
    vector: list[float],
) -> None:
    """Write the one summary chunk of a node, replacing the one it had."""
    lock_node(cursor, project, node_id)
    cursor.execute(
        """
        INSERT INTO chunks (
            project, node_id, kind, chunk_index, start_line, end_line,
            words, content_hash, model, chunk_chars, chunker,
            embedding, updated_at
        )
        VALUES (
            %s, %s, 'summary', 0, %s, %s, lexical_words(%s), MD5(%s::text), %s,
            0, %s, %s::vector, CURRENT_TIMESTAMP
        )
        ON CONFLICT (project, node_id, kind, chunk_index) DO UPDATE SET
            start_line = EXCLUDED.start_line,
            end_line = EXCLUDED.end_line,
            words = EXCLUDED.words,
            content_hash = EXCLUDED.content_hash,
            model = EXCLUDED.model,
            chunker = EXCLUDED.chunker,
            embedding = EXCLUDED.embedding,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (
            project,
            node_id,
            line,
            line,
            summary,
            summary,
            model,
            CHUNKER_REVISION,
            vector_literal(vector),
        ),
    )
    queue.recount(project)


def entity_starts(
    cursor: Cursor, project: str, file_path: str
) -> list[tuple[int, str]]:
    """Return (start line, name) for the entities of one file that carry a line.

    The line is only in the id suffix the extractor writes, `::name@L<n>`.
    """
    cursor.execute(
        """
        SELECT SUBSTRING(id FROM '@L([0-9]+)$')::int, name
          FROM nodes
         WHERE project = %s AND file_path = %s AND type <> 'file'
           AND id ~ '@L[0-9]+$' AND type <> ALL(%s)
         ORDER BY 1, 2;
        """,
        (project, file_path, VALUE_TYPES),
    )
    return [(int(line), str(name)) for line, name in cursor.fetchall()]


def entity_lines(cursor: Cursor, project: str, file_path: str) -> list[tuple[str, int]]:
    """Return (id, start line) for the entities of one file that carry a line."""
    cursor.execute(
        """
        SELECT id, COALESCE(SUBSTRING(id FROM '@L([0-9]+)$')::int,
                            (metadata ->> 'line')::int)
          FROM nodes
         WHERE project = %s AND file_path = %s AND type <> 'file'
           AND (id ~ '@L[0-9]+$' OR metadata ? 'line') AND type <> ALL(%s)
         ORDER BY 2, 1;
        """,
        (project, file_path, VALUE_TYPES),
    )
    return [(str(node_id), int(line)) for node_id, line in cursor.fetchall()]


def entity_end(cursor: Cursor, project: str, node_id: str) -> int | None:
    """Return the last line its parser gave an entity, or None when it gave none."""
    cursor.execute(
        "SELECT (metadata ->> 'end_line')::int FROM nodes"
        " WHERE project = %s AND id = %s;",
        (project, node_id),
    )
    row = cursor.fetchone()
    return None if row is None or row[0] is None else int(row[0])


def save_entity_summaries(
    cursor: Cursor, project: str, summaries: list[tuple[str, str]]
) -> int:
    """Write generated (id, summary) pairs onto entities. Returns the count.

    Only a summary nothing better wrote is replaced, as on a file node.
    """
    written = 0
    for node_id, summary in summaries:
        cursor.execute(
            """
            UPDATE nodes
               SET summary = %s,
                   metadata = metadata || '{"summary_source": "auto"}'::JSONB
             WHERE project = %s AND id = %s
               AND COALESCE(metadata ->> 'summary_source', 'auto') = 'auto';
            """,
            (summary or None, project, node_id),
        )
        written += cursor.rowcount
    return written


def save_entity_docs(
    cursor: Cursor,
    project: str,
    docs: list[tuple[str, tuple[int, int, str] | None]],
) -> int:
    """Write the docstring chunk of each entity, or drop it. Returns the count.

    Its words are what the author wrote, kept when a model summary replaces
    the docstring. The vector is left out: nothing embeds this kind yet.
    An id named twice, as two same-named functions on one minified line are,
    keeps its first docstring.
    """
    chosen: dict[str, tuple[int, int, str] | None] = {}
    for node_id, doc in docs:
        if chosen.get(node_id) is None:
            chosen[node_id] = doc
    cursor.execute(
        "DELETE FROM chunks WHERE project = %s AND node_id = ANY(%s) "
        "AND kind = 'docstring';",
        (project, list(chosen)),
    )
    written = 0
    for node_id, doc in chosen.items():
        if doc is None:
            continue
        start_line, end_line, text = doc
        cursor.execute(
            """
            INSERT INTO chunks (
                project, node_id, kind, chunk_index, start_line, end_line,
                words, content_hash, model, chunk_chars, chunker, updated_at
            )
            VALUES (
                %s, %s, 'docstring', 0, %s, %s, lexical_words(%s), MD5(%s::text),
                '', 0, %s, CURRENT_TIMESTAMP
            );
            """,
            (project, node_id, start_line, end_line, text, text, CHUNKER_REVISION),
        )
        written += 1
    return written


def save_value_chunks(
    cursor: Cursor,
    project: str,
    values: list[tuple[str, tuple[tuple[int, int, str], ...]]],
    kind: str = "value",
) -> int:
    """Write the words of what each node holds by runs of lines. Returns the count.

    Like a docstring chunk, a value or section chunk keeps its lines and words
    alone.
    """
    cursor.execute(
        "DELETE FROM chunks WHERE project = %s AND node_id = ANY(%s) AND kind = %s;",
        (project, [node_id for node_id, _ in values], kind),
    )
    rows = [
        (
            project,
            node_id,
            kind,
            index,
            start_line,
            end_line,
            text,
            text,
            CHUNKER_REVISION,
        )
        for node_id, pieces in values
        for index, (start_line, end_line, text) in enumerate(pieces)
    ]
    if rows:
        cursor.executemany(
            """
            INSERT INTO chunks (
                project, node_id, kind, chunk_index, start_line, end_line,
                words, content_hash, model, chunk_chars, chunker, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, lexical_words(%s), MD5(%s::text),
                '', 0, %s, CURRENT_TIMESTAMP
            )
            ON CONFLICT (project, node_id, kind, chunk_index) DO NOTHING;
            """,
            rows,
        )
    return len(rows)


def embedding_coverage(
    cursor: Cursor,
    model: str,
    done: dict[str, set[str]],
    projects: list[str] | None = None,
) -> dict[str, dict[str, int]]:
    """How much of each project has vectors: chunks, files, files indexed, summaries.

    One pass over `projects`, or all of them, for the dashboard's gauges. `done` is
    each project's files the queue finished at their current hash, which is
    how an empty file - finished with no chunk at all - counts as embedded.
    A file with the embed skip bit is counted apart and left out of the rest.
    """
    coverage: dict[str, dict[str, int]] = {}

    def entry(project: str) -> dict[str, int]:
        return coverage.setdefault(
            str(project),
            {
                "chunks": 0,
                "summary_chunks": 0,
                "summaries": 0,
                "summaries_embedded": 0,
                "files": 0,
                "indexed_files": 0,
                "skipped": 0,
            },
        )

    cursor.execute(
        """
        SELECT project,
               COUNT(*) FILTER (WHERE kind = 'source'),
               COUNT(*) FILTER (WHERE kind = 'summary')
          FROM chunks
         WHERE (%s::text[] IS NULL OR project = ANY(%s::text[]))
         GROUP BY project;
        """,
        (projects, projects),
    )
    for project, chunks, summaries in cursor.fetchall():
        entry(project).update(chunks=int(chunks), summary_chunks=int(summaries))

    cursor.execute(
        """
        SELECT n.project,
               COUNT(*) FILTER (WHERE NOT s.skipped AND e.has_chunks),
               COUNT(*) FILTER (WHERE NOT s.skipped),
               COUNT(*) FILTER (WHERE s.skipped),
               ARRAY_AGG(n.file_path) FILTER (
                   WHERE NOT s.skipped AND NOT e.has_chunks
               )
          FROM nodes AS n
         CROSS JOIN LATERAL (
             SELECT (COALESCE((n.metadata ->> 'skip')::int, 0) & %s) <> 0
                    AS skipped
         ) AS s
         CROSS JOIN LATERAL (
             SELECT EXISTS (SELECT 1 FROM chunks AS c
                             WHERE c.project = n.project AND c.node_id = n.id
                               AND c.kind = 'source') AS has_chunks
         ) AS e
         -- A file node without a path names no file - the tree root arrives
         -- as one - so it can never be embedded.
         WHERE n.type = 'file' AND n.file_path IS NOT NULL
           AND (%s::text[] IS NULL OR n.project = ANY(%s::text[]))
         GROUP BY n.project;
        """,
        (SKIP_EMBED, projects, projects),
    )
    for project, files, indexed, skipped, bare in cursor.fetchall():
        finished = done.get(str(project), set())
        empty = sum(1 for path in bare or [] if path in finished)
        entry(project).update(
            files=int(files) + empty, indexed_files=int(indexed), skipped=int(skipped)
        )

    # The same predicate summaries_owed negates, so owed is total minus this.
    cursor.execute(
        """
        SELECT n.project, COUNT(*),
               COUNT(*) FILTER (WHERE e.content_hash = MD5(n.summary)
                                  AND e.model = %s)
          FROM nodes AS n
          LEFT JOIN chunks AS e
            ON e.project = n.project AND e.node_id = n.id AND e.kind = 'summary'
         WHERE COALESCE(n.summary, '') <> ''
           AND n.type NOT IN ('external_import', 'external_symbol')
           AND (%s::text[] IS NULL OR n.project = ANY(%s::text[]))
         GROUP BY n.project;
        """,
        (model, projects, projects),
    )
    for project, described, embedded in cursor.fetchall():
        entry(project).update(
            summaries=int(described), summaries_embedded=int(embedded)
        )
    return coverage


def summary_coverage(
    cursor: Cursor, projects: list[str] | None = None
) -> dict[str, dict[str, Any]]:
    """How much of each project the model has described, out of how much there is.

    The three counts are read against each other: `llm` is what a model wrote,
    `manual` is what a person wrote through the MCP tool and is never
    overwritten, and the rest carry the line the parser took from the head of
    the file. A node with the summarize skip bit is counted apart, not owed.
    A summary of a text its file no longer has is not counted as described.
    """
    cursor.execute(
        """
        SELECT n.project,
               CASE
                   WHEN n.type = 'file' THEN 'files'
                   WHEN n.type = 'directory' THEN 'directories'
                   ELSE 'entities'
               END,
               COUNT(*) FILTER (WHERE NOT s.skipped),
               COUNT(*) FILTER (
                   WHERE NOT s.skipped AND n.metadata ->> 'summary_source' = 'llm'
                     AND (i.hash <> n.metadata ->> 'summary_file_hash') IS NOT TRUE
               ),
               COUNT(*) FILTER (
                   WHERE NOT s.skipped
                     AND n.metadata ->> 'summary_source' = 'manual'
               ),
               COUNT(*) FILTER (WHERE s.skipped)
          FROM nodes AS n
          LEFT JOIN indexed_files AS i
            ON i.project = n.project AND i.file_path = n.file_path
         CROSS JOIN LATERAL (
             SELECT (COALESCE((n.metadata ->> 'skip')::int, 0) & %s) <> 0
                    AS skipped
         ) AS s
         WHERE ((n.type = 'file' AND n.file_path IS NOT NULL)
                OR n.type = 'directory'
                OR (n.type <> 'file' AND n.file_path IS NOT NULL
                    AND (n.id ~ '@L[0-9]+$' OR n.metadata ? 'line')
                    AND n.type <> ALL(%s)))
           AND (%s::text[] IS NULL OR n.project = ANY(%s::text[]))
         GROUP BY 1, 2;
        """,
        (SKIP_SUMMARIZE, VALUE_TYPES, projects, projects),
    )
    coverage: dict[str, dict[str, Any]] = {}
    for project, level, total, described, manual, skipped in cursor.fetchall():
        entry = coverage.setdefault(
            str(project),
            {
                "files": 0,
                "described": 0,
                "manual": 0,
                "skipped": 0,
                "levels": {
                    name: {"total": 0, "described": 0, "manual": 0, "skipped": 0}
                    for name in ("directories", "entities")
                },
            },
        )
        if level == "files":
            entry.update(
                files=int(total),
                described=int(described),
                manual=int(manual),
                skipped=int(skipped),
            )
        else:
            entry["levels"][str(level)] = {
                "total": int(total),
                "described": int(described),
                "manual": int(manual),
                "skipped": int(skipped),
            }
    return coverage


def placeholder_edges(
    cursor: Cursor, project: str, prefixes: list[str]
) -> list[tuple[str, str, str]]:
    """Read the edges into placeholder nodes whose id opens with a prefix."""
    cursor.execute(
        """
        SELECT e.source_id, e.target_id, e.relation_type
          FROM edges AS e
          JOIN nodes AS n ON n.project = e.project AND n.id = e.target_id
         WHERE e.project = %s
           AND n.type IN ('external_import', 'external_symbol')
           AND e.target_id LIKE ANY (%s);
        """,
        (project, [f"{prefix}%" for prefix in prefixes]),
    )
    return [(str(row[0]), str(row[1]), str(row[2])) for row in cursor.fetchall()]


def built_images(cursor: Cursor, project: str) -> list[tuple[str, str, str]]:
    """Read the images a service both names and builds: image, target, service."""
    cursor.execute(
        """
        SELECT u.target_id, b.target_id, u.source_id
          FROM edges AS u
          JOIN edges AS b
            ON b.project = u.project AND b.source_id = u.source_id
           AND b.relation_type = 'builds'
         WHERE u.project = %s AND u.relation_type = 'uses_image';
        """,
        (project,),
    )
    return [(str(row[0]), str(row[1]), str(row[2])) for row in cursor.fetchall()]


def replace_project_links(
    cursor: Cursor,
    project: str,
    exports: list[tuple[str, str, str]],
    imports: list[tuple[str, str, str, str]],
) -> None:
    """Rewrite what an index run found a project to provide and to take.

    An export declared by hand is kept, and wins a name the run found too.
    """
    cursor.execute(
        "DELETE FROM provided_names WHERE project = %s AND origin = 'auto';",
        (project,),
    )
    cursor.execute("DELETE FROM taken_names WHERE project = %s;", (project,))
    for kind, name, node_id in exports:
        cursor.execute(
            """
            INSERT INTO provided_names (project, kind, name, node_id, origin)
            VALUES (%s, %s, %s, %s, 'auto')
            ON CONFLICT (project, kind, name) DO NOTHING;
            """,
            (project, kind, name, truncate(node_id, MAX_NODE_ID_LENGTH)),
        )
    for kind, name, source_id, relation_type in imports:
        cursor.execute(
            """
            INSERT INTO taken_names (
                project, kind, name, source_id, relation_type
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING;
            """,
            (
                project,
                kind,
                name,
                truncate(source_id, MAX_NODE_ID_LENGTH),
                truncate(relation_type, MAX_TYPE_LENGTH),
            ),
        )


def replace_network_names(
    cursor: Cursor, project: str, rows: list[tuple[str, str, str]]
) -> None:
    """Rewrite the networks and addresses an index run found in a project."""
    cursor.execute("DELETE FROM network_names WHERE project = %s;", (project,))
    cursor.executemany(
        """
        INSERT INTO network_names (project, cidr, source_id, role)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT DO NOTHING;
        """,
        [
            (project, cidr, truncate(source_id, MAX_NODE_ID_LENGTH), role)
            for cidr, source_id, role in rows
        ],
    )


def count_project_links(cursor: Cursor, project: str) -> tuple[int, int]:
    """Count the names a project takes that are linked, and that are ambiguous."""
    cursor.execute(
        """
        SELECT (SELECT count(DISTINCT (l.kind, l.name)) FROM project_links AS l
                 WHERE l.source_project = %s AND l.origin = 'matched'),
               (SELECT count(*) FROM (
                    SELECT i.kind, i.name
                      FROM taken_names AS i
                      JOIN provided_names AS e
                        ON e.kind = i.kind AND e.name = i.name
                     WHERE i.project = %s
                     GROUP BY i.kind, i.name
                    HAVING count(DISTINCT e.project) > 1
                       AND NOT bool_or(e.project = i.project)
                ) AS ambiguous);
        """,
        (project, project),
    )
    row = cursor.fetchone()
    return (int(row[0]), int(row[1])) if row else (0, 0)


def files_linking_into(cursor: Cursor, project: str, rel_path: str) -> set[str]:
    """Return the other files with an edge into something a file declares."""
    cursor.execute(
        """
        SELECT DISTINCT s.file_path
          FROM nodes AS t
          JOIN edges AS e ON e.project = t.project AND e.target_id = t.id
          JOIN nodes AS s ON s.project = e.project AND s.id = e.source_id
         WHERE t.project = %s AND t.file_path = %s AND t.type <> 'file'
           AND s.file_path IS NOT NULL AND s.file_path <> %s;
        """,
        (project, rel_path, rel_path),
    )
    return {str(row[0]) for row in cursor.fetchall()}


def indexed_paths(cursor: Cursor, project: str) -> set[str]:
    """Return the files a hash is stored for, as the last run left them."""
    cursor.execute(
        "SELECT file_path FROM indexed_files WHERE project = %s;", (project,)
    )
    return {str(row[0]) for row in cursor.fetchall()}


def drop_file_entities(
    cursor: Cursor, project: str, rel_path: str, keep: list[str]
) -> int:
    """Delete the entities of a file not in `keep`, with what hangs on them."""
    cursor.execute(
        """
        DELETE FROM nodes
        WHERE project = %s AND file_path = %s AND type <> 'file'
          AND NOT (id = ANY(%s))
        RETURNING id;
        """,
        (project, rel_path, keep),
    )
    return drop_dependents(cursor, project)


def replace_code_references(
    cursor: Cursor,
    project: str,
    rel_path: str,
    rows: list[tuple[str, str, str, str, int]],
) -> None:
    """Rewrite what one file refers to: (source id, kind, name, receiver, line)."""
    cursor.execute(
        "DELETE FROM code_references WHERE project = %s AND file_path = %s;",
        (project, rel_path),
    )
    if rows:
        cursor.executemany(
            "INSERT INTO code_references "
            "(project, file_path, source_id, kind, name, receiver, line) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s);",
            [
                (
                    project,
                    rel_path,
                    truncate(source_id, MAX_NODE_ID_LENGTH),
                    truncate(kind, MAX_REFERENCE_KIND_LENGTH),
                    truncate(name, MAX_NAME_LENGTH),
                    truncate(receiver, MAX_NAME_LENGTH),
                    line,
                )
                for source_id, kind, name, receiver, line in rows
            ],
        )


def code_references_of(
    cursor: Cursor, project: str, paths: list[str]
) -> list[tuple[str, str, str, str, str]]:
    """Read (file, source id, kind, name, receiver) for these files."""
    cursor.execute(
        """
        SELECT file_path, source_id, kind, name, receiver
          FROM code_references
         WHERE project = %s AND file_path = ANY(%s)
         ORDER BY file_path, line;
        """,
        (project, paths),
    )
    return [tuple(str(value) for value in row) for row in cursor.fetchall()]


def code_references_by_kind(
    cursor: Cursor, project: str, kind: str
) -> list[tuple[str, str, str, str]]:
    """Read (file, source id, name, receiver) of one kind of reference."""
    cursor.execute(
        """
        SELECT file_path, source_id, name, receiver
          FROM code_references
         WHERE project = %s AND kind = %s;
        """,
        (project, kind),
    )
    return [tuple(str(value) for value in row) for row in cursor.fetchall()]


def files_referring(
    cursor: Cursor,
    project: str,
    kinds: list[str],
    names: list[str],
    receivers: list[str],
) -> set[str]:
    """Return the files whose references name one of these, matched lowercase."""
    if not names and not receivers:
        return set()
    cursor.execute(
        """
        SELECT DISTINCT file_path
          FROM code_references
         WHERE project = %s AND kind = ANY(%s)
           AND (lower(name) = ANY(%s) OR lower(receiver) = ANY(%s));
        """,
        (project, kinds, names, receivers),
    )
    return {str(row[0]) for row in cursor.fetchall()}


def code_symbols(
    cursor: Cursor, project: str, source: str, types: list[str]
) -> list[tuple[str, str, str, str]]:
    """Read (id, name, type, file) of the symbols one producer wrote."""
    cursor.execute(
        """
        SELECT id, name, type, file_path
          FROM nodes
         WHERE project = %s AND type = ANY(%s) AND metadata ->> 'source' = %s;
        """,
        (project, types, source),
    )
    return [tuple(str(value) for value in row) for row in cursor.fetchall()]


def typed_nodes(
    cursor: Cursor, project: str, source: str, node_type: str
) -> list[tuple[str, dict[str, object]]]:
    """Read (id, metadata) of the nodes of one type one producer wrote."""
    cursor.execute(
        """
        SELECT id, metadata
          FROM nodes
         WHERE project = %s AND type = %s AND metadata ->> 'source' = %s;
        """,
        (project, node_type, source),
    )
    return [(str(node_id), dict(meta or {})) for node_id, meta in cursor.fetchall()]


def edges_out_of(
    cursor: Cursor, project: str, source_ids: list[str], relations: list[str]
) -> list[tuple[str, str, str, dict[str, object]]]:
    """Read (source, target, relation, metadata) of these relations from these nodes."""
    if not source_ids:
        return []
    cursor.execute(
        """
        SELECT source_id, target_id, relation_type, metadata
          FROM edges
         WHERE project = %s AND source_id = ANY(%s) AND relation_type = ANY(%s);
        """,
        (project, source_ids, relations),
    )
    return [
        (str(source), str(target), str(relation), dict(meta or {}))
        for source, target, relation, meta in cursor.fetchall()
    ]


def replace_route_paths(
    cursor: Cursor, project: str, rows: list[tuple[str, str, str, bool]]
) -> None:
    """Rewrite the (route id, method, full path, mounted) rows of a project."""
    cursor.execute("DELETE FROM route_paths WHERE project = %s;", (project,))
    cursor.executemany(
        """
        INSERT INTO route_paths (project, node_id, method, full_path, mounted)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING;
        """,
        [
            (
                project,
                truncate(node_id, MAX_NODE_ID_LENGTH),
                method[:MAX_METHOD_LENGTH],
                path[:MAX_ROUTE_PATH_LENGTH],
                mounted,
            )
            for node_id, method, path, mounted in rows
        ],
    )


def symbol_names_of(
    cursor: Cursor, project: str, source: str, file_paths: list[str]
) -> set[str]:
    """Return the names of the entities one producer wrote for these files."""
    cursor.execute(
        """
        SELECT DISTINCT name
          FROM nodes
         WHERE project = %s AND file_path = ANY(%s) AND type <> 'file'
           AND metadata ->> 'source' = %s;
        """,
        (project, file_paths, source),
    )
    return {str(row[0]) for row in cursor.fetchall()}


def sourced_edges(
    cursor: Cursor, project: str, source: str, relation: str
) -> list[tuple[str, str]]:
    """Read (source id, target id) of one relation one producer wrote."""
    cursor.execute(
        """
        SELECT source_id, target_id
          FROM edges
         WHERE project = %s AND relation_type = %s AND metadata ->> 'source' = %s;
        """,
        (project, relation, source),
    )
    return [(str(source_id), str(target_id)) for source_id, target_id in cursor]


def replace_edges_from(
    cursor: Cursor,
    project: str,
    source: str,
    relations: list[str],
    source_ids: list[str],
    edges: list[tuple[str, str, str, dict[str, object]]],
) -> None:
    """Rewrite the edges of these relations one producer drew from these nodes.

    `edges` is (source id, target id, relation, metadata); the producer tag is
    added to the metadata. An edge another producer drew passes to this one,
    as a node does, so that producer's clearing pass no longer takes it.
    """
    cursor.execute(
        """
        DELETE FROM edges
        WHERE project = %s AND metadata ->> 'source' = %s
          AND relation_type = ANY(%s) AND source_id = ANY(%s);
        """,
        (project, source, relations, source_ids),
    )
    if edges:
        cursor.executemany(
            "INSERT INTO edges (project, source_id, target_id, relation_type, "
            "metadata) VALUES (%s, %s, %s, %s, %s::JSONB) "
            "ON CONFLICT (project, source_id, target_id, relation_type) "
            "DO UPDATE SET metadata = EXCLUDED.metadata;",
            [
                (
                    project,
                    source_id,
                    target_id,
                    truncate(relation, MAX_TYPE_LENGTH),
                    json.dumps({**metadata, "source": source}),
                )
                for source_id, target_id, relation, metadata in edges
            ],
        )


def drop_edges_into(
    cursor: Cursor,
    project: str,
    source: str,
    relation: str,
    target_ids: list[str],
    keep_sources: list[str],
) -> None:
    """Delete one relation one producer drew into these nodes from elsewhere."""
    cursor.execute(
        """
        DELETE FROM edges
        WHERE project = %s AND metadata ->> 'source' = %s
          AND relation_type = %s AND target_id = ANY(%s)
          AND NOT (source_id = ANY(%s));
        """,
        (project, source, relation, target_ids, keep_sources),
    )


def replace_sourced_edges(
    cursor: Cursor,
    project: str,
    source: str,
    edges: list[tuple[str, str, str]],
) -> None:
    """Rewrite the edges one producer owns: (source id, target id, relation)."""
    cursor.execute(
        "DELETE FROM edges WHERE project = %s AND metadata ->> 'source' = %s;",
        (project, source),
    )
    for source_id, target_id, relation in edges:
        insert_edge(cursor, project, source_id, target_id, relation, {"source": source})


# The nodes a search matches by their summary. A symbol's generated summary
# is its docstring, already in the chunk it sits in.
SUMMARY_MATCHED = (
    "(n.type IN ('file', 'directory')"
    " OR n.metadata ->> 'summary_source' IN ('llm', 'manual'))"
)


def save_summary_words(cursor: Cursor, project: str, node_ids: list[str]) -> None:
    """Rewrite the summary words of these nodes from what `nodes` holds now."""
    cursor.execute(
        "DELETE FROM summary_words WHERE project = %s AND node_id = ANY(%s);",
        (project, node_ids),
    )
    cursor.execute(
        f"""
        INSERT INTO summary_words (project, node_id, words, summary_hash)
        SELECT n.project, n.id, lexical_words(n.summary), md5(n.summary)
          FROM nodes AS n
         WHERE n.project = %s AND n.id = ANY(%s)
           AND n.summary <> '' AND {SUMMARY_MATCHED};
        """,  # noqa: S608
        (project, node_ids),
    )


def refresh_file_summary_words(
    cursor: Cursor, project: str, file_paths: list[str], node_ids: list[str]
) -> int:
    """Rewrite the summary words of what these files hold, and of `node_ids`."""
    cursor.execute(
        "SELECT id FROM nodes WHERE project = %s AND file_path = ANY(%s);",
        (project, file_paths),
    )
    ids = [str(row[0]) for row in cursor.fetchall()] + node_ids
    if ids:
        save_summary_words(cursor, project, ids)
    return len(ids)


def fill_summary_words(cursor: Cursor, project: str, batch: int | None = None) -> int:
    """Write the summary words a project owes, `batch` rows at most; count them.

    Owed is a node with no row, or with the row of another summary.
    """
    cursor.execute(
        f"""
        INSERT INTO summary_words (project, node_id, words, summary_hash)
        SELECT n.project, n.id, lexical_words(n.summary), md5(n.summary)
          FROM nodes AS n
          LEFT JOIN summary_words AS w
            ON w.project = n.project AND w.node_id = n.id
         WHERE n.project = %s
           AND n.summary <> '' AND {SUMMARY_MATCHED}
           AND (w.node_id IS NULL OR w.summary_hash <> md5(n.summary))
         LIMIT %s
        ON CONFLICT (project, node_id) DO UPDATE SET
            words = EXCLUDED.words,
            summary_hash = EXCLUDED.summary_hash;
        """,  # noqa: S608
        (project, batch),
    )
    return int(cursor.rowcount)


def finish_summary_words(cursor: Cursor, project: str) -> None:
    """Drop the rows of nodes no longer matched by summary; record the project."""
    cursor.execute(
        f"""
        DELETE FROM summary_words AS w
         WHERE w.project = %s
           AND NOT EXISTS (
                 SELECT 1 FROM nodes AS n
                  WHERE n.project = w.project AND n.id = w.node_id
                    AND n.summary <> '' AND {SUMMARY_MATCHED}
               );
        """,  # noqa: S608
        (project,),
    )
    cursor.execute(
        """
        INSERT INTO summary_words_filled (project) VALUES (%s)
        ON CONFLICT (project) DO UPDATE SET filled_at = CURRENT_TIMESTAMP;
        """,
        (project,),
    )


def refresh_summary_words(cursor: Cursor, project: str) -> int:
    """Bring a project's summary words up to its nodes; count the rows written."""
    written = fill_summary_words(cursor, project)
    finish_summary_words(cursor, project)
    return written


def advance_summary_words(
    cursor: Cursor, batch: int = SUMMARY_WORDS_BATCH
) -> tuple[str, int, bool] | None:
    """Fill one batch of the first project not yet filled.

    Returns the project, the rows written and whether that finished it, or
    None when every project is filled. The record projects are left out: their
    rows are written by statements of their own, and a search parses them.
    """
    cursor.execute(
        """
        SELECT p.name FROM projects AS p
         WHERE NOT (p.name = ANY(%s))
           AND NOT EXISTS (
                 SELECT 1 FROM summary_words_filled AS f WHERE f.project = p.name
               )
         ORDER BY p.name
         LIMIT 1;
        """,
        (list(RECORD_PROJECTS),),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    project = str(row[0])
    written = fill_summary_words(cursor, project, batch)
    done = written < batch
    if done:
        finish_summary_words(cursor, project)
    return project, written, done

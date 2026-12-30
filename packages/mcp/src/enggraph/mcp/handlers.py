"""What each tool does with a call: one function per tool, and the dispatch."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from enggraph.core import authn, db, jsjson, queue
from enggraph.core.config import ENTITY_SEPARATOR
from enggraph.core.identifiers import ROOT_ID, parent_of
from enggraph.mcp import collate, commits, oldparser, paths, provenance
from enggraph.mcp.context import (
    DEFAULT_SEEDS,
    DEFAULT_TOKEN_BUDGET,
    MAX_SEEDS,
    MAX_TOKEN_BUDGET,
    MIN_TOKEN_BUDGET,
    build_context,
)
from enggraph.mcp.deadline import Deadline, DeadlineHit, Stopwatch
from enggraph.mcp.errors import ToolError, message
from enggraph.mcp.knowledge import (
    SUGGESTION_GROUPS,
    group_suggestions,
    knowledge_counts,
    knowledge_for,
    narrow_ids,
    parse_node_refs,
    ref_fields,
    replace_record_nodes,
    require_nodes,
    with_nodes,
)
from enggraph.mcp.links import (
    DEFAULT_LINK_DEPTH,
    FOUND_KINDS,
    LINK_DIRECTIONS,
    LINK_KINDS,
    MAX_LINK_DEPTH,
    drop_export,
    drop_relation,
    find_name,
    link_summary,
    node_exists,
    node_links,
    normalize_name,
    project_links,
    save_export,
    save_relation,
)
from enggraph.mcp.nodes import find_nodes
from enggraph.mcp.overview import (
    DEFAULT_OVERVIEW_BUDGET,
    DEFAULT_OVERVIEW_DEPTH,
    MAX_OVERVIEW_DEPTH,
    build_overview,
)
from enggraph.mcp.refs import (
    read_names,
    read_system,
    read_url,
    replace_record_names,
    stored_name,
    with_names,
)
from enggraph.mcp.related import arrange
from enggraph.mcp.scope import (
    CALLER,
    DEFAULT_TEXT_LINES,
    DROP_REPORT,
    MAX_RESULTS,
    MAX_TEXT_LINES,
    ORGANIZATION_TYPE,
    Args,
    Result,
    attached_to,
    check_access,
    describe_drop,
    describe_holders,
    describe_members,
    describe_project,
    empty_organization,
    expand_record_scope,
    given,
    held_projects,
    read_bounded,
    read_detail,
    read_expand,
    read_hops,
    read_limit,
    read_node_filter,
    read_optional_string,
    read_plan_scope,
    read_project,
    read_record_scope,
    read_scope,
    read_search_project,
    read_search_scope,
    read_tags,
    require_project,
    require_string,
    scoped_record_id,
    text_result,
    write_needs_member,
)
from enggraph.mcp.search import MODES, hybrid_search, mode_note, semantic_note
from enggraph.mcp.skills import effective_skills, skill_path, stamp
from enggraph.mcp.symbols import (
    DEFAULT_IMPACT_DEPTH,
    DEFAULT_SYMBOL_HOPS,
    MAX_SYMBOL_HOPS,
    find_definition,
    find_symbol,
    impact_analysis,
)
from enggraph.mcp.tools import (
    ISSUES_PROJECT,
    MEMORY_PROJECT,
    PLANS_PROJECT,
    REFS_PROJECT,
    SUGGESTIONS_PROJECT,
)
from enggraph.mcp.trace import DEFAULT_TRACE_STEPS, MAX_TRACE_STEPS, trace_node
from enggraph.mcp.worker import drop_project, grep_trees

LOG = logging.getLogger(__name__)

# What a listing without a `limit` of its own answers with at most.
MAX_LISTED = 1000
IMPACT_BUCKETS = (
    "direct",
    "indirect",
    "tests",
    "public_api",
    "configuration",
    "cross_project",
)
# Characters of text one call may carry, all its arguments together.
MAX_CALL_CHARS = 1_000_000
MAX_PATH_NODES = 20_000
MAX_STEP_EDGES = 5_000


def present(args: Args, key: str) -> bool:
    """Say whether a call carried an argument at all, null included."""
    return args is not None and key in args


def json_result(value: Any) -> Result:  # noqa: ANN401
    """Wrap a value into a tool answer, with the origin of its text named."""
    return text_result(jsjson.dumps(provenance.stamp(value), 2))


def read_typed(
    args: Args,
    key: str,
    kind: type,
    word: str,
    fallback: Any,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """Read an optional argument that must be of one JSON type when given."""
    if not present(args, key):
        return fallback
    value = given(args, key)
    if not isinstance(value, kind):
        raise ToolError(f'Argument "{key}" must be {word}')
    return value


def known_project(name: str) -> bool:
    """Say whether a project of this name is registered."""
    return bool(db.query("SELECT 1 FROM projects WHERE name = $1", [name]))


def list_projects(args: Args, session_project: str | None) -> Result:
    """List every project, with what holds it and what it holds."""
    return json_result(
        db.query(
            """SELECT p.name, p.type, p.description, p.root_path, p.indexed_at,
                  COUNT(n.id) AS nodes,
                  (SELECT coalesce(json_agg(m.project
                            ORDER BY m.created_at, m.project), '[]'::json)
                     FROM org_members AS m
                    WHERE m.organization = p.name) AS members,
                  (SELECT coalesce(json_agg(m.organization
                            ORDER BY m.created_at, m.organization), '[]'::json)
                     FROM org_members AS m
                    WHERE m.project = p.name) AS organizations
             FROM projects AS p
             LEFT JOIN nodes AS n ON n.project = p.name
            GROUP BY p.name, p.type, p.description, p.root_path, p.indexed_at
            ORDER BY p.name
            LIMIT $1""",
            [MAX_LISTED],
        )
    )


def drop_project_tool(args: Args, session_project: str | None) -> Result:
    """Report what a drop costs, and drop only when confirmed."""
    # The project to drop is the one named in the call, never the session's.
    target = require_project(require_string(args, "name"))
    confirm = read_typed(args, "confirm", bool, "a boolean", False)
    report = db.query(DROP_REPORT, [target])[0]
    if confirm:
        # No table holds a key, so the worker API names every table the rows
        # live in and deletes them in one transaction.
        drop_project(target)
    return text_result(describe_drop(target, report, confirm))


def save_plan(args: Args, session_project: str | None) -> Result:
    """Write a plan, and the code it is about when that is named."""
    plan_id = require_string(args, "plan_id")
    title = require_string(args, "title")
    content = require_string(args, "content")
    status = read_typed(args, "status", str, "a string", "active")
    plan_type = read_typed(args, "type", str, "a string", "plan")

    explicit, project = read_plan_scope(args, session_project)
    # Storing a plan under no project at all is a decision, so it has to be
    # made rather than fallen into by omission.
    if not explicit and project is None:
        raise ToolError(
            'Argument "project" is required: this session was opened on /mcp '
            'without naming one. Name the project the plan is about, or "*" '
            "to save it as a global plan."
        )
    refs = parse_node_refs(given(args, "nodes"), project or session_project)
    if refs is not None:
        require_nodes(refs)

    with db.transaction() as client:
        # Re-created rather than assumed: a dropped built-in row would leave
        # every later save naming a project that is not there.
        client.query(
            """INSERT INTO projects (name, root_path, type)
             VALUES ($1, 'plans://agent', 'plans')
             ON CONFLICT (name) DO NOTHING""",
            [PLANS_PROJECT],
        )
        client.query(
            """INSERT INTO nodes (
               project, id, name, type, content, metadata
             )
             VALUES ($1, $2, $3, $4, $5,
                     JSONB_BUILD_OBJECT(
                       'about', $6::text,
                       'status', $7::text,
                       'summary_source', 'manual',
                       'updated_at', to_char(
                         now() AT TIME ZONE 'UTC',
                         'YYYY-MM-DD"T"HH24:MI:SS"Z"'
                       )
                     ))
             ON CONFLICT (project, id) DO UPDATE SET
               name = EXCLUDED.name,
               type = EXCLUDED.type,
               content = EXCLUDED.content,
               metadata = nodes.metadata || EXCLUDED.metadata""",
            [PLANS_PROJECT, plan_id, title, plan_type, content, project, status],
        )
        if refs is not None:
            replace_record_nodes(client, PLANS_PROJECT, plan_id, refs)
        # A prompt is about what its plan is about, wherever the plan moves.
        client.query(
            """UPDATE prompts SET about = $1
                WHERE plan_id = $2 AND about IS DISTINCT FROM $1""",
            [project, plan_id],
        )

    where = "global" if project is None else f"project {project}"
    text = [f"Plan {plan_id} successfully saved ({where})."]
    # Never changed silently: the item is the user's record of what is done.
    for item in db.query(
        """SELECT roadmap_id, id, title, status FROM roadmap_items
            WHERE plan_id = $1 ORDER BY roadmap_id, position, id""",
        [plan_id],
    ):
        text.append(
            f'Roadmap item {item["roadmap_id"]}/{item["id"]} ("{item["title"]}") '
            f'is carried by this plan and stands at "{item["status"]}": set its '
            "status with save_roadmap_item when the plan's state changes it."
        )
    for issue in db.query(
        """SELECT id, name AS title FROM nodes
            WHERE project = $1 AND type = 'issue'
              AND metadata ->> 'plan_id' = $2
              AND metadata ->> 'status' = 'open'
            ORDER BY id""",
        [ISSUES_PROJECT, plan_id],
    ):
        text.append(
            f'Issue {issue["id"]} ("{issue["title"]}") is carried by this plan '
            "and is open: close it with save_issue, naming the commit, once the "
            "work has landed."
        )
    # The tag is free text with nothing to check it, so a typo would
    # otherwise store a plan under a name no session ever asks for.
    if project is not None and not known_project(project):
        text.append(
            f'No indexed project named "{project}". The plan was '
            "stored anyway and will be listed once one is indexed under "
            "that name."
        )
    return text_result("\n".join(text))


def without_content(rows: list[db.Row]) -> list[db.Row]:
    """Drop the text of listed records, which is what overflows a listing."""
    return [
        {key: value for key, value in row.items() if key != "content"} for row in rows
    ]


ALIASES_SHOWN = 10


def resolve_alias(
    noun: str, wanted: str, exact: list[str], found: list[str], hint: str
) -> str | Result:
    """Pick the one record an unknown id stands for, or say why there is none.

    `found` holds the ids the alias matched; `exact` the ids it was read under.
    """
    if set(exact).intersection(found):
        # The id exists, and another filter of the read left it out.
        return json_result([])
    if len(found) == 1:
        return found[0]
    if not found:
        return text_result(f'No {noun} "{wanted}", by id or by alias. {hint}')
    names = ", ".join(found[:ALIASES_SHOWN])
    more = ", and more" if len(found) > ALIASES_SHOWN else ""
    return text_result(
        f'No {noun} "{wanted}", and the alias fits several: {names}{more}. '
        "Read one by its full id."
    )


def resolved(rows: list[db.Row], wanted: str) -> list[db.Row]:
    """Name the alias a record was read by, next to the id it resolved to."""
    return [{**row, "resolved_from": wanted} for row in rows]


def get_plans(args: Args, session_project: str | None) -> Result:
    """List the plans of a scope, of one status and one type, or read one."""
    plan_id = read_optional_string(args, "plan_id")
    status: str | None = read_typed(args, "status", str, "a string", "active")
    # Defaulted like the status: an unfiltered listing would put a template
    # where an agent reads approved pending work.
    plan_type: str | None = read_typed(args, "type", str, "a string", "plan")
    if status == "*" or plan_id is not None:
        status = None
    if plan_type == "*" or plan_id is not None:
        plan_type = None

    # A null scope is no filter at all; an organization widens to itself and
    # its members. A plan id is unique across the database.
    _, project = read_plan_scope(args, session_project)
    about = None if plan_id is not None else expand_record_scope(project)
    attached = attached_to(
        PLANS_PROJECT, read_node_filter(args, project or session_project)
    )

    def select(one: str | None) -> list[db.Row]:
        return db.query(
            """SELECT id,
                      metadata ->> 'about' AS project,
                      name AS title,
                      content,
                      metadata ->> 'status' AS status,
                      type,
                      metadata - 'about' - 'status' - 'summary_source'
                        - 'updated_at' AS metadata,
                      created_at,
                      metadata ->> 'updated_at' AS updated_at
                 FROM nodes
                WHERE project = $1
                  AND ($2::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($2)
                       OR metadata ->> 'about' IS NULL)
                  AND ($3::text IS NULL OR metadata ->> 'status' = $3)
                  AND ($4::text IS NULL OR type = $4)
                  AND ($5::text[] IS NULL OR id = ANY ($5))
                  AND ($6::text IS NULL OR id = $6)
                ORDER BY (metadata ->> 'about' IS NULL),
                         metadata ->> 'about',
                         metadata ->> 'updated_at' DESC
                LIMIT $7""",
            [PLANS_PROJECT, about, status, plan_type, attached, one, MAX_LISTED],
        )

    rows = select(plan_id)
    if plan_id is None:
        rows = without_content(rows)
    elif not rows:
        found = db.query(
            """SELECT id FROM nodes
                WHERE project = $1
                  AND ($2::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($2)
                       OR metadata ->> 'about' IS NULL)
                  AND (id = $3 OR right(id, length($3) + 1) = '-' || $3)
                ORDER BY id
                LIMIT $4""",
            [PLANS_PROJECT, expand_record_scope(project), plan_id, ALIASES_SHOWN + 1],
        )
        picked = resolve_alias(
            "plan",
            plan_id,
            [plan_id],
            [row["id"] for row in found],
            "get_plans without plan_id lists them.",
        )
        if not isinstance(picked, str):
            return picked
        rows = resolved(select(picked), plan_id)
    return json_result(with_items(with_prompts(with_nodes(PLANS_PROJECT, rows))))


DROP_PLAN = """WITH gone AS (
             DELETE FROM nodes
              WHERE project = $1 AND id = $2
          RETURNING project AS holder, id,
                    metadata ->> 'about' AS project,
                    name AS title,
                    metadata ->> 'status' AS status
           ), links AS (
             DELETE FROM record_links AS r USING gone
              WHERE r.record_project = gone.holder AND r.record_id = gone.id
           )
           SELECT project, title, status FROM gone"""


def with_prompts(rows: list[db.Row]) -> list[db.Row]:
    """Add `prompts` to every plan: the id and status of each, newest first."""
    if not rows:
        return rows
    found = db.query(
        """SELECT plan_id, id, status FROM prompts
            WHERE plan_id = ANY ($1)
            ORDER BY plan_id, updated_at DESC, id""",
        [[row["id"] for row in rows]],
    )
    held: dict[str, list[dict[str, Any]]] = {}
    for one in found:
        held.setdefault(one["plan_id"], []).append(
            {"id": one["id"], "status": one["status"]}
        )
    return [{**row, "prompts": held.get(row["id"], [])} for row in rows]


def with_items(rows: list[db.Row]) -> list[db.Row]:
    """Add `roadmap_items` to every plan: the items it carries out."""
    if not rows:
        return rows
    found = db.query(
        """SELECT plan_id, roadmap_id, id, title, status FROM roadmap_items
            WHERE plan_id = ANY ($1)
            ORDER BY plan_id, roadmap_id, position, id""",
        [[row["id"] for row in rows]],
    )
    held: dict[str, list[dict[str, Any]]] = {}
    for one in found:
        held.setdefault(one["plan_id"], []).append(
            {key: one[key] for key in ("roadmap_id", "id", "title", "status")}
        )
    return [{**row, "roadmap_items": held.get(row["id"], [])} for row in rows]


def drop_plan(args: Args, session_project: str | None) -> Result:
    """Delete a plan, its links to code and its prompts; untie its issues."""
    plan_id = require_string(args, "plan_id")
    prompts: list[db.Row] = []
    untied: list[db.Row] = []
    with db.transaction() as client:
        rows = client.query(DROP_PLAN, [PLANS_PROJECT, plan_id])
        # After the plan and in a statement of its own, so a prompt committed
        # while the delete waited for its writer is seen and taken too.
        if rows:
            prompts = client.query(
                "DELETE FROM prompts WHERE plan_id = $1 RETURNING id", [plan_id]
            )
            client.query(
                """UPDATE roadmap_items
                      SET plan_id = '', updated_at = CURRENT_TIMESTAMP
                    WHERE plan_id = $1""",
                [plan_id],
            )
            untied = client.query(
                """UPDATE nodes SET metadata = metadata - 'plan_id'
                    WHERE project = $1 AND type = 'issue'
                      AND metadata ->> 'plan_id' = $2
                RETURNING id""",
                [ISSUES_PROJECT, plan_id],
            )
    # A typo and a delete have to read differently.
    if not rows:
        return text_result(f'No plan "{plan_id}". Nothing was deleted.')
    row = rows[0]
    where = "global" if row["project"] is None else f"project {row['project']}"
    gone = (
        f'Deleted plan {plan_id} ({where}): "{row["title"]}", status {row["status"]}.'
    )
    if prompts:
        names = ", ".join(one["id"] for one in prompts)
        gone += f" Its prompts went with it: {names}."
    if untied:
        names = ", ".join(one["id"] for one in untied)
        gone += f" These issues no longer name it: {names}."
    return text_result(gone)


def save_prompt(args: Args, session_project: str | None) -> Result:
    """Write the execution prompt of a plan, under that plan's scope."""
    prompt_id = require_string(args, "prompt_id")
    plan_id = require_string(args, "plan_id")
    title = require_string(args, "title")
    content = require_string(args, "content")
    status = read_typed(args, "status", str, "a string", "active")

    with db.transaction() as client:
        # Locked, so the plan cannot be dropped between this check and the write.
        plans = client.query(
            """SELECT metadata ->> 'about' AS about FROM nodes
                WHERE project = $1 AND id = $2
                  FOR KEY SHARE""",
            [PLANS_PROJECT, plan_id],
        )
        if not plans:
            raise ToolError(
                f'No plan "{plan_id}". A prompt executes a plan: save the plan '
                "first, then its prompt."
            )
        about = plans[0]["about"]
        client.query(
            """INSERT INTO prompts (id, plan_id, about, title, content, status)
             VALUES ($1, $2, $3, $4, $5, $6)
             ON CONFLICT (id) DO UPDATE SET
               plan_id = EXCLUDED.plan_id,
               about = EXCLUDED.about,
               title = EXCLUDED.title,
               content = EXCLUDED.content,
               status = EXCLUDED.status,
               updated_at = CURRENT_TIMESTAMP""",
            [prompt_id, plan_id, about, title, content, status],
        )
    where = "global" if about is None else f"project {about}"
    return text_result(
        f"Prompt {prompt_id} successfully saved for plan {plan_id} ({where})."
    )


def get_prompts(args: Args, session_project: str | None) -> Result:
    """List the prompts of a scope or of one plan, of one status, or read one."""
    status: str | None = read_typed(args, "status", str, "a string", "active")
    plan_id = read_optional_string(args, "plan_id")
    prompt_id = read_optional_string(args, "prompt_id")
    if status == "*" or prompt_id is not None:
        status = None
    # A plan id and a prompt id are unique across the database, so naming one
    # is scope enough.
    named = plan_id is not None or prompt_id is not None
    _, project = read_plan_scope(args, session_project)
    about = None if named else expand_record_scope(project)

    def select(one: str | None) -> list[db.Row]:
        return db.query(
            """SELECT id, plan_id, about AS project, title, content, status,
                      created_at, updated_at
                 FROM prompts
                WHERE ($1::text[] IS NULL OR about = ANY ($1) OR about IS NULL)
                  AND ($2::text IS NULL OR status = $2)
                  AND ($3::text IS NULL OR plan_id = $3)
                  AND ($4::text IS NULL OR id = $4)
                ORDER BY (about IS NULL), about, updated_at DESC, id
                LIMIT $5""",
            [about, status, plan_id, one, MAX_LISTED],
        )

    rows = select(prompt_id)
    if prompt_id is not None and not rows:
        found = db.query(
            """SELECT id FROM prompts
                WHERE ($1::text[] IS NULL OR about = ANY ($1) OR about IS NULL)
                  AND (id = $2 OR right(id, length($2) + 1) = '-' || $2)
                ORDER BY id
                LIMIT $3""",
            [expand_record_scope(project), prompt_id, ALIASES_SHOWN + 1],
        )
        picked = resolve_alias(
            "prompt",
            prompt_id,
            [prompt_id],
            [row["id"] for row in found],
            "get_prompts without prompt_id lists them.",
        )
        if not isinstance(picked, str):
            return picked
        rows = resolved(select(picked), prompt_id)
    return json_result(rows if named else without_content(rows))


def drop_prompt(args: Args, session_project: str | None) -> Result:
    """Delete one prompt; its plan stays."""
    prompt_id = require_string(args, "prompt_id")
    rows = db.query(
        """DELETE FROM prompts WHERE id = $1
        RETURNING plan_id, title, status""",
        [prompt_id],
    )
    if not rows:
        return text_result(f'No prompt "{prompt_id}". Nothing was deleted.')
    row = rows[0]
    return text_result(
        f"Deleted prompt {prompt_id} of plan {row['plan_id']}: "
        f'"{row["title"]}", status {row["status"]}.'
    )


def save_roadmap(args: Args, session_project: str | None) -> Result:
    """Write a roadmap; its items are written one by one."""
    roadmap_id = require_string(args, "roadmap_id")
    title = require_string(args, "title")
    content = read_optional_string(args, "content")
    status = read_typed(args, "status", str, "a string", "active")
    explicit, project = read_plan_scope(args, session_project)
    if not explicit and project is None:
        raise ToolError(
            'Argument "project" is required: this session was opened on /mcp '
            'without naming one. Name the project the roadmap is about, or "*" '
            "to save it as a global roadmap."
        )
    db.query(
        """INSERT INTO roadmaps (id, about, title, content, status)
         VALUES ($1, $2, $3, $4, $5)
         ON CONFLICT (id) DO UPDATE SET
           about = EXCLUDED.about,
           title = EXCLUDED.title,
           content = EXCLUDED.content,
           status = EXCLUDED.status,
           updated_at = CURRENT_TIMESTAMP""",
        [roadmap_id, project, title, content, status],
    )
    where = "global" if project is None else f"project {project}"
    text = [f"Roadmap {roadmap_id} successfully saved ({where})."]
    text.extend(unknown_scope_note(project, "roadmap", "listed"))
    return text_result("\n".join(text))


ROADMAP_ITEMS = """SELECT i.roadmap_id, i.id, i.position, i.section, i.title,
                          i.content, i.status,
                          NULLIF(i.plan_id, '') AS plan_id,
                          n.metadata ->> 'status' AS plan_status,
                          COALESCE(
                            (SELECT JSONB_AGG(
                                      JSONB_BUILD_OBJECT(
                                        'id', p.id, 'status', p.status
                                      ) ORDER BY p.updated_at DESC, p.id)
                               FROM prompts AS p
                              WHERE i.plan_id <> '' AND p.plan_id = i.plan_id),
                            '[]'::JSONB
                          ) AS prompts,
                          i.updated_at
                     FROM roadmap_items AS i
                     LEFT JOIN nodes AS n
                       ON n.project = $2 AND n.id = i.plan_id
                    WHERE i.roadmap_id = ANY ($1)
                    ORDER BY i.roadmap_id, i.position, i.id
                    LIMIT $3"""


def get_roadmaps(args: Args, session_project: str | None) -> Result:
    """List the roadmaps of a scope with their items, in order."""
    status: str | None = read_typed(args, "status", str, "a string", "active")
    if status == "*":
        status = None
    roadmap_id = read_optional_string(args, "roadmap_id")
    # A roadmap id is unique across the database, so naming one is scope enough.
    _, project = read_plan_scope(args, session_project)
    about = None if roadmap_id is not None else expand_record_scope(project)
    rows = db.query(
        """SELECT id, about AS project, title, content, status,
                  created_at, updated_at
             FROM roadmaps
            WHERE ($1::text[] IS NULL OR about = ANY ($1) OR about IS NULL)
              AND ($2::text IS NULL OR status = $2 OR id = $3)
              AND ($3::text IS NULL OR id = $3)
            ORDER BY (about IS NULL), about, id
            LIMIT $4""",
        [about, status, roadmap_id, MAX_LISTED],
    )
    items: dict[str, list[db.Row]] = {}
    if rows:
        found = db.query(
            ROADMAP_ITEMS, [[row["id"] for row in rows], PLANS_PROJECT, MAX_LISTED * 10]
        )
        for one in found:
            shown = {key: value for key, value in one.items() if key != "roadmap_id"}
            items.setdefault(one["roadmap_id"], []).append(shown)
    return json_result([{**row, "items": items.get(row["id"], [])} for row in rows])


def drop_roadmap(args: Args, session_project: str | None) -> Result:
    """Delete a roadmap and its items; the plans they named stay."""
    roadmap_id = require_string(args, "roadmap_id")
    items: list[db.Row] = []
    with db.transaction() as client:
        rows = client.query(
            """DELETE FROM roadmaps WHERE id = $1
            RETURNING about AS project, title, status""",
            [roadmap_id],
        )
        # After the roadmap and in a statement of its own, so an item committed
        # while the delete waited for its writer is seen and taken too.
        if rows:
            items = client.query(
                "DELETE FROM roadmap_items WHERE roadmap_id = $1 RETURNING id",
                [roadmap_id],
            )
    if not rows:
        return text_result(f'No roadmap "{roadmap_id}". Nothing was deleted.')
    row = rows[0]
    where = "global" if row["project"] is None else f"project {row['project']}"
    return text_result(
        f'Deleted roadmap {roadmap_id} ({where}): "{row["title"]}", status '
        f"{row['status']}, with {len(items)} item{'' if len(items) == 1 else 's'}."
    )


def save_roadmap_item(args: Args, session_project: str | None) -> Result:
    """Write one item of a roadmap; what is left out of an existing one stays."""
    roadmap_id = require_string(args, "roadmap_id")
    item_id = require_string(args, "item_id")
    title = read_optional_string(args, "title")
    content = read_optional_string(args, "content")
    section = read_typed(args, "section", str, "a string", None)
    status = read_optional_string(args, "status")
    plan_id = read_typed(args, "plan_id", str, "a string", None)
    position = read_typed(args, "position", int, "a whole number", None)
    if isinstance(position, bool) or (position is not None and position < 1):
        raise ToolError('Argument "position" must be a whole number from 1')

    with db.transaction() as client:
        # Locked, so the roadmap cannot be dropped between this check and the write.
        if not client.query(
            "SELECT 1 FROM roadmaps WHERE id = $1 FOR KEY SHARE", [roadmap_id]
        ):
            raise ToolError(
                f'No roadmap "{roadmap_id}". Save the roadmap first, then its items.'
            )
        if plan_id and not client.query(
            "SELECT 1 FROM nodes WHERE project = $1 AND id = $2 FOR KEY SHARE",
            [PLANS_PROJECT, plan_id],
        ):
            raise ToolError(
                f'No plan "{plan_id}". Save the plan first, or leave plan_id out.'
            )
        known = client.query(
            "SELECT 1 FROM roadmap_items WHERE roadmap_id = $1 AND id = $2",
            [roadmap_id, item_id],
        )
        if not known and title is None:
            raise ToolError('Argument "title" is required for a new roadmap item')
        if position is not None:
            held = client.query(
                """SELECT count(*)::int AS items FROM roadmap_items
                    WHERE roadmap_id = $1""",
                [roadmap_id],
            )[0]["items"]
            last = held if known else held + 1
            if position > last:
                raise ToolError(
                    f'Argument "position" is past the end: roadmap "{roadmap_id}" '
                    f"takes this item at 1 to {last}"
                )
            # Make room: what stood at this place or after it moves down one.
            client.query(
                """UPDATE roadmap_items SET position = position + 1
                    WHERE roadmap_id = $1 AND id <> $2 AND position >= $3""",
                [roadmap_id, item_id, position],
            )
        rows = client.query(
            """INSERT INTO roadmap_items (
                 roadmap_id, id, position, section, title, content, status, plan_id
               )
               VALUES ($1::text, $2::text,
                       COALESCE($3::int, (SELECT COALESCE(MAX(position), 0) + 1
                                            FROM roadmap_items
                                           WHERE roadmap_id = $1::text)),
                       COALESCE($4::text, ''), COALESCE($5::text, ''), $6::text,
                       COALESCE($7::text, 'open'), COALESCE($8::text, ''))
               ON CONFLICT (roadmap_id, id) DO UPDATE SET
                 position = COALESCE($3::int, roadmap_items.position),
                 section = COALESCE($4::text, roadmap_items.section),
                 title = COALESCE($5::text, roadmap_items.title),
                 content = COALESCE($6::text, roadmap_items.content),
                 status = COALESCE($7::text, roadmap_items.status),
                 plan_id = COALESCE($8::text, roadmap_items.plan_id),
                 updated_at = CURRENT_TIMESTAMP
               RETURNING position, status, NULLIF(plan_id, '') AS plan_id""",
            [roadmap_id, item_id, position, section, title, content, status, plan_id],
        )
    row = rows[0]
    carried = "no plan" if row["plan_id"] is None else f"plan {row['plan_id']}"
    return text_result(
        f"Roadmap item {roadmap_id}/{item_id} saved: position {row['position']}, "
        f"status {row['status']}, {carried}."
    )


def drop_roadmap_item(args: Args, session_project: str | None) -> Result:
    """Delete one item of a roadmap."""
    roadmap_id = require_string(args, "roadmap_id")
    item_id = require_string(args, "item_id")
    rows = db.query(
        """DELETE FROM roadmap_items WHERE roadmap_id = $1 AND id = $2
        RETURNING title, status""",
        [roadmap_id, item_id],
    )
    if not rows:
        return text_result(
            f'No item "{item_id}" in roadmap "{roadmap_id}". Nothing was deleted.'
        )
    row = rows[0]
    return text_result(
        f'Deleted roadmap item {roadmap_id}/{item_id}: "{row["title"]}", '
        f"status {row['status']}."
    )


def unknown_scope_note(about: str | None, what: str, verb: str) -> list[str]:
    """Warn that a record was filed under a name no project has."""
    # The scope is free text with nothing to check it, so a typo would file
    # the record where nothing looks.
    if about is None or known_project(about):
        return []
    return [
        f'No project named "{about}" in this database. The {what} '
        f"was stored anyway and will be {verb} once one is indexed under "
        "that name."
    ]


def save_memory(args: Args, session_project: str | None) -> Result:
    """Write a memory, and the code it is about when that is named."""
    memory_id = require_string(args, "memory_id")
    title = require_string(args, "title")
    text = require_string(args, "text")
    gist = read_optional_string(args, "summary") or title
    tags = read_tags(args, "tags") or []
    explicit, about = read_record_scope(args, session_project)

    # Storing a memory against no project at all is a decision, as with a plan.
    if not explicit and about is None:
        raise ToolError(
            'Argument "about" is required: this session was opened on /mcp '
            'without naming a project. Name the project this is about, or "*" '
            "for a memory about none in particular."
        )
    if "/" in memory_id:
        raise ToolError(
            'Argument "memory_id" is a slug, not a path: the scope is taken '
            'from "about" and prefixed automatically.'
        )

    node_id = scoped_record_id(about, memory_id)
    refs = parse_node_refs(given(args, "nodes"), about or session_project)
    if refs is not None:
        require_nodes(refs)
    with db.transaction() as client:
        client.query(
            """INSERT INTO projects (name, root_path, type)
             VALUES ($1, 'memory://agent', 'memory')
             ON CONFLICT (name) DO NOTHING""",
            [MEMORY_PROJECT],
        )
        client.query(
            """INSERT INTO nodes (
               project, id, name, type, summary, content, metadata
             )
             VALUES ($1, $2, $3, 'memory', $4, $5,
                     JSONB_BUILD_OBJECT(
                       'about', $6::text,
                       'tags', $7::jsonb,
                       'summary_source', 'manual',
                       'updated_at', to_char(
                         now() AT TIME ZONE 'UTC',
                         'YYYY-MM-DD"T"HH24:MI:SS"Z"'
                       )
                     ))
             ON CONFLICT (project, id) DO UPDATE SET
               name = EXCLUDED.name,
               type = 'memory',
               summary = EXCLUDED.summary,
               content = EXCLUDED.content,
               metadata = nodes.metadata || EXCLUDED.metadata""",
            [MEMORY_PROJECT, node_id, title, gist, text, about, jsjson.dumps(tags)],
        )
        if refs is not None:
            replace_record_nodes(client, MEMORY_PROJECT, node_id, refs)

    where = "no project in particular" if about is None else about
    lines = [f"Memory {node_id} saved (about {where})."]
    lines += unknown_scope_note(about, "memory", "read")
    return text_result("\n".join(lines))


def skill_tools(name: str, args: Args, session_project: str | None) -> Result:
    """List the skills a session should have, or hand one over."""
    project = None
    if session_project is not None or present(args, "project"):
        project = read_project(args, session_project)
    found = effective_skills(project)
    if name == "list_skills":
        return json_result(
            [
                {
                    "name": skill["name"],
                    "version": skill["sha256"],
                    "owner": "global" if skill["owner"] is None else skill["owner"],
                    "source": skill["source"],
                    "path": skill_path(skill["name"]),
                }
                for skill in found
            ]
        )
    wanted = require_string(args, "name")
    skill = next((row for row in found if row["name"] == wanted), None)
    if skill is None:
        raise ToolError(f'No skill "{wanted}" is enabled here; list_skills names them')
    return text_result(
        f"Write to {skill_path(skill['name'])}, version {skill['sha256']}:\n\n"
        + stamp(skill["content"], skill["sha256"])
    )


def record_ids(wanted: str | None, about: list[str] | None) -> list[str] | None:
    """Return the ids a slug may be stored under in the scopes a read sees."""
    if wanted is None:
        return None
    if "/" in wanted:
        return [wanted]
    # A bare slug is looked for in every scope this read can see and globally.
    return [
        *[scoped_record_id(one, wanted) for one in about or []],
        scoped_record_id(None, wanted),
    ]


def get_memory(args: Args, session_project: str | None) -> Result:
    """List the memories of a scope, narrowed by id, tags, words or a node."""
    _, scope = read_record_scope(args, session_project)
    wanted = read_optional_string(args, "memory_id")
    tags = read_tags(args, "tags")
    query = read_optional_string(args, "query")

    about = expand_record_scope(scope)
    attached = attached_to(
        MEMORY_PROJECT, read_node_filter(args, scope or session_project)
    )
    ids = narrow_ids(record_ids(wanted, about), attached)
    rows = db.query(
        """SELECT id, name AS title, summary, content,
                  metadata ->> 'about' AS about,
                  metadata -> 'tags' AS tags,
                  metadata ->> 'updated_at' AS updated_at,
                  created_at
             FROM nodes
            WHERE project = $1
              AND type = 'memory'
              AND ($2::text[] IS NULL OR id = ANY ($2))
              AND ($3::text[] IS NULL
                   OR metadata ->> 'about' = ANY ($3)
                   OR metadata ->> 'about' IS NULL)
              AND ($4::jsonb IS NULL OR metadata -> 'tags' @> $4)
              AND ($5::text IS NULL
                   OR name ILIKE $5 OR summary ILIKE $5 OR content ILIKE $5)
            ORDER BY (metadata ->> 'about' IS NULL), id
            LIMIT $6""",
        [
            MEMORY_PROJECT,
            ids,
            about,
            None if tags is None else jsjson.dumps(tags),
            None if query is None else f"%{query}%",
            read_limit(args),
        ],
    )
    return json_result(with_nodes(MEMORY_PROJECT, rows))


def drop_record(
    args: Args, session_project: str | None, key: str, noun: str, holder: str, sql: str
) -> Result:
    """Delete a memory, a suggestion or an issue and its links to code."""
    record_id = require_string(args, key)
    _, about = read_record_scope(args, session_project)
    node_id = scoped_record_id(about, record_id)
    rows = db.query(sql, [holder, node_id])
    # A typo and a delete have to read differently.
    if not rows:
        return text_result(f'No {noun} "{node_id}". Nothing was deleted.')
    return text_result(f'Dropped {noun} {node_id} ("{rows[0]["name"]}").')


def drop_memory(args: Args, session_project: str | None) -> Result:
    """Delete a memory."""
    return drop_record(
        args,
        session_project,
        "memory_id",
        "memory",
        MEMORY_PROJECT,
        """WITH gone AS (
             DELETE FROM nodes
              WHERE project = $1 AND id = $2 AND type = 'memory'
          RETURNING project, id, name
           ), links AS (
             DELETE FROM record_links AS r USING gone
              WHERE r.record_project = gone.project AND r.record_id = gone.id
           )
           SELECT name FROM gone""",
    )


def save_suggestion(args: Args, session_project: str | None) -> Result:
    """Record a gap of the tooling, or count another sighting of one."""
    suggestion_id = require_string(args, "suggestion_id")
    title = require_string(args, "title")
    detail = require_string(args, "detail")
    gist = read_optional_string(args, "summary") or title
    kind = read_optional_string(args, "kind")
    lever = read_optional_string(args, "lever")
    status = read_optional_string(args, "status")
    bump = 0 if given(args, "bump") is False else 1
    explicit, about = read_record_scope(args, session_project)

    if not explicit and about is None:
        raise ToolError(
            'Argument "about" is required: this session was opened on /mcp '
            'without naming a project. Name the project this gap is in, or "*" '
            "for one that belongs to none in particular."
        )
    if "/" in suggestion_id:
        raise ToolError(
            'Argument "suggestion_id" is a slug, not a path: the scope is '
            'taken from "about" and prefixed automatically.'
        )

    node_id = scoped_record_id(about, suggestion_id)
    asked = read_optional_string(args, "query")
    refs = parse_node_refs(given(args, "nodes"), about or session_project)
    if refs is not None:
        require_nodes(refs)
    with db.transaction() as client:
        client.query(
            """INSERT INTO projects (name, root_path, type)
             VALUES ($1, 'suggestions://agent', 'suggestions')
             ON CONFLICT (name) DO NOTHING""",
            [SUGGESTIONS_PROJECT],
        )
        # The tail object is what makes a repeat report accumulate instead of
        # overwrite. Reopening on a bump is deliberate: a gap hit again is open.
        saved = client.query(
            """INSERT INTO nodes (
               project, id, name, type, summary, content, metadata
             )
             VALUES ($1, $2, $3, 'suggestion', $4, $5,
                     JSONB_BUILD_OBJECT(
                       'about', $6::text,
                       'kind', $7::text,
                       'lever', $8::text,
                       'status', COALESCE($9::text, 'open'),
                       'hits', 1,
                       'queries', CASE WHEN $11::text IS NULL
                                       THEN '[]'::jsonb
                                       ELSE jsonb_build_array($11::text)
                                  END,
                       'first_seen', to_char(
                         now() AT TIME ZONE 'UTC',
                         'YYYY-MM-DD"T"HH24:MI:SS"Z"'
                       ),
                       'last_seen', to_char(
                         now() AT TIME ZONE 'UTC',
                         'YYYY-MM-DD"T"HH24:MI:SS"Z"'
                       )
                     ))
             ON CONFLICT (project, id) DO UPDATE SET
               name = EXCLUDED.name,
               type = 'suggestion',
               summary = EXCLUDED.summary,
               content = EXCLUDED.content,
               metadata = nodes.metadata
                 || EXCLUDED.metadata
                 || JSONB_BUILD_OBJECT(
                      'kind',
                      COALESCE($7::text, nodes.metadata ->> 'kind'),
                      'lever',
                      COALESCE($8::text, nodes.metadata ->> 'lever'),
                      'status',
                      COALESCE($9::text,
                               CASE WHEN $10::int > 0 THEN 'open' END,
                               nodes.metadata ->> 'status',
                               'open'),
                      'first_seen',
                      COALESCE(nodes.metadata ->> 'first_seen',
                               EXCLUDED.metadata ->> 'first_seen'),
                      'last_seen',
                      CASE WHEN $10::int > 0
                           THEN EXCLUDED.metadata ->> 'last_seen'
                           ELSE COALESCE(nodes.metadata ->> 'last_seen',
                                         EXCLUDED.metadata ->> 'last_seen')
                      END,
                      'hits',
                      COALESCE((nodes.metadata ->> 'hits')::int, 0)
                        + $10::int,
                      'queries',
                      CASE
                        WHEN $11::text IS NULL
                          OR COALESCE(nodes.metadata -> 'queries',
                                      '[]'::jsonb) ? $11::text
                        THEN COALESCE(nodes.metadata -> 'queries',
                                      '[]'::jsonb)
                        WHEN jsonb_array_length(
                               nodes.metadata -> 'queries') >= 20
                        THEN (nodes.metadata -> 'queries') - 0
                               || jsonb_build_array($11::text)
                        ELSE COALESCE(nodes.metadata -> 'queries',
                                      '[]'::jsonb)
                               || jsonb_build_array($11::text)
                      END
                    )
             RETURNING (metadata ->> 'hits')::int AS hits,
                       metadata ->> 'status' AS status,
                       (xmax = 0) AS created""",
            [
                SUGGESTIONS_PROJECT,
                node_id,
                title,
                gist,
                detail,
                about,
                kind,
                lever,
                status,
                bump,
                asked,
            ],
        )[0]
        if refs is not None:
            replace_record_nodes(client, SUGGESTIONS_PROJECT, node_id, refs)

    where = "no project in particular" if about is None else about
    verb = "recorded" if saved["created"] else "updated"
    lines = [
        f"Suggestion {node_id} {verb} (about {where}, "
        f"{saved['status']}, hits {saved['hits']})."
    ]
    lines += unknown_scope_note(about, "suggestion", "read")
    return text_result("\n".join(lines))


def get_suggestions(args: Args, session_project: str | None) -> Result:
    """List the gaps of a scope, or roll them up by a field."""
    _, scope = read_record_scope(args, session_project)
    wanted = read_optional_string(args, "suggestion_id")
    named = read_optional_string(args, "status")
    status = None if named == "*" else (named or "open")
    kind = read_optional_string(args, "kind")
    query = read_optional_string(args, "query")

    about = expand_record_scope(scope)
    group_by = read_optional_string(args, "group_by")
    if group_by is not None:
        if group_by not in SUGGESTION_GROUPS:
            raise ToolError(f"group_by must be one of {', '.join(SUGGESTION_GROUPS)}")
        groups = group_suggestions(SUGGESTIONS_PROJECT, group_by, about, status, kind)
        return json_result({"group_by": group_by, "groups": groups})
    attached = attached_to(
        SUGGESTIONS_PROJECT, read_node_filter(args, scope or session_project)
    )
    ids = narrow_ids(record_ids(wanted, about), attached)
    rows = db.query(
        """SELECT id, name AS title, summary, content AS detail,
                  metadata ->> 'about' AS about,
                  metadata ->> 'kind' AS kind,
                  metadata ->> 'lever' AS lever,
                  metadata ->> 'status' AS status,
                  COALESCE((metadata ->> 'hits')::int, 0) AS hits,
                  metadata ->> 'first_seen' AS first_seen,
                  metadata ->> 'last_seen' AS last_seen,
                  COALESCE(metadata -> 'queries', '[]'::jsonb) AS queries
             FROM nodes
            WHERE project = $1
              AND type = 'suggestion'
              AND ($2::text[] IS NULL OR id = ANY ($2))
              AND ($3::text[] IS NULL
                   OR metadata ->> 'about' = ANY ($3)
                   OR metadata ->> 'about' IS NULL)
              AND ($4::text IS NULL OR metadata ->> 'status' = $4)
              AND ($5::text IS NULL OR metadata ->> 'kind' = $5)
              AND ($6::text IS NULL
                   OR name ILIKE $6 OR summary ILIKE $6 OR content ILIKE $6)
            ORDER BY COALESCE((metadata ->> 'hits')::int, 0) DESC,
                     metadata ->> 'last_seen' DESC NULLS LAST
            LIMIT $7""",
        [
            SUGGESTIONS_PROJECT,
            ids,
            about,
            status,
            kind,
            None if query is None else f"%{query}%",
            read_limit(args),
        ],
    )
    return json_result(with_nodes(SUGGESTIONS_PROJECT, rows))


def drop_suggestion(args: Args, session_project: str | None) -> Result:
    """Delete a suggestion."""
    return drop_record(
        args,
        session_project,
        "suggestion_id",
        "suggestion",
        SUGGESTIONS_PROJECT,
        """WITH gone AS (
             DELETE FROM nodes
              WHERE project = $1 AND id = $2 AND type = 'suggestion'
          RETURNING project, id, name
           ), links AS (
             DELETE FROM record_links AS r USING gone
              WHERE r.record_project = gone.project AND r.record_id = gone.id
           )
           SELECT name FROM gone""",
    )


ISSUE_KINDS = ("bug", "security", "feature", "improvement", "debt")
ISSUE_STATUSES = ("open", "closed", "declined")
ISSUE_SEVERITIES = ("critical", "high", "medium", "low")
ISSUE_PRIORITIES = ("urgent", "high", "normal", "low")
SETTLED = ("closed", "declined")
COMMIT_HASH = re.compile(r"[0-9a-f]{7,40}")


def read_choice(args: Args, key: str, allowed: tuple[str, ...]) -> str | None:
    """Read an optional argument that must be one of a short vocabulary."""
    value = read_optional_string(args, key)
    if value is not None and value not in allowed:
        raise ToolError(f'Argument "{key}" must be one of {", ".join(allowed)}')
    return value


def read_cleared(args: Args, key: str) -> str | None:
    """Read an optional string where an empty one clears the field."""
    value = read_typed(args, key, str, "a string", None)
    return None if value is None else value.strip()


def read_commit(args: Args) -> str | None:
    """Read the hash of the commit that settled an issue."""
    commit = read_cleared(args, "commit")
    if commit:
        commit = commit.lower()
        if not COMMIT_HASH.fullmatch(commit):
            raise ToolError(
                'Argument "commit" must be a git commit hash: 7 to 40 hex characters'
            )
    return commit


def utc_now() -> str:
    """Spell the current instant the way the records store it."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def save_issue(args: Args, session_project: str | None) -> Result:
    """Open an issue, or change the fields given of one already there."""
    issue_id = require_string(args, "issue_id")
    title = read_optional_string(args, "title")
    detail = read_optional_string(args, "detail")
    gist = read_optional_string(args, "summary")
    kind = read_choice(args, "kind", ISSUE_KINDS)
    status = read_choice(args, "status", ISSUE_STATUSES)
    severity = read_choice(args, "severity", ISSUE_SEVERITIES)
    priority = read_choice(args, "priority", ISSUE_PRIORITIES)
    commit = read_commit(args)
    plan_id = read_cleared(args, "plan_id")
    resolution = read_cleared(args, "resolution")
    explicit, about = read_record_scope(args, session_project)

    if not explicit and about is None:
        raise ToolError(
            'Argument "about" is required: this session was opened on /mcp '
            'without naming a project. Name the project this issue is in, or "*" '
            "for one that belongs to none in particular."
        )
    if "/" in issue_id:
        raise ToolError(
            'Argument "issue_id" is a slug, not a path: the scope is taken from '
            '"about" and prefixed automatically.'
        )

    node_id = scoped_record_id(about, issue_id)
    refs = parse_node_refs(given(args, "nodes"), about or session_project)
    if refs is not None:
        require_nodes(refs)
    now = utc_now()
    with db.transaction() as client:
        client.query(
            """INSERT INTO projects (name, root_path, type)
             VALUES ($1, 'issues://agent', 'issues')
             ON CONFLICT (name) DO NOTHING""",
            [ISSUES_PROJECT],
        )
        # Locked, so the plan cannot be dropped between this check and the write.
        if plan_id and not client.query(
            "SELECT 1 FROM nodes WHERE project = $1 AND id = $2 FOR KEY SHARE",
            [PLANS_PROJECT, plan_id],
        ):
            raise ToolError(
                f'No plan "{plan_id}". Save the plan first, or leave plan_id out.'
            )
        found = client.query(
            """SELECT metadata ->> 'status' AS status FROM nodes
                WHERE project = $1 AND id = $2 AND type = 'issue'
                  FOR UPDATE""",
            [ISSUES_PROJECT, node_id],
        )
        before = found[0]["status"] if found else None
        if not found:
            missing = [
                key
                for key, value in (
                    ("title", title),
                    ("detail", detail),
                    ("kind", kind),
                    ("severity", severity),
                    ("priority", priority),
                )
                if value is None
            ]
            if missing:
                raise ToolError(
                    f"No issue {node_id} yet, and opening one takes "
                    f"{', '.join(missing)}"
                )
        after = status or before or "open"
        patch: dict[str, Any] = {"status": after, "updated_at": now}
        if not found:
            patch.update(about=about, opened_at=now)
        for key, value in (
            ("kind", kind),
            ("severity", severity),
            ("priority", priority),
        ):
            if value is not None:
                patch[key] = value
        if after != before:
            patch["closed_at"] = now if after in SETTLED else None
        for key, value in (
            ("commit", commit),
            ("plan_id", plan_id),
            ("resolution", resolution),
        ):
            if value is not None:
                patch[key] = value or None
        if found:
            client.query(
                """UPDATE nodes
                    SET name = COALESCE($3, name),
                        summary = COALESCE($4, summary),
                        content = COALESCE($5, content),
                        metadata = metadata || $6::jsonb
                  WHERE project = $1 AND id = $2""",
                [ISSUES_PROJECT, node_id, title, gist, detail, jsjson.dumps(patch)],
            )
        else:
            client.query(
                """INSERT INTO nodes (
                   project, id, name, type, summary, content, metadata
                 )
                 VALUES ($1, $2, $3, 'issue', $4, $5, $6::jsonb)""",
                [
                    ISSUES_PROJECT,
                    node_id,
                    title,
                    gist or title,
                    detail,
                    jsjson.dumps(patch),
                ],
            )
        if refs is not None:
            replace_record_nodes(client, ISSUES_PROJECT, node_id, refs)

    where = "no project in particular" if about is None else about
    verb = "updated" if found else "opened"
    lines = [f"Issue {node_id} {verb} (about {where}, {after})."]
    lines += unknown_scope_note(about, "issue", "read")
    return text_result("\n".join(lines))


def with_plans(rows: list[db.Row]) -> list[db.Row]:
    """Add `plan` to every issue: the plan named, its status and its prompts."""
    wanted = sorted({row["plan_id"] for row in rows if row["plan_id"]})
    held: dict[str, db.Row] = {}
    if wanted:
        found = db.query(
            """SELECT id, name AS title, metadata ->> 'status' AS status
                 FROM nodes
                WHERE project = $1 AND id = ANY ($2)""",
            [PLANS_PROJECT, wanted],
        )
        held = {one["id"]: one for one in with_prompts(found)}
    return [{**row, "plan": held.get(row["plan_id"])} for row in rows]


def get_issues(args: Args, session_project: str | None) -> Result:
    """List the issues of a scope, of one status and kind, or read one."""
    _, scope = read_record_scope(args, session_project)
    wanted = read_optional_string(args, "issue_id")
    named = read_optional_string(args, "status")
    status = None if named == "*" or wanted is not None else (named or "open")
    kind = read_optional_string(args, "kind")
    severity = read_choice(args, "severity", ISSUE_SEVERITIES)
    priority = read_choice(args, "priority", ISSUE_PRIORITIES)
    plan_id = read_optional_string(args, "plan_id")
    query = read_optional_string(args, "query")

    about = expand_record_scope(scope)
    attached = attached_to(
        ISSUES_PROJECT, read_node_filter(args, scope or session_project)
    )
    exact = record_ids(wanted, about)

    def select(ids: list[str] | None) -> list[db.Row]:
        return db.query(
            """SELECT id, name AS title, summary, content AS detail,
                      metadata ->> 'about' AS about,
                      metadata ->> 'kind' AS kind,
                      metadata ->> 'severity' AS severity,
                      metadata ->> 'priority' AS priority,
                      metadata ->> 'status' AS status,
                      metadata ->> 'commit' AS commit,
                      metadata ->> 'plan_id' AS plan_id,
                      metadata ->> 'resolution' AS resolution,
                      metadata ->> 'opened_at' AS opened_at,
                      metadata ->> 'closed_at' AS closed_at,
                      metadata ->> 'updated_at' AS updated_at
                 FROM nodes
                WHERE project = $1
                  AND type = 'issue'
                  AND ($2::text[] IS NULL OR id = ANY ($2))
                  AND ($3::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($3)
                       OR metadata ->> 'about' IS NULL)
                  AND ($4::text IS NULL OR metadata ->> 'status' = $4)
                  AND ($5::text IS NULL OR metadata ->> 'kind' = $5)
                  AND ($6::text IS NULL OR metadata ->> 'plan_id' = $6)
                  AND ($7::text IS NULL
                       OR name ILIKE $7 OR summary ILIKE $7 OR content ILIKE $7)
                  AND ($8::text IS NULL OR metadata ->> 'severity' = $8)
                  AND ($9::text IS NULL OR metadata ->> 'priority' = $9)
                ORDER BY metadata ->> 'opened_at' DESC NULLS LAST, id
                LIMIT $10""",
            [
                ISSUES_PROJECT,
                ids,
                about,
                status,
                kind,
                plan_id,
                None if query is None else f"%{query}%",
                severity,
                priority,
                read_limit(args),
            ],
        )

    rows = select(narrow_ids(exact, attached))
    if wanted is not None and not rows:
        found = db.query(
            """SELECT id FROM nodes
                WHERE project = $1
                  AND type = 'issue'
                  AND ($2::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($2)
                       OR metadata ->> 'about' IS NULL)
                  AND (id = ANY ($3)
                       OR right(id, length($4) + 1) = '-' || $4
                       OR strpos(lower(name), lower($4)) > 0)
                ORDER BY id
                LIMIT $5""",
            [ISSUES_PROJECT, about, exact, wanted, ALIASES_SHOWN + 1],
        )
        picked = resolve_alias(
            "issue",
            wanted,
            exact or [],
            [row["id"] for row in found],
            "get_issues without issue_id lists them.",
        )
        if not isinstance(picked, str):
            return picked
        rows = resolved(select(narrow_ids([picked], attached)), wanted)
    if wanted is None:
        # A listing names its plan by id; plan and nodes come with one issue.
        return json_result(
            [{key: one for key, one in row.items() if key != "detail"} for row in rows]
        )
    return json_result(with_plans(with_nodes(ISSUES_PROJECT, rows)))


def drop_issue(args: Args, session_project: str | None) -> Result:
    """Delete an issue."""
    return drop_record(
        args,
        session_project,
        "issue_id",
        "issue",
        ISSUES_PROJECT,
        """WITH gone AS (
             DELETE FROM nodes
              WHERE project = $1 AND id = $2 AND type = 'issue'
          RETURNING project, id, name
           ), links AS (
             DELETE FROM record_links AS r USING gone
              WHERE r.record_project = gone.project AND r.record_id = gone.id
           )
           SELECT name FROM gone""",
    )


def save_external_ref(args: Args, session_project: str | None) -> Result:
    """Write where an outside system holds something, or change part of one."""
    ref_id = require_string(args, "ref_id")
    title = read_optional_string(args, "title")
    raw_system = read_optional_string(args, "system")
    raw_url = read_optional_string(args, "url")
    relation = read_optional_string(args, "relation")
    note = read_cleared(args, "note")
    system = None if raw_system is None else read_system(raw_system)
    url = None if raw_url is None else read_url(raw_url)
    names = read_names(given(args, "names"))
    explicit, about = read_record_scope(args, session_project)

    if not explicit and about is None:
        raise ToolError(
            'Argument "about" is required: this session was opened on /mcp '
            "without naming a project. Name the project this reference is about, "
            'or "*" for one true of every project.'
        )
    if "/" in ref_id:
        raise ToolError(
            'Argument "ref_id" is a slug, not a path: the scope is taken from '
            '"about" and prefixed automatically.'
        )

    node_id = scoped_record_id(about, ref_id)
    refs = parse_node_refs(given(args, "nodes"), about or session_project)
    if refs is not None:
        require_nodes(refs)
    patch: dict[str, Any] = {"checked_at": utc_now()}
    for key, value in (("system", system), ("url", url), ("relation", relation)):
        if value is not None:
            patch[key] = value
    with db.transaction() as client:
        client.query(
            """INSERT INTO projects (name, root_path, type)
             VALUES ($1, 'refs://agent', 'refs')
             ON CONFLICT (name) DO NOTHING""",
            [REFS_PROJECT],
        )
        found = client.query(
            """SELECT 1 FROM nodes
                WHERE project = $1 AND id = $2 AND type = 'ref'
                  FOR UPDATE""",
            [REFS_PROJECT, node_id],
        )
        if found:
            client.query(
                """UPDATE nodes
                    SET name = COALESCE($3::text, name),
                        summary = COALESCE($3::text, summary),
                        content = CASE WHEN $4::text IS NULL THEN content
                                       ELSE NULLIF($4, '') END,
                        metadata = metadata || $5::jsonb
                  WHERE project = $1 AND id = $2""",
                [REFS_PROJECT, node_id, title, note, jsjson.dumps(patch)],
            )
        else:
            missing = [
                key
                for key, value in (("title", title), ("system", system), ("url", url))
                if value is None
            ]
            if missing:
                raise ToolError(
                    f"No reference {node_id} yet, and saving one takes "
                    f"{', '.join(missing)}"
                )
            patch.setdefault("relation", "about")
            patch["about"] = about
            client.query(
                """INSERT INTO nodes (
                   project, id, name, type, summary, content, metadata
                 )
                 VALUES ($1, $2, $3::text, 'ref', $3::text, $4, $5::jsonb)""",
                [REFS_PROJECT, node_id, title, note or None, jsjson.dumps(patch)],
            )
        if refs is not None:
            replace_record_nodes(client, REFS_PROJECT, node_id, refs)
        if names is not None:
            replace_record_names(client, REFS_PROJECT, node_id, names)
        held = client.query(
            """SELECT (SELECT count(*) FROM record_names
                        WHERE record_project = $1 AND record_id = $2) AS names,
                      (SELECT count(*) FROM record_links
                        WHERE record_project = $1 AND record_id = $2) AS nodes""",
            [REFS_PROJECT, node_id],
        )[0]
        # Raised inside the transaction, so a reference about nothing is never kept.
        if int(held["names"]) == 0 and int(held["nodes"]) == 0:
            raise ToolError(
                "A reference names at least one node or one name: say what code "
                "or what metric, host or package the address is about"
            )

    where = "no project in particular" if about is None else about
    verb = "updated" if found else "saved"
    lines = [
        f"Reference {node_id} {verb} (about {where}): {held['names']} names, "
        f"{held['nodes']} nodes."
    ]
    lines += unknown_scope_note(about, "reference", "read")
    return text_result("\n".join(lines))


def get_external_refs(args: Args, session_project: str | None) -> Result:
    """List the external references of a scope, narrowed, or read one."""
    _, scope = read_record_scope(args, session_project)
    wanted = read_optional_string(args, "ref_id")
    raw_system = read_optional_string(args, "system")
    system = None if raw_system is None else raw_system.strip().lower()
    kind = read_optional_string(args, "kind")
    raw_name = read_optional_string(args, "name")
    query = read_optional_string(args, "query")
    if kind is not None and kind not in FOUND_KINDS:
        raise ToolError(f"kind must be one of {', '.join(FOUND_KINDS)}")
    name = None
    if raw_name is not None:
        name = stored_name(kind, raw_name) if kind is not None else raw_name.strip()

    about = expand_record_scope(scope)
    attached = attached_to(
        REFS_PROJECT, read_node_filter(args, scope or session_project)
    )
    exact = record_ids(wanted, about)

    def select(ids: list[str] | None) -> list[db.Row]:
        return db.query(
            """SELECT id, name AS title,
                      metadata ->> 'system' AS system,
                      metadata ->> 'url' AS url,
                      metadata ->> 'relation' AS relation,
                      content AS note,
                      metadata ->> 'about' AS about,
                      metadata ->> 'checked_at' AS checked_at
                 FROM nodes AS n
                WHERE project = $1
                  AND type = 'ref'
                  AND ($2::text[] IS NULL OR id = ANY ($2))
                  AND ($3::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($3)
                       OR metadata ->> 'about' IS NULL)
                  AND ($4::text IS NULL OR metadata ->> 'system' = $4)
                  AND ($5::text IS NULL AND $6::text IS NULL
                       OR EXISTS (
                            SELECT 1 FROM record_names AS r
                             WHERE r.record_project = n.project
                               AND r.record_id = n.id
                               AND ($5::text IS NULL OR r.kind = $5)
                               AND ($6::text IS NULL OR lower(r.name) = lower($6))
                          ))
                  AND ($7::text IS NULL
                       OR name ILIKE $7 OR content ILIKE $7
                       OR metadata ->> 'url' ILIKE $7)
                ORDER BY (metadata ->> 'about' IS NULL), id
                LIMIT $8""",
            [
                REFS_PROJECT,
                ids,
                about,
                system,
                kind,
                name,
                None if query is None else f"%{query}%",
                read_limit(args),
            ],
        )

    rows = select(narrow_ids(exact, attached))
    if wanted is not None and not rows:
        found = db.query(
            """SELECT id FROM nodes
                WHERE project = $1
                  AND type = 'ref'
                  AND ($2::text[] IS NULL
                       OR metadata ->> 'about' = ANY ($2)
                       OR metadata ->> 'about' IS NULL)
                  AND (id = ANY ($3)
                       OR right(id, length($4) + 1) = '-' || $4
                       OR strpos(lower(name), lower($4)) > 0)
                ORDER BY id
                LIMIT $5""",
            [REFS_PROJECT, about, exact, wanted, ALIASES_SHOWN + 1],
        )
        picked = resolve_alias(
            "reference",
            wanted,
            exact or [],
            [row["id"] for row in found],
            "get_external_refs without ref_id lists them.",
        )
        if not isinstance(picked, str):
            return picked
        rows = resolved(select(narrow_ids([picked], attached)), wanted)
    rows = with_names(REFS_PROJECT, rows)
    if wanted is None:
        return json_result(
            [{key: one for key, one in row.items() if key != "note"} for row in rows]
        )
    return json_result(with_nodes(REFS_PROJECT, rows))


def drop_external_ref(args: Args, session_project: str | None) -> Result:
    """Delete an external reference, its links to code and its names."""
    return drop_record(
        args,
        session_project,
        "ref_id",
        "reference",
        REFS_PROJECT,
        """WITH gone AS (
             DELETE FROM nodes
              WHERE project = $1 AND id = $2 AND type = 'ref'
          RETURNING project, id, name
           ), links AS (
             DELETE FROM record_links AS r USING gone
              WHERE r.record_project = gone.project AND r.record_id = gone.id
           ), names AS (
             DELETE FROM record_names AS r USING gone
              WHERE r.record_project = gone.project AND r.record_id = gone.id
           )
           SELECT name FROM gone""",
    )


CALLING_HOST: ContextVar[str | None] = ContextVar("enggraph_host", default=None)


def project_on_host(path: str, host: str | None) -> list[db.Row]:
    """Return the project bound to the export holding a path on a token's host."""
    if host is None:
        return []
    return db.query(
        """SELECT s.project, s.host_path AS root_path
           FROM project_sources AS s
          WHERE s.agent_id = $2
            AND ($1 = s.host_path OR starts_with($1, s.host_path || '/'))
          ORDER BY length(s.host_path) DESC
          LIMIT 1""",
        [path, host],
    )


def describe_project_tool(args: Args, session_project: str | None) -> Result:
    """Say what a project is, or which project reads a host directory."""
    path = read_optional_string(args, "path")
    matched: str | None = None

    if path is None:
        target = require_project(read_project(args, session_project))
    else:
        # Longest root wins, on a path boundary: a directory inside a project
        # is that project's, and `/src/beta-old` is not `beta`.
        wanted = re.sub(r"/+\Z", "", path) or "/"
        owner = project_on_host(wanted, CALLING_HOST.get()) or db.query(
            """SELECT p.name AS project, p.root_path
               FROM projects AS p
              WHERE $1 = p.root_path OR starts_with($1, p.root_path || '/')
              ORDER BY length(p.root_path) DESC
              LIMIT 1""",
            [wanted],
        )
        if not owner:
            return text_result(
                f"No indexed tree contains {wanted}. "
                "list_projects names the tree every project reads; "
                "onboard this one with `make install`."
            )
        target = owner[0]["project"]
        matched = owner[0]["root_path"]

    profile = describe_project(target)
    answer: dict[str, Any] = dict(profile)
    if matched is not None:
        answer["matched_tree"] = matched

    if profile["type"] == ORGANIZATION_TYPE:
        answer["members"] = describe_members(target)
        answer["note"] = (
            f"{target} is an organization: it holds the projects listed "
            "here rather than a tree of its own. Every read naming it - "
            "search_code_nodes, the graph reads, the plans, the memories, "
            "the suggestions - covers all of them at once; name a member "
            "instead to read just that one, and to write anything."
        )
    answer["organizations"] = describe_holders(target)
    members = read_scope(target)["members"]
    answer["links"] = link_summary(members)
    answer["knowledge"] = knowledge_counts(members)
    return json_result(answer)


def search_code_nodes(args: Args, session_project: str | None) -> Result:
    """Find nodes by name or id, in one project or across many."""
    query = require_string(args, "query")
    limit = read_limit(args)
    named = read_search_project(args, session_project)
    kind = read_optional_string(args, "project_type")

    if named is not None and kind is not None:
        raise ToolError(
            'Arguments "project" and "project_type" cannot be combined: '
            "project_type narrows a search across projects, so pass "
            'project: "*" or leave it out.'
        )
    rows = find_nodes(named, kind, query, limit)
    commits.annotate(rows, named)

    if not rows and kind is not None:
        types = db.query("""SELECT DISTINCT type FROM projects ORDER BY type""")
        known = ", ".join(row["type"] for row in types)
        return text_result(
            "No node matching the query in any project of type "
            f'"{kind}". Types in this database: {known or "none"}.'
        )
    return json_result(rows)


def search_code(args: Args, session_project: str | None) -> Result:
    """Search by words and by meaning, fused and reranked."""
    query = require_string(args, "query")
    limit = read_limit(args)
    named, kind = read_search_scope(args, session_project)
    use_rerank = given(args, "rerank") is not False
    mode = read_optional_string(args, "mode")
    if mode is not None and mode not in MODES:
        raise ToolError(f"mode must be one of {', '.join(MODES)}")

    watch = Stopwatch()
    deadline = Deadline()
    try:
        found = hybrid_search(
            named,
            kind,
            query,
            limit,
            mode=mode or "hybrid",
            watch=watch,
            deadline=deadline,
        )
    except DeadlineHit as hit:
        LOG.info("search_code total=%dms cut_at=%s", watch.total(), hit.stage)
        return text_result(
            deadline.note(hit.stage, "no search answered in time") + "\n\n[]"
        )
    cut = "snippets" if deadline.expired() else None
    # A mode that leaves a half out shows that half alone.
    ranked, missed = arrange(
        found["rows"],
        query,
        limit,
        use_rerank,
        mode in (None, "hybrid"),
        deadline,
        watch,
    )
    cut = cut or missed or ("snippets" if deadline.expired() else None)
    LOG.info(
        "search_code scope=%s mode=%s total=%dms %s rows=%d cut_at=%s",
        named or f"type:{kind or '*'}",
        mode or "hybrid",
        watch.total(),
        watch.line(),
        len(found["rows"]),
        cut or "-",
    )
    if mode == "vector" and not found["vectorAvailable"]:
        raise ToolError(
            "mode vector cannot answer: no embedding server answered for the "
            "query. Embedding is off or its server is down; mode lexical "
            "answers without it."
        )
    if mode == "vector" and not found["embedded"]:
        raise ToolError(
            "mode vector cannot answer: nothing in scope has embeddings yet."
        )
    # The project columns are noise when every row carries the same two values.
    spread = len({item["row"]["project"] for item in ranked}) > 1
    rows = []
    for item in ranked:
        row = item["row"]
        shown: dict[str, Any] = {}
        if named is None or spread:
            shown["project"] = row["project"]
            shown["project_type"] = row["project_type"]
        shown.update(
            {
                "id": row["id"],
                "name": row["name"],
                "type": row["type"],
                "file_path": row["file_path"],
                "start_line": row["start_line"],
                "end_line": row["end_line"],
                "score": jsjson.fixed(item["score"], 5),
                "rrf": jsjson.fixed(row["rrf"], 5),
                "lexical_rank": row["lexical_rank"],
                "vector_rank": row["vector_rank"],
                "summary": row["summary"],
                "summary_source": row.get("summary_source"),
                "snippet": row["snippet"],
            }
        )
        if row.get("matched") in ("summary", "docstring", "value", "section", "graph"):
            shown["matched"] = row["matched"]
        rows.append(shown)

    note = semantic_note(found) if mode is None else mode_note(mode, found)
    if cut:
        late = deadline.note(
            cut,
            "the tests or callers asked about are not in the order"
            if cut == "links"
            else "some rows carry no snippet",
        )
        note = late if note is None else f"{note}\n{late}"
    text = jsjson.dumps(provenance.stamp(rows), 2)
    return text_result(text if note is None else f"{note}\n\n{text}")


def get_context(args: Args, session_project: str | None) -> Result:
    """Answer a broad question with one budgeted packet."""
    query = require_string(args, "query")
    named, kind = read_search_scope(args, session_project)
    packet = build_context(
        query,
        named,
        kind,
        read_bounded(args, "seeds", DEFAULT_SEEDS, 1, MAX_SEEDS),
        read_bounded(
            args,
            "token_budget",
            DEFAULT_TOKEN_BUDGET,
            MIN_TOKEN_BUDGET,
            MAX_TOKEN_BUDGET,
        ),
        read_expand(args),
        given(args, "include_chunks") is not False,
        given(args, "rerank") is not False,
        read_detail(args),
    )
    return json_result(packet)


def search_text(args: Args, session_project: str | None) -> Result:
    """Find a string in the files, the way grep does, and in their names."""
    named, kind = read_search_scope(args, session_project)
    pattern = require_string(args, "pattern")
    regex = given(args, "regex") is True
    loose = given(args, "loose") is True
    path = read_optional_string(args, "path") or ""
    limit = read_bounded(args, "limit", DEFAULT_TEXT_LINES, 1, MAX_TEXT_LINES)
    # The regexes of the agent and of PostgreSQL differ, so no name is searched.
    by_name = loose or not regex
    asked = paths.wanted(pattern, loose, path.strip()) if by_name else None
    projects, names = paths.look(named, kind, asked)
    if not projects:
        return text_result("No indexed project to search.")
    found = grep_trees(
        {
            "projects": projects,
            "pattern": pattern,
            "regex": regex,
            "loose": loose,
            "path": path,
            "limit": limit,
        }
    )
    return json_result({**found, **names} if by_name else found)


def find_linked_name(args: Args, session_project: str | None) -> Result:
    """Say who provides and who takes a name across projects."""
    named, kind = read_search_scope(args, session_project)
    link_kind = read_optional_string(args, "kind")
    if link_kind is not None and link_kind not in FOUND_KINDS:
        raise ToolError(f"kind must be one of {', '.join(FOUND_KINDS)}")
    return json_result(find_name(require_string(args, "name"), named, kind, link_kind))


def get_code_graph_neighbors(args: Args, scope: dict[str, Any]) -> Result:
    """List what a node is tied to: edges, links to other projects, records."""
    targets: list[str] = scope["members"]
    node_id = require_string(args, "node_id")
    relation = read_optional_string(args, "relation_type")
    # The project is carried through the CTE rather than fixed: joining on
    # the scope would pair a member's edge with another member's node.
    found = db.query(
        """WITH neighbours AS (
           SELECT project, target_id AS node_id, relation_type,
                  'outgoing' AS direction
             FROM edges WHERE project = ANY ($1) AND source_id = $2
           UNION
           SELECT project, source_id AS node_id, relation_type,
                  'incoming' AS direction
             FROM edges WHERE project = ANY ($1) AND target_id = $2
         ),
         ranked AS (
           SELECT n.*,
                  ROW_NUMBER() OVER (
                    PARTITION BY n.project, n.direction, n.relation_type
                    ORDER BY n.node_id
                  ) AS place,
                  COUNT(*) OVER (
                    PARTITION BY n.project, n.direction, n.relation_type
                  ) AS total
             FROM neighbours AS n
            WHERE $4::text IS NULL OR n.relation_type = $4::text
         ),
         picked AS (
           -- Taken in rank order, so every relation gets its share.
           SELECT * FROM ranked
            ORDER BY place, project, direction, relation_type, node_id
            LIMIT $3
         )
         SELECT p.project, p.node_id, p.relation_type, p.direction, p.total,
                g.type, g.file_path, g.summary,
                g.metadata ->> 'summary_source' AS summary_source
           FROM picked AS p
           LEFT JOIN nodes AS g
             ON g.project = p.project AND g.id = p.node_id
          ORDER BY p.project, p.direction, p.relation_type, p.node_id""",
        [targets, node_id, MAX_RESULTS, relation],
    )
    hidden = {"total"} if scope["organization"] else {"total", "project"}
    rows = [
        {key: value for key, value in row.items() if key not in hidden} for row in found
    ]
    cut = [
        {key: value for key, value in row.items() if key not in hidden - {"total"}}
        for row in truncated_groups(found, node_id, relation is not None)
    ]
    # A link names the other project on every row: it is the answer.
    linked = []
    for link in node_links(targets, node_id):
        if relation is not None and link["relation_type"] != relation:
            continue
        outgoing = link["source_project"] in targets and link["source_id"] == node_id
        linked.append(
            {
                "project": link["target_project" if outgoing else "source_project"],
                "node_id": link["target_id" if outgoing else "source_id"],
                "relation_type": link["relation_type"],
                "direction": "outgoing" if outgoing else "incoming",
                "link": {
                    "kind": link["kind"],
                    "name": link["name"],
                    "origin": link["origin"],
                },
            }
        )
    refs = [{"project": one, "node_id": node_id} for one in targets]
    records = [] if relation is not None else knowledge_for(refs)
    known = [
        {
            "node_id": record["record_id"],
            "relation_type": record["relation"],
            "direction": "knowledge",
            "provenance": provenance.RECORD,
            "type": record["record_type"],
            "summary": record["summary"]
            if record["summary"] is not None
            else record["title"],
            "knowledge": {
                "project": record["record_project"],
                "title": record["title"],
                "status": record["status"],
                "attached_to": record["node_id"],
                **ref_fields(record),
            },
        }
        for record in records
    ]
    return json_result([*rows, *cut, *linked, *known])


def truncated_groups(
    found: list[db.Row], node_id: str, filtered: bool
) -> list[dict[str, Any]]:
    """Name every relation the answer listed only part of, with its total."""
    shown: dict[tuple[str, str, str], int] = {}
    totals: dict[tuple[str, str, str], int] = {}
    for row in found:
        group = (row["project"], row["direction"], row["relation_type"])
        shown[group] = shown.get(group, 0) + 1
        totals[group] = int(row["total"])
    cut = []
    for (project, side, relation), count in shown.items():
        if count >= totals[(project, side, relation)]:
            continue
        cut.append(
            {
                "project": project,
                "node_id": node_id,
                "relation_type": relation,
                "direction": "truncated",
                "side": side,
                "shown": count,
                "total": totals[(project, side, relation)],
                "note": (
                    f"An answer holds {MAX_RESULTS} edges at most."
                    if filtered
                    else f'Pass relation_type: "{relation}" to list it alone.'
                ),
            }
        )
    return cut


def get_project_links(args: Args, scope: dict[str, Any]) -> Result:
    """Say how projects reach each other around the ones named."""
    direction = read_optional_string(args, "direction") or "both"
    if direction not in LINK_DIRECTIONS:
        raise ToolError(f"direction must be one of {', '.join(LINK_DIRECTIONS)}")
    return json_result(
        project_links(
            scope["members"],
            direction,
            read_bounded(args, "depth", DEFAULT_LINK_DEPTH, 1, MAX_LINK_DEPTH),
            read_optional_string(args, "relation"),
            read_optional_string(args, "node_id"),
        )
    )


def trace(args: Args, scope: dict[str, Any]) -> Result:
    """Follow one node across projects."""
    if scope["organization"]:
        raise ToolError(
            f"{scope['project']} is an organization; a trace starts at a node "
            "of one project, so name the member it belongs to"
        )
    node_id = require_string(args, "node_id")
    return json_result(
        trace_node(
            {"project": scope["members"][0], "id": node_id},
            read_bounded(args, "max_steps", DEFAULT_TRACE_STEPS, 1, MAX_TRACE_STEPS),
            held_projects(),
        )
    )


def project_link_tools(name: str, args: Args, scope: dict[str, Any]) -> Result:
    """Declare a relation between two projects, or take one back."""
    if scope["organization"]:
        return write_needs_member(scope, "link from")
    relation = {
        "source_project": scope["project"],
        "source_id": read_optional_string(args, "source_id") or "./",
        "target_project": require_project(require_string(args, "target_project")),
        "target_id": read_optional_string(args, "target_id") or "./",
        "relation": require_string(args, "relation"),
    }
    described = (
        f"{relation['source_project']}:{relation['source_id']} "
        f"{relation['relation']} {relation['target_project']}:{relation['target_id']}"
    )
    if name == "drop_project_link":
        dropped = drop_relation(relation)
        return text_result(
            f"No declared relation {described}."
            if dropped == 0
            else f"Dropped {described}."
        )
    if relation["source_project"] == relation["target_project"]:
        raise ToolError("A relation inside one project is a graph edge, not a link.")
    ends = [
        (relation["source_project"], relation["source_id"]),
        (relation["target_project"], relation["target_id"]),
    ]
    for where, node_id in ends:
        if node_id != "./" and not node_exists(where, node_id):
            raise ToolError(
                f"{where} has no node {node_id}; search_code_nodes finds the id."
            )
    save_relation(relation, read_optional_string(args, "note"))
    return text_result(f"Saved {described}.")


def project_export_tools(name: str, args: Args, scope: dict[str, Any]) -> Result:
    """Say that a project provides a name, or take that back."""
    if scope["organization"]:
        return write_needs_member(scope, "export from")
    project = scope["project"]
    kind = require_string(args, "kind")
    if kind not in LINK_KINDS:
        raise ToolError(f"kind must be one of {', '.join(LINK_KINDS)}")
    raw = require_string(args, "name")
    exported = normalize_name(kind, raw)
    if exported == "":
        raise ToolError(f'"{raw}" names nothing once normalized.')
    if name == "drop_project_export":
        said = {
            "dropped": f"Dropped {kind} {exported} from {project}.",
            "auto": f"{project} provides {kind} {exported} by a manifest "
            "of its tree; it stays until the tree stops declaring it.",
            "missing": f"{project} does not provide {kind} {exported}.",
        }
        return text_result(said[drop_export(project, kind, exported)])
    node_id = read_optional_string(args, "node_id") or "./"
    if node_id != "./" and not node_exists(project, node_id):
        raise ToolError(f"{project} has no node {node_id}.")
    save_export(project, kind, exported, node_id)
    return text_result(
        f"{project} provides {kind} {exported} at {node_id}; "
        "every project taking that name is linked to it."
    )


def walk_between(
    project: str, source_id: str, target_id: str, hops: int
) -> list[str] | None:
    """Walk breadth first inside one project, edges followed both ways.

    One visited set, a row cap per hop and a node budget bound the walk
    whatever the degree of the nodes on the way.
    """
    came: dict[str, str | None] = {source_id: None}
    frontier = [source_id]
    for _ in range(hops):
        if target_id in came or not frontier or len(came) > MAX_PATH_NODES:
            break
        rows = db.query(
            """SELECT e.source_id, e.target_id
                 FROM edges AS e
                WHERE e.project = $1
                  AND (e.source_id = ANY ($2::text[])
                    OR e.target_id = ANY ($2::text[]))
                ORDER BY e.source_id, e.target_id
                LIMIT $3""",
            [project, frontier, MAX_STEP_EDGES],
        )
        inside = set(frontier)
        frontier = []
        for row in rows:
            ends = (row["source_id"], row["target_id"])
            for near, far in (ends, ends[::-1]):
                if near in inside and far not in came:
                    came[far] = near
                    frontier.append(far)
    if target_id not in came:
        return None
    path = [target_id]
    while (before := came[path[-1]]) is not None:
        path.append(before)
    return path[::-1]


def shortest_path(args: Args, scope: dict[str, Any]) -> Result:
    """Find the shortest walk between two nodes of one project."""
    source_id = require_string(args, "source_id")
    target_id = require_string(args, "target_id")
    hops = read_hops(args)

    # The walk is held to the project it started in: two members share node ids.
    walked: dict[str, Any] | None = None
    for member in sorted(scope["members"]):
        path = walk_between(member, source_id, target_id, hops)
        if path is not None and (walked is None or len(path) - 1 < walked["depth"]):
            walked = {"project": member, "path": path, "depth": len(path) - 1}
    if walked is None:
        where = (
            f"any project {scope['project']} holds"
            if scope["organization"]
            else scope["project"]
        )
        return text_result(
            f"No path from {source_id} to {target_id} within the hop limit, in {where}"
        )
    if scope["organization"]:
        return json_result(walked)
    return json_result({"path": walked["path"], "depth": walked["depth"]})


def without_key(value: Any, dropped: str) -> Any:  # noqa: ANN401
    """Return a value with one key removed at every depth."""
    if isinstance(value, dict):
        return {
            key: without_key(item, dropped)
            for key, item in value.items()
            if key != dropped
        }
    if isinstance(value, list):
        return [without_key(item, dropped) for item in value]
    return value


def symbol_rows(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every node a symbol answer lists, in whichever bucket it sits."""
    rows = [*answer.get("resolved", []), *answer.get("results", [])]
    impact = answer.get("impact")
    if isinstance(impact, dict):
        for bucket in IMPACT_BUCKETS:
            rows.extend(impact.get(bucket, []))
    return [row for row in rows if isinstance(row, dict)]


def symbol_tools(name: str, args: Args, scope: dict[str, Any]) -> Result:
    """Answer a question about one symbol."""
    targets: list[str] = scope["members"]
    symbol = require_string(args, "symbol")
    file_path = read_optional_string(args, "file_path")
    if name == "find_definition":
        answer = find_definition(targets, symbol, file_path)
    elif name == "impact_analysis":
        depth = read_bounded(args, "depth", DEFAULT_IMPACT_DEPTH, 1, MAX_SYMBOL_HOPS)
        answer = impact_analysis(targets, symbol, file_path, depth)
    else:
        hops = read_bounded(args, "max_hops", DEFAULT_SYMBOL_HOPS, 1, MAX_SYMBOL_HOPS)
        answer = find_symbol(targets, name, symbol, file_path, hops)
    commits.annotate(symbol_rows(answer), None)
    # The project is a column only across an organization, as elsewhere.
    if not scope["organization"]:
        answer = without_key(answer, "project")
    return json_result(answer)


# A manual summary is matched by search whatever the node is.
SAVE_SUMMARY_WORDS = """INSERT INTO summary_words
                          (project, node_id, words, summary_hash)
                        SELECT n.project, n.id, lexical_words(n.summary),
                               md5(n.summary)
                          FROM nodes AS n
                         WHERE n.project = $1 AND n.id = $2 AND n.summary <> ''
                        ON CONFLICT (project, node_id) DO UPDATE SET
                          words = EXCLUDED.words,
                          summary_hash = EXCLUDED.summary_hash"""


MARK_OWED = """INSERT INTO owed_work (project, queue, item, content_hash, marked_at)
  SELECT $1, u.queue, u.item, $4, CLOCK_TIMESTAMP()
    FROM UNNEST($2::text[], $3::text[]) AS u (queue, item)
  ON CONFLICT (project, queue, item) DO UPDATE SET
    content_hash = EXCLUDED.content_hash,
    marked_at = EXCLUDED.marked_at"""


def save_node_summary(args: Args, scope: dict[str, Any]) -> Result:
    """Write a summary by hand, which no index run overwrites."""
    if scope["organization"]:
        return write_needs_member(scope, "summarise a node in")
    node_id = require_string(args, "node_id")
    summary = require_string(args, "summary")
    name = node_id.split("/")[-1] or node_id
    # Tagged manual so the indexer leaves it alone.
    with db.transaction() as client:
        client.query(
            """INSERT INTO nodes (project, id, name, type, summary, metadata)
             SELECT $1::text, $2::text, $3::text, $4::text, $5::text,
                    jsonb_strip_nulls(jsonb_build_object(
                      'summary_source', 'manual',
                      'summary_file_hash', (
                        SELECT i.hash
                          FROM nodes AS n
                          JOIN indexed_files AS i
                            ON i.project = n.project AND i.file_path = n.file_path
                         WHERE n.project = $1::text AND n.id = $2::text
                      )))
             ON CONFLICT (project, id) DO UPDATE SET
               summary = EXCLUDED.summary,
               metadata = nodes.metadata || EXCLUDED.metadata""",
            [scope["project"], node_id, name, "file", summary],
        )
        client.query(SAVE_SUMMARY_WORDS, [scope["project"], node_id])
        # The listing of the directory above holds this summary too.
        listed = ENTITY_SEPARATOR not in node_id and node_id != ROOT_ID
        client.query(
            MARK_OWED,
            [
                scope["project"],
                ["vector", "summary"] if listed else ["vector"],
                [node_id, parent_of(node_id)] if listed else [node_id],
                "",
            ],
        )
    queue.recount(scope["project"])
    return text_result(f"Summary successfully saved for node: {node_id}")


def member_rows(rows: list[db.Row], scope: dict[str, Any]) -> list[db.Row]:
    """Drop the project column unless the rows come from several members."""
    if scope["organization"]:
        return rows
    return [
        {key: value for key, value in row.items() if key != "project"} for row in rows
    ]


def get_node_summary(args: Args, scope: dict[str, Any]) -> Result:
    """Return the summary of a node, in every member that has one."""
    node_id = require_string(args, "node_id")
    rows = db.query(
        """SELECT n.project, n.id, n.summary, n.file_path, n.type,
                  n.metadata ->> 'summary_source' AS summary_source,
                  i.hash <> n.metadata ->> 'summary_file_hash' AS summary_stale
           FROM nodes AS n
           LEFT JOIN indexed_files AS i
             ON i.project = n.project AND i.file_path = n.file_path
          WHERE n.project = ANY ($1) AND n.id = $2
          ORDER BY n.project""",
        [scope["members"], node_id],
    )
    for row in rows:
        # Said only when the file was indexed again since the summary.
        if row.pop("summary_stale"):
            row["summary_stale"] = True
    commits.annotate(rows, None)
    return json_result(member_rows(rows, scope))


def get_overview(args: Args, scope: dict[str, Any]) -> Result:
    """Return the summary tree below a directory."""
    path = given(args, "path")
    overview = build_overview(
        scope["members"],
        path if isinstance(path, str) else "",
        read_bounded(args, "depth", DEFAULT_OVERVIEW_DEPTH, 0, MAX_OVERVIEW_DEPTH),
        given(args, "include_entities") is True,
        read_bounded(
            args,
            "token_budget",
            DEFAULT_OVERVIEW_BUDGET,
            MIN_TOKEN_BUDGET,
            MAX_TOKEN_BUDGET,
        ),
    )
    if not scope["organization"]:
        overview = without_key(overview, "project")
    return json_result(overview)


def get_file_hash(args: Args, scope: dict[str, Any]) -> Result:
    """Return the hash a file had when it was last indexed."""
    rel_path = require_string(args, "rel_path")
    rows = db.query(
        """SELECT project, hash, updated_at
           FROM indexed_files
          WHERE project = ANY ($1) AND file_path = $2
          ORDER BY project""",
        [scope["members"], rel_path],
    )
    return json_result(member_rows(rows, scope))


def clear_file_hash(args: Args, scope: dict[str, Any]) -> Result:
    """Forget a file's hash, so the next index run reads it again."""
    if scope["organization"]:
        return write_needs_member(scope, "clear a hash in")
    rel_path = require_string(args, "rel_path")
    db.query(
        "DELETE FROM indexed_files WHERE project = $1 AND file_path = $2",
        [scope["project"], rel_path],
    )
    return text_result(
        f"Hash cleared for file: {rel_path}. Re-indexing will now pick it up."
    )


def set_file_hash(args: Args, scope: dict[str, Any]) -> Result:
    """Record a file's hash."""
    if scope["organization"]:
        return write_needs_member(scope, "record a hash in")
    rel_path = require_string(args, "rel_path")
    file_hash = require_string(args, "hash")
    with db.transaction() as client:
        client.query(
            """INSERT INTO indexed_files (project, file_path, hash, updated_at)
             VALUES ($1, $2, $3, CURRENT_TIMESTAMP)
             ON CONFLICT (project, file_path) DO UPDATE SET
               hash = EXCLUDED.hash,
               updated_at = CURRENT_TIMESTAMP""",
            [scope["project"], rel_path, file_hash],
        )
        client.query(
            MARK_OWED,
            [
                scope["project"],
                ["embed", "summary"],
                [rel_path, rel_path],
                file_hash,
            ],
        )
    return text_result(f"Hash set for file: {rel_path}.")


def date_string(value: Any) -> str:  # noqa: ANN401
    """Spell a timestamp as JavaScript's String(date) does, in UTC."""
    if not isinstance(value, datetime):
        return str(value)
    moment = value.astimezone(UTC) if value.tzinfo else value
    zone = "GMT+0000 (Coordinated Universal Time)"
    return moment.strftime("%a %b %d %Y %H:%M:%S ") + zone


def list_indexed_files(args: Args, scope: dict[str, Any]) -> Result:
    """List the files an index run recorded."""
    if not scope["organization"]:
        return json_result(
            db.query(
                """SELECT file_path, hash, updated_at
                 FROM indexed_files
                WHERE project = $1
                ORDER BY updated_at DESC
                LIMIT $2""",
                [scope["project"], MAX_LISTED],
            )
        )
    # An organization takes a turn from each member, or one large member
    # would be the whole answer.
    rows = db.query(
        """WITH listed AS (
                 SELECT project, file_path, hash, updated_at,
                        ROW_NUMBER() OVER (
                          PARTITION BY project ORDER BY updated_at DESC
                        ) AS rn
                   FROM indexed_files
                  WHERE project = ANY ($1)
               )
               SELECT project, file_path, hash, updated_at
                 FROM listed
                ORDER BY rn, project
                LIMIT $2""",
        [scope["members"], MAX_RESULTS],
    )
    # Regrouped by member. Within one the previous server compared the
    # dates as text, newest spelling first, and that order is kept.
    rows.sort(key=lambda row: collate.key(date_string(row["updated_at"])), reverse=True)
    rows.sort(key=lambda row: collate.key(str(row["project"])))
    return json_result(rows)


Handler = Callable[[Args, Any], Result]

# Answered before any project is looked up: these name their own scope, span
# the database, or work on a built-in project.
EARLY: dict[str, Handler] = {
    "list_projects": list_projects,
    "drop_project": drop_project_tool,
    "save_plan": save_plan,
    "get_plans": get_plans,
    "drop_plan": drop_plan,
    "save_prompt": save_prompt,
    "get_prompts": get_prompts,
    "drop_prompt": drop_prompt,
    "save_roadmap": save_roadmap,
    "get_roadmaps": get_roadmaps,
    "drop_roadmap": drop_roadmap,
    "save_roadmap_item": save_roadmap_item,
    "drop_roadmap_item": drop_roadmap_item,
    "save_memory": save_memory,
    "get_memory": get_memory,
    "drop_memory": drop_memory,
    "save_suggestion": save_suggestion,
    "get_suggestions": get_suggestions,
    "drop_suggestion": drop_suggestion,
    "save_issue": save_issue,
    "get_issues": get_issues,
    "drop_issue": drop_issue,
    "save_external_ref": save_external_ref,
    "get_external_refs": get_external_refs,
    "drop_external_ref": drop_external_ref,
    "describe_project": describe_project_tool,
    "search_code_nodes": search_code_nodes,
    "search_code": search_code,
    "get_context": get_context,
    "search_text": search_text,
    "find_linked_name": find_linked_name,
}

SYMBOL_TOOLS = (
    "find_definition",
    "find_callers",
    "find_callees",
    "find_references",
    "find_implementations",
    "find_tests",
    "impact_analysis",
)
LINK_TOOLS = ("save_project_link", "drop_project_link")
EXPORT_TOOLS = ("save_project_export", "drop_project_export")
SKILL_TOOLS = ("list_skills", "get_skill")

# Reads that say so when the organization they name holds nothing.
SCOPED: dict[str, tuple[Handler, bool]] = {
    "get_code_graph_neighbors": (get_code_graph_neighbors, True),
    "get_project_links": (get_project_links, True),
    "trace": (trace, False),
    "shortest_path": (shortest_path, True),
    "save_node_summary": (save_node_summary, False),
    "get_node_summary": (get_node_summary, True),
    "get_overview": (get_overview, True),
    "get_file_hash": (get_file_hash, True),
    "clear_file_hash": (clear_file_hash, False),
    "set_file_hash": (set_file_hash, False),
    "list_indexed_files": (list_indexed_files, True),
}


def dispatch(name: str, args: Args, session_project: str | None) -> Result:
    """Run one tool; whatever it raises is the caller's to report."""
    if name in EARLY:
        return EARLY[name](args, session_project)
    if name in SKILL_TOOLS:
        return skill_tools(name, args, session_project)

    # Every read below covers the one project named, or the projects an
    # organization holds.
    scope = read_scope(read_project(args, session_project))
    nothing_held = scope["organization"] and not scope["members"]
    if name in LINK_TOOLS:
        return project_link_tools(name, args, scope)
    if name in EXPORT_TOOLS:
        return project_export_tools(name, args, scope)
    if name in SYMBOL_TOOLS:
        if nothing_held:
            return empty_organization(scope)
        return symbol_tools(name, args, scope)
    if name in SCOPED:
        handler, refuses_empty = SCOPED[name]
        if refuses_empty and nothing_held:
            return empty_organization(scope)
        return handler(args, scope)
    raise ToolError(f"Tool {name} not found")


def carried_chars(value: Any) -> int:  # noqa: ANN401
    """Count the characters of text a value carries, at any depth."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(carried_chars(item) for pair in value.items() for item in pair)
    if isinstance(value, list):
        return sum(carried_chars(item) for item in value)
    return 0


def call_tool(
    name: str,
    args: Args,
    session_project: str | None,
    principal: authn.Principal = authn.ANONYMOUS,
) -> Result:
    """Run one tool and answer; an error is an answer, never a dropped session."""
    held = CALLING_HOST.set(principal.host)
    caller = CALLER.set(principal)
    try:
        if carried_chars(args) > MAX_CALL_CHARS:
            raise ToolError(
                f"The arguments of {name} carry more than {MAX_CALL_CHARS} "
                "characters of text, which is more than one call stores."
            )
        check_access(principal, name, args, session_project)
        provenance.ORIGIN.set(provenance.origin_of(name))
        provenance.KEEP_SOURCE.set(name in provenance.SOURCE_KEPT)
        result = dispatch(name, args, session_project)
        if name in provenance.TREE_TOOLS:
            named = args.get("project") or session_project
            return oldparser.mark(result, named if isinstance(named, str) else None)
        return result
    except Exception as error:  # noqa: BLE001 - reported through the result
        said = message(error)
        LOG.warning("Tool %s failed: %s", name, said)
        return text_result(f"Error: {said}", True)
    finally:
        CALLER.reset(caller)
        CALLING_HOST.reset(held)

"""The tables of the database, one SQLModel class each.

The schema itself is the DDL in `migrations/versions`: these classes name its
rows for code and create nothing. `nodes` and `edges` have a unique index and
no primary key, so the columns of that index stand in as the key here;
`code_references` has neither, and its columns but `line` stand in.

No class is tied to another by a constraint or a mapped attribute. Tables are
tied by plain value columns, and `storage.PROJECT_COLUMNS` lists the ones
naming a project; `storage.ABOUT_COLUMNS` lists the ones that outlive it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import CIDR, JSONB, TSVECTOR
from sqlmodel import ARRAY, TIMESTAMP, Column, Field, SQLModel, Text

EMBEDDING_DIMENSIONS = 768
STAMP = TIMESTAMP(timezone=True)


class Project(SQLModel, table=True):
    """One indexed codebase, or a built-in holder of records."""

    __tablename__ = "projects"

    name: str = Field(primary_key=True, max_length=64)
    root_path: str = Field(sa_type=Text)
    indexed_at: datetime | None = Field(default=None, sa_type=STAMP)
    type: str = Field(default="codebase", max_length=50)
    description: str | None = Field(default=None, sa_type=Text)
    formats: list[str] = Field(default_factory=list, sa_type=ARRAY(Text))
    formats_at: datetime | None = Field(default=None, sa_type=STAMP)


class IndexJob(SQLModel, table=True):
    """One index run, with its counts once it has ended."""

    __tablename__ = "index_jobs"

    id: int | None = Field(default=None, primary_key=True)
    project: str = Field(max_length=64)
    status: str = Field(default="running", max_length=20)
    fresh: bool = False
    project_type: str | None = Field(default=None, max_length=50)
    files: int | None = None
    with_node: int | None = None
    entities: int | None = None
    edges: int | None = None
    pruned: int | None = None
    failures: int | None = None
    gaps: int | None = None
    error: str | None = Field(default=None, sa_type=Text)
    started_at: datetime | None = Field(default=None, sa_type=STAMP)
    finished_at: datetime | None = Field(default=None, sa_type=STAMP)


class Node(SQLModel, table=True):
    """A node of the graph: a file, a symbol, a directory or a record."""

    __tablename__ = "nodes"

    project: str = Field(primary_key=True, max_length=64)
    id: str = Field(primary_key=True, max_length=255)
    name: str = Field(max_length=255)
    type: str = Field(max_length=50)
    file_path: str | None = Field(default=None, sa_type=Text)
    content: str | None = Field(default=None, sa_type=Text)
    summary: str | None = Field(default=None, sa_type=Text)
    meta: dict[str, Any] | None = Field(
        default_factory=dict,
        # `metadata` is a name SQLModel keeps for itself.
        sa_column=Column("metadata", JSONB),
    )
    created_at: datetime | None = Field(default=None, sa_type=STAMP)


class Edge(SQLModel, table=True):
    """A relation between two nodes of one project."""

    __tablename__ = "edges"

    project: str = Field(primary_key=True, max_length=64)
    source_id: str = Field(primary_key=True, max_length=255)
    target_id: str = Field(primary_key=True, max_length=255)
    relation_type: str = Field(primary_key=True, max_length=50)
    meta: dict[str, Any] | None = Field(
        default_factory=dict,
        # `metadata` is a name SQLModel keeps for itself.
        sa_column=Column("metadata", JSONB),
    )


class Chunk(SQLModel, table=True):
    """A line range of a node: its words and its vector, never its text."""

    __tablename__ = "chunks"

    project: str = Field(primary_key=True, max_length=64)
    node_id: str = Field(primary_key=True, max_length=255)
    kind: str = Field(default="source", primary_key=True, max_length=16)
    chunk_index: int = Field(primary_key=True)
    start_line: int
    end_line: int
    words: str = Field(sa_type=TSVECTOR)
    content_hash: str = Field(max_length=32)
    model: str = Field(max_length=128)
    chunk_chars: int = 0
    chunker: int = 1
    embedding: list[float] | None = Field(
        default=None, sa_type=Vector(EMBEDDING_DIMENSIONS)
    )
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class IndexedFile(SQLModel, table=True):
    """The hash a file had when it was last indexed."""

    __tablename__ = "indexed_files"

    project: str = Field(primary_key=True, max_length=64)
    file_path: str = Field(primary_key=True, sa_type=Text)
    hash: str = Field(max_length=32)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class ParsedFile(SQLModel, table=True):
    """The revision of the parser that last read a file."""

    __tablename__ = "parsed_files"

    project: str = Field(primary_key=True, max_length=64)
    file_path: str = Field(primary_key=True, sa_type=Text)
    revision: str = Field(max_length=16)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class LinkRevision(SQLModel, table=True):
    """The revision of the code that last linked a project's edges."""

    __tablename__ = "link_revisions"

    project: str = Field(primary_key=True, max_length=64)
    revision: str = Field(max_length=16)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class ProjectLinkRevision(SQLModel, table=True):
    """The revision of the code that last recorded a project's cross-project links."""

    __tablename__ = "project_link_revisions"

    project: str = Field(primary_key=True, max_length=64)
    revision: str = Field(max_length=16)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class CachedSummary(SQLModel, table=True):
    """A model's summary, kept under the hash of the text it was asked about."""

    __tablename__ = "cached_summaries"

    project: str = Field(primary_key=True, max_length=64)
    content_hash: str = Field(primary_key=True, max_length=64)
    summary: str = Field(sa_type=Text)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class Settings(SQLModel, table=True):
    """What one project overrides; `_settings` holds the global level."""

    __tablename__ = "settings"

    project: str = Field(primary_key=True, max_length=64)
    ignore_patterns: str | None = Field(default=None, sa_type=Text)
    settings: dict[str, Any] = Field(default_factory=dict, sa_type=JSONB)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class OrgMember(SQLModel, table=True):
    """A project that belongs to an organization."""

    __tablename__ = "org_members"

    organization: str = Field(primary_key=True, max_length=64)
    project: str = Field(primary_key=True, max_length=64)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    owned: bool = False


class AgentSkill(SQLModel, table=True):
    """A skill handed to agents, built in or imported for one project."""

    __tablename__ = "agent_skills"

    id: int | None = Field(default=None, primary_key=True)
    project: str | None = Field(default=None, max_length=64)
    name: str = Field(max_length=64)
    content: str = Field(sa_type=Text)
    sha256: str = Field(max_length=64)
    source: str = Field(max_length=16)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class SkillSwitch(SQLModel, table=True):
    """Whether one project has one skill switched on."""

    __tablename__ = "skill_switches"

    project: str = Field(primary_key=True, max_length=64)
    skill_id: int = Field(primary_key=True)
    enabled: bool


class ProvidedName(SQLModel, table=True):
    """A name a project provides to others: an image, a package, a host."""

    __tablename__ = "provided_names"

    project: str = Field(primary_key=True, max_length=64)
    kind: str = Field(primary_key=True, max_length=16)
    name: str = Field(primary_key=True, max_length=255)
    node_id: str = Field(default="./", max_length=255)
    origin: str = Field(default="auto", max_length=16)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)


class TakenName(SQLModel, table=True):
    """A name a project takes from wherever it is provided."""

    __tablename__ = "taken_names"

    project: str = Field(primary_key=True, max_length=64)
    kind: str = Field(primary_key=True, max_length=16)
    name: str = Field(primary_key=True, max_length=255)
    source_id: str = Field(primary_key=True, max_length=255)
    relation_type: str = Field(primary_key=True, max_length=50)


class NetworkName(SQLModel, table=True):
    """A network or an address a project declares or mentions."""

    __tablename__ = "network_names"

    project: str = Field(primary_key=True, max_length=64)
    cidr: str = Field(primary_key=True, sa_type=CIDR)
    source_id: str = Field(primary_key=True, max_length=255)
    role: str = Field(primary_key=True, max_length=16)


class RoutePath(SQLModel, table=True):
    """A path an HTTP route is served at, through the routers mounting it."""

    __tablename__ = "route_paths"

    project: str = Field(primary_key=True, max_length=64)
    node_id: str = Field(primary_key=True, max_length=255)
    method: str = Field(primary_key=True, max_length=16)
    full_path: str = Field(primary_key=True, max_length=1024)
    mounted: bool = Field(default=False)


class NodeGitLink(SQLModel, table=True):
    """The newest commit among a node's lines, valid for one file hash and HEAD."""

    __tablename__ = "node_git_links"

    project: str = Field(primary_key=True, max_length=64)
    node_id: str = Field(primary_key=True, max_length=255)
    state: str = Field(max_length=16)
    hash: str | None = Field(default=None, max_length=40)
    file_hash: str = Field(max_length=32)
    head: str | None = Field(default=None, max_length=40)
    checked_at: datetime = Field(sa_type=STAMP)


class DeclaredLink(SQLModel, table=True):
    """A relation between two projects that somebody wrote down."""

    __tablename__ = "declared_links"

    id: int | None = Field(default=None, primary_key=True)
    source_project: str = Field(max_length=64)
    source_id: str = Field(default="./", max_length=255)
    target_project: str = Field(max_length=64)
    target_id: str = Field(default="./", max_length=255)
    relation_type: str = Field(max_length=50)
    note: str | None = Field(default=None, sa_type=Text)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)


class RecordLink(SQLModel, table=True):
    """The code a memory, a plan or a suggestion is about."""

    __tablename__ = "record_links"

    record_project: str = Field(primary_key=True, max_length=64)
    record_id: str = Field(primary_key=True, max_length=255)
    project: str = Field(primary_key=True, max_length=64)
    node_id: str = Field(primary_key=True, max_length=255)
    relation: str = Field(default="about", max_length=50)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)


class RecordName(SQLModel, table=True):
    """A name of an outside thing, a metric or a host, that a record is about."""

    __tablename__ = "record_names"

    record_project: str = Field(primary_key=True, max_length=64)
    record_id: str = Field(primary_key=True, max_length=255)
    kind: str = Field(primary_key=True, max_length=32)
    name: str = Field(primary_key=True, max_length=1024)


class Prompt(SQLModel, table=True):
    """The execution prompt of one plan, named by that plan's id."""

    __tablename__ = "prompts"

    id: str = Field(primary_key=True, max_length=255)
    plan_id: str = Field(max_length=255)
    about: str | None = Field(default=None, max_length=64)
    title: str = Field(sa_type=Text)
    content: str = Field(sa_type=Text)
    status: str = Field(default="active", max_length=50)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class Roadmap(SQLModel, table=True):
    """An ordered list of what is to be done, for one project or for none."""

    __tablename__ = "roadmaps"

    id: str = Field(primary_key=True, max_length=255)
    about: str | None = Field(default=None, max_length=64)
    title: str = Field(sa_type=Text)
    content: str | None = Field(default=None, sa_type=Text)
    status: str = Field(default="active", max_length=50)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class RoadmapItem(SQLModel, table=True):
    """One item of a roadmap, and the plan that carries it out when it has one."""

    __tablename__ = "roadmap_items"

    roadmap_id: str = Field(primary_key=True, max_length=255)
    id: str = Field(primary_key=True, max_length=255)
    position: int
    section: str = Field(default="", max_length=255)
    title: str = Field(sa_type=Text)
    content: str | None = Field(default=None, sa_type=Text)
    status: str = Field(default="open", max_length=50)
    plan_id: str = Field(default="", max_length=255)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    updated_at: datetime | None = Field(default=None, sa_type=STAMP)


class SummaryWords(SQLModel, table=True):
    """The words of one node's summary, for the nodes a search matches by it."""

    __tablename__ = "summary_words"

    project: str = Field(primary_key=True, max_length=64)
    node_id: str = Field(primary_key=True, max_length=255)
    words: str = Field(sa_type=TSVECTOR)
    summary_hash: str = Field(max_length=32)


class SummaryWordsFilled(SQLModel, table=True):
    """A project whose summary words are all written."""

    __tablename__ = "summary_words_filled"

    project: str = Field(primary_key=True, max_length=64)
    filled_at: datetime | None = Field(default=None, sa_type=STAMP)


class OwedWork(SQLModel, table=True):
    """A file, a directory or a node one queue of a project still has to do."""

    __tablename__ = "owed_work"

    project: str = Field(primary_key=True, max_length=64)
    queue: str = Field(primary_key=True, max_length=16)
    item: str = Field(primary_key=True, sa_type=Text)
    content_hash: str = Field(default="", max_length=64)
    marked_at: datetime = Field(sa_type=STAMP)


class OwedWorkFilled(SQLModel, table=True):
    """A queue whose project had its earlier work recorded, and for which version."""

    __tablename__ = "owed_work_filled"

    project: str = Field(primary_key=True, max_length=64)
    queue: str = Field(primary_key=True, max_length=16)
    version: str = Field(sa_type=Text)
    filled_at: datetime = Field(sa_type=STAMP)


class CodeReference(SQLModel, table=True):
    """An import, a call or a base one symbol of a file names, unresolved."""

    __tablename__ = "code_references"

    project: str = Field(primary_key=True, max_length=64)
    file_path: str = Field(primary_key=True, sa_type=Text)
    source_id: str = Field(primary_key=True, max_length=255)
    kind: str = Field(primary_key=True, max_length=32)
    name: str = Field(primary_key=True, max_length=255)
    receiver: str = Field(default="", primary_key=True, max_length=255)
    line: int


class AuthPrincipal(SQLModel, table=True):
    """A person who logged in through an issuer, and the role they hold."""

    __tablename__ = "auth_principals"

    issuer: str = Field(primary_key=True, max_length=255)
    subject: str = Field(primary_key=True, max_length=255)
    display: str | None = Field(default=None, sa_type=Text)
    role: str = Field(default="reader", max_length=16)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    last_login_at: datetime | None = Field(default=None, sa_type=STAMP)


class AuthToken(SQLModel, table=True):
    """A token an agent or a script carries, kept as the hash of its secret."""

    __tablename__ = "auth_tokens"

    id: str = Field(primary_key=True, max_length=32)
    secret_sha256: str = Field(max_length=64)
    kind: str = Field(max_length=16)
    name: str = Field(sa_type=Text)
    role: str = Field(default="reader", max_length=16)
    scopes: list[str] = Field(default_factory=list, sa_type=ARRAY(Text))
    projects: list[str] = Field(default_factory=list, sa_type=ARRAY(Text))
    host: str | None = Field(default=None, max_length=255)
    created_by: str | None = Field(default=None, sa_type=Text)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    expires_at: datetime | None = Field(default=None, sa_type=STAMP)
    last_used_at: datetime | None = Field(default=None, sa_type=STAMP)
    revoked_at: datetime | None = Field(default=None, sa_type=STAMP)


class AuthSession(SQLModel, table=True):
    """A browser session, kept as the hash of its cookie."""

    __tablename__ = "auth_sessions"

    id_sha256: str = Field(primary_key=True, max_length=64)
    issuer: str = Field(max_length=255)
    subject: str = Field(max_length=255)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    expires_at: datetime = Field(sa_type=STAMP)
    last_seen_at: datetime | None = Field(default=None, sa_type=STAMP)


class Agent(SQLModel, table=True):
    """A host agent an operator knows of, approved or still waiting."""

    __tablename__ = "agents"

    id: str = Field(primary_key=True, max_length=36)
    name: str = Field(sa_type=Text)
    labels: list[str] = Field(default_factory=list, sa_type=ARRAY(Text))
    state: str = Field(default="pending", max_length=16)
    version: str | None = Field(default=None, sa_type=Text)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)
    approved_at: datetime | None = Field(default=None, sa_type=STAMP)
    approved_by: str | None = Field(default=None, sa_type=Text)
    last_seen_at: datetime | None = Field(default=None, sa_type=STAMP)


class AgentSecret(SQLModel, table=True):
    """Which generations of an agent's credential are valid; no key is stored."""

    __tablename__ = "agent_secrets"

    agent_id: str = Field(primary_key=True, max_length=36)
    kid: str = Field(max_length=64)
    generation: int = 0
    pending_generation: int | None = None


class AgentMasterKey(SQLModel, table=True):
    """A key agents' credentials derive from; the stack makes the current one itself."""

    __tablename__ = "agent_master_keys"

    kid: str = Field(primary_key=True, max_length=64)
    key: str = Field(sa_type=Text)
    created_at: datetime | None = Field(default=None, sa_type=STAMP)


class AgentRegistration(SQLModel, table=True):
    """An agent asking to enroll, kept as the hash of its one-time claim code."""

    __tablename__ = "agent_registrations"

    agent_id: str = Field(primary_key=True, max_length=36)
    name: str = Field(sa_type=Text)
    labels: list[str] = Field(default_factory=list, sa_type=ARRAY(Text))
    exports: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSONB)
    claim_sha256: str = Field(max_length=64)
    registered_at: datetime | None = Field(default=None, sa_type=STAMP)
    expires_at: datetime = Field(sa_type=STAMP)
    approved_at: datetime | None = Field(default=None, sa_type=STAMP)


class AgentExport(SQLModel, table=True):
    """A directory an agent offers, approved separately from the agent."""

    __tablename__ = "agent_exports"

    agent_id: str = Field(primary_key=True, max_length=36)
    name: str = Field(primary_key=True, max_length=64)
    host_path: str = Field(sa_type=Text)
    state: str = Field(default="pending", max_length=16)
    announced_at: datetime | None = Field(default=None, sa_type=STAMP)
    decided_at: datetime | None = Field(default=None, sa_type=STAMP)
    decided_by: str | None = Field(default=None, sa_type=Text)


class ProjectSource(SQLModel, table=True):
    """The export a project is bound to and read through; `verified_at` is unread."""

    __tablename__ = "project_sources"

    project: str = Field(primary_key=True, max_length=64)
    agent_id: str = Field(max_length=36)
    export: str = Field(max_length=64)
    host_path: str = Field(sa_type=Text)
    bound_at: datetime | None = Field(default=None, sa_type=STAMP)
    bound_by: str | None = Field(default=None, sa_type=Text)
    verified_at: datetime | None = Field(default=None, sa_type=STAMP)

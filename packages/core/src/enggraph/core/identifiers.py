"""Shape the ids the graph stores.

Both the pure resolver and the SQL layer build node ids, so the rules live
here rather than in either of them.
"""

from __future__ import annotations

import posixpath
import re
from importlib.resources import files

from enggraph.core.config import (
    BUILTIN_NAME_PREFIX,
    ENTITY_SEPARATOR,
    MAX_NODE_ID_LENGTH,
    MAX_PROJECT_NAME_LENGTH,
)
from enggraph.core.failures import Refusal

ROOT_ID = "./"

# A project name travels in the /mcp/<name> endpoint as well as in the
# database, so it is kept to what survives a URL path segment untouched.
_PROJECT_NAME_ALLOWED = re.compile(r"[^a-z0-9._-]+")


def parent_of(node_id: str) -> str:
    """Return the directory id holding a file or a directory id."""
    parent = posixpath.dirname(node_id.rstrip("/"))
    return f"{parent}/" if parent else ROOT_ID


FQDN = re.compile(
    r"^(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9_-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$",
    re.I,
)


# The IANA root zone: only a zone in it makes a two-label name a host, so
# `first.last` is a person while `alpha.systems` is a domain.
ROOT_ZONES = frozenset(
    line.strip()
    for line in files("enggraph.core")
    .joinpath("zones.txt")
    .read_text("ascii")
    .splitlines()
    if line.strip() and not line.startswith("#")
)


def is_fqdn(name: str) -> bool:
    """Report whether a name is a fully qualified host name, not an address.

    Three labels or more pass, private zones included; two pass only in a
    zone of the root.
    """
    name = name.rstrip(".")
    if not FQDN.match(name):
        return False
    labels = name.split(".")
    return len(labels) > 2 or labels[-1].lower() in ROOT_ZONES


def truncate(value: str, limit: int) -> str:
    """Clip a value to what the database column accepts."""
    return value if len(value) <= limit else value[:limit]


def entity_node_id(rel_path: str, name: str) -> str:
    """Build the file scoped id of an entity node."""
    return truncate(f"{rel_path}{ENTITY_SEPARATOR}{name}", MAX_NODE_ID_LENGTH)


def owner_path(node_id: str) -> str:
    """Return the file part of an entity node id."""
    return node_id.split(ENTITY_SEPARATOR, 1)[0]


def project_name(explicit: str, root_path: str) -> str:
    """Settle on the name a project is addressed by.

    An explicit name wins; otherwise the last segment of the root path is
    used, which is what makes indexing a neighbour a matter of naming its
    directory and nothing else.
    """
    candidate = explicit.strip() or posixpath.basename(root_path.rstrip("/"))
    # Checked before the cleaning below, which would turn `_memory` into
    # `memory` and index a tree into the built-in project without saying so.
    if candidate.startswith(BUILTIN_NAME_PREFIX):
        raise Refusal(
            f"project name {candidate!r} is reserved: names starting with "
            f"{BUILTIN_NAME_PREFIX!r} belong to the built-in projects, which "
            "hold records written by an agent rather than an indexed tree; "
            "pass PROJECT_NAME to index this one under another name"
        )
    cleaned = _PROJECT_NAME_ALLOWED.sub("-", candidate.lower()).strip("-")
    # "." and ".." survive the allowed set and would name the parent of every
    # per-project directory the name is used for.
    if not cleaned or cleaned in {".", ".."}:
        raise Refusal(
            f"cannot derive a project name from {root_path!r}; "
            "pass PROJECT_NAME explicitly"
        )
    return truncate(cleaned, MAX_PROJECT_NAME_LENGTH)

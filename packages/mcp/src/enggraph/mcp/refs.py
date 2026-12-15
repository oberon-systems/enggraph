"""External references: where an outside system holds what is known about a name."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from enggraph.core import db
from enggraph.mcp.errors import ToolError
from enggraph.mcp.links import FOUND_KINDS, NETWORK_KIND, as_network, normalize_name

MAX_NAMES = 20
MAX_URL_LENGTH = 2048
MAX_SYSTEM_LENGTH = 64
URL_SCHEMES = ("http", "https")
SECRET_WORDS = ("token", "key", "secret", "password", "passwd", "auth", "sig")
SYSTEM_NAME = re.compile(r"\A[a-z0-9][a-z0-9._-]*\Z")

Name = tuple[str, str]


def read_url(raw: str) -> str:
    """Return an address to store, or refuse one that is no link or carries a secret."""
    url = raw.strip()
    if len(url) > MAX_URL_LENGTH:
        raise ToolError(f'Argument "url" is longer than {MAX_URL_LENGTH} characters')
    try:
        parts = urlsplit(url)
        named_user = parts.username is not None or parts.password is not None
    except ValueError as error:
        raise ToolError(f'Argument "url" is no address: {error}') from error
    if parts.scheme.lower() not in URL_SCHEMES or not parts.hostname:
        raise ToolError('Argument "url" must be an http or https address with a host')
    if named_user:
        raise ToolError(
            'Argument "url" carries user info (user:password@). A reference is '
            "a pointer anyone reading it may see: store the address without it, "
            "and keep the credential in the outside system's own client."
        )
    # A fragment can carry parameters too, as an OAuth redirect does.
    params = [*parse_qsl(parts.query, True), *parse_qsl(parts.fragment, True)]
    for key, _ in params:
        lowered = key.lower()
        word = next((one for one in SECRET_WORDS if one in lowered), None)
        if word is not None:
            raise ToolError(
                f'Argument "url" carries the parameter "{key}", named like a '
                f"{word}: a reference is a pointer anyone reading it may see. "
                "Store the address without it; the outside system's own client "
                "holds the credential."
            )
    return url


def read_system(raw: str) -> str:
    """Return the name of an outside system, in lower case."""
    system = raw.strip().lower()
    if len(system) > MAX_SYSTEM_LENGTH or not SYSTEM_NAME.fullmatch(system):
        raise ToolError(
            'Argument "system" is one word in lower case, such as grafana, '
            f"foreman, rag or github, at most {MAX_SYSTEM_LENGTH} characters"
        )
    return system


def stored_name(kind: str, raw: str) -> str:
    """Return a name as a reference stores it for its kind; empty when it is none."""
    if kind == NETWORK_KIND:
        return as_network(raw) or ""
    return normalize_name(kind, raw)


def read_names(raw: Any) -> list[Name] | None:  # noqa: ANN401
    """Read a `names` argument; absent is None, which keeps the names as they are."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ToolError('Argument "names" must be an array of { kind, name }')
    names: dict[Name, None] = {}
    for item in raw:
        kind = item.get("kind") if isinstance(item, dict) else None
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(kind, str) or not isinstance(name, str):
            raise ToolError('Every entry of "names" is { kind, name }')
        if kind not in FOUND_KINDS:
            raise ToolError(f"A name's kind must be one of {', '.join(FOUND_KINDS)}")
        stored = stored_name(kind, name)
        if stored == "":
            raise ToolError(f'"{name}" is no {kind} name a reference can be found by')
        names[(kind, stored)] = None
    if len(names) > MAX_NAMES:
        raise ToolError(f"A reference names at most {MAX_NAMES} names")
    return list(names)


def replace_record_names(
    client: db.Session, record_project: str, record_id: str, names: list[Name]
) -> None:
    """Make a record's names exactly `names`, inside the caller's transaction."""
    client.query(
        "DELETE FROM record_names WHERE record_project = $1 AND record_id = $2",
        [record_project, record_id],
    )
    client.query(
        """INSERT INTO record_names (record_project, record_id, kind, name)
     SELECT $1::text, $2::text, w.kind, w.name
       FROM unnest($3::text[], $4::text[]) AS w (kind, name)""",
        [record_project, record_id, [k for k, _ in names], [n for _, n in names]],
    )


def names_of_records(
    record_project: str, record_ids: list[str]
) -> dict[str, list[dict[str, str]]]:
    """Return the names of each record, as { kind, name }."""
    found: dict[str, list[dict[str, str]]] = {}
    if not record_ids:
        return found
    rows = db.query(
        """SELECT record_id, kind, name FROM record_names
      WHERE record_project = $1 AND record_id = ANY ($2::text[])
      ORDER BY record_id, kind, name""",
        [record_project, record_ids],
    )
    for row in rows:
        found.setdefault(row["record_id"], []).append(
            {"kind": row["kind"], "name": row["name"]}
        )
    return found


def with_names(record_project: str, rows: list[db.Row]) -> list[db.Row]:
    """Add `names` to every row of a reference listing."""
    names = names_of_records(record_project, [row["id"] for row in rows])
    return [{**row, "names": names.get(row["id"], [])} for row in rows]

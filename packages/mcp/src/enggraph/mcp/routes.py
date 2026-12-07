"""The paths a route is served at, as a tool answer says them."""

from __future__ import annotations

from enggraph.core import db


def served_at(found: list[db.Row]) -> dict[str, list[str]]:
    """Split a route's paths into the served ones and the partial ones.

    A path is partial when its router chain ends at a router that is no
    application and that nothing the project holds mounts.
    """
    paths: dict[str, list[str]] = {}
    for one in found:
        field = "paths" if one["mounted"] else "partial_paths"
        paths.setdefault(field, []).append(f"{one['method']} {one['full_path']}")
    return paths

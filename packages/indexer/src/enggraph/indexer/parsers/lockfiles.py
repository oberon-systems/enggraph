"""Read the packages a lock file pins.

Every pin becomes a node named `<package>@<version>`, so a record about a
pinned dependency lands on the file that pins it and a version is found by
name. The node type is one name search ranks after every other.
"""

from __future__ import annotations

import json
import posixpath
import re
import tomllib
from collections.abc import Iterator
from typing import Any

from enggraph.core.config import LOCKED_PACKAGE_TYPE
from enggraph.indexer.parsers.base import TextParser, unique_pairs

NODE_MODULES = "node_modules/"
TERRAFORM_LOCK = ".terraform.lock.hcl"
PACKAGE_LOCK = "package-lock.json"
PROVIDER_BLOCK = re.compile(r'^\s*provider\s+"([^"]+)"\s*\{')
VERSION_LINE = re.compile(r'^\s*version\s*=\s*"([^"]+)"')


def pinned(name: str, version: str) -> str:
    """Name a pin by its package and, when the lock file gives one, its version."""
    return f"{name}@{version}" if version else name


def toml_pins(content: str) -> Iterator[str]:
    """Yield the `[[package]]` tables of Cargo.lock, poetry.lock and uv.lock."""
    try:
        document = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return
    packages = document.get("package")
    for entry in packages if isinstance(packages, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            yield pinned(entry["name"], str(entry.get("version") or ""))


def npm_v1_pins(dependencies: Any) -> Iterator[str]:  # noqa: ANN401
    """Yield the nested `dependencies` of a version 1 package-lock.json."""
    if not isinstance(dependencies, dict):
        return
    for name, entry in dependencies.items():
        if isinstance(entry, dict):
            yield pinned(name, str(entry.get("version") or ""))
            yield from npm_v1_pins(entry.get("dependencies"))


def npm_pins(content: str) -> Iterator[str]:
    """Yield the installed packages of a package-lock.json, any version of it."""
    try:
        document = json.loads(content)
    except ValueError:
        return
    if not isinstance(document, dict):
        return
    packages = document.get("packages")
    if not isinstance(packages, dict):
        yield from npm_v1_pins(document.get("dependencies"))
        return
    for path, entry in packages.items():
        # "" is the project itself, and a path outside node_modules a workspace.
        if NODE_MODULES not in path or not isinstance(entry, dict):
            continue
        name = entry.get("name") or path.rsplit(NODE_MODULES, 1)[-1]
        yield pinned(str(name), str(entry.get("version") or ""))


def terraform_pins(content: str) -> Iterator[str]:
    """Yield the providers of a .terraform.lock.hcl, each with its version."""
    provider = ""
    for line in content.splitlines():
        opened = PROVIDER_BLOCK.match(line)
        if opened:
            if provider:
                yield provider
            provider = opened.group(1)
            continue
        version = VERSION_LINE.match(line)
        if provider and version:
            yield pinned(provider, version.group(1))
            provider = ""
    if provider:
        yield provider


class LockfileParser(TextParser):
    """Lock file parser: one node per pinned package, and no edges."""

    FAMILY = "lockfile"

    def get_entities(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return the pins of a lock file, in the order it lists them."""
        name = posixpath.basename(rel_path).lower()
        if name == TERRAFORM_LOCK:
            pins = terraform_pins(content)
        elif name == PACKAGE_LOCK:
            pins = npm_pins(content)
        else:
            pins = toml_pins(content)
        return unique_pairs((pin, LOCKED_PACKAGE_TYPE) for pin in pins)

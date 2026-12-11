"""Ansible's INI files, which carry no extension a parser is chosen by.

An INI inventory gives a node to each group and each host it lists, with an
edge from a group to its hosts and to the groups it holds. An ansible.cfg
gives its sections, and an edge to every inventory it points at.
"""

from __future__ import annotations

import configparser
import posixpath
import re
from dataclasses import dataclass, field

from enggraph.core.config import MAX_SUMMARY_LENGTH
from enggraph.core.identifiers import truncate
from enggraph.indexer.parsers.base import KeyValue, TextParser, qualified

ANSIBLE_CFG = "ansible.cfg"
INI_INVENTORY_NAMES = frozenset({"hosts", "hosts.ini", "inventory", "inventory.ini"})
INVENTORY_DIRS = ("inventory", "inventories")
INVENTORY_VARS_DIRS = ("group_vars", "host_vars")
INI_SECTION = re.compile(r"^\[([^\]]+)\]$")
HOST_RANGE = re.compile(r"\[([0-9]+|[A-Za-z]):([0-9]+|[A-Za-z])\]")
MAX_RANGE = 256
UNGROUPED = "ungrouped"
HAS_HOST = "has_host"
HAS_CHILD = "has_child"
INCLUDES = "includes"
LISTED_NAMES = 5


def is_ini_inventory_path(file_path: str) -> bool:
    """Report whether a path names an INI inventory: by name, or by its folder."""
    parts = file_path.lower().split("/")
    name = parts[-1]
    if name in INI_INVENTORY_NAMES:
        return True
    folders = parts[:-1]
    return (
        "." not in name
        and any(one in INVENTORY_DIRS for one in folders)
        and not any(one in INVENTORY_VARS_DIRS for one in folders)
    )


def expand_ranges(host: str) -> list[str]:
    """Return the hosts a pattern such as web[01:03] stands for."""
    match = HOST_RANGE.search(host)
    if match is None:
        return [host]
    start, end = match.group(1), match.group(2)
    if start.isdigit() and end.isdigit():
        width = len(start) if start.startswith("0") else 0
        steps = [str(one).zfill(width) for one in range(int(start), int(end) + 1)]
    elif start.isalpha() and end.isalpha():
        steps = [chr(one) for one in range(ord(start), ord(end) + 1)]
    else:
        return []
    head, tail = host[: match.start()], host[match.end() :]
    expanded = [
        one for step in steps[:MAX_RANGE] for one in expand_ranges(head + step + tail)
    ]
    return expanded[:MAX_RANGE]


def configured_inventories(rel_path: str, content: str) -> list[str]:
    """Return the tree paths the `inventory` of an ansible.cfg points at."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(content)
    except configparser.Error:
        return []
    raw = parser.get("defaults", "inventory", fallback="")
    directory = posixpath.dirname(rel_path)
    found: list[str] = []
    for entry in (one.strip() for one in raw.split(",")):
        if entry and not entry.startswith(("/", "~", "$")):
            joined = posixpath.normpath(posixpath.join(directory, entry))
            if not joined.startswith(".."):
                found.append(joined)
    return found


@dataclass
class Group:
    """What an inventory says of one group, over every section naming it."""

    name: str
    first: int
    last: int
    hosts: list[str] = field(default_factory=list)
    children: list[str] = field(default_factory=list)
    variables: list[str] = field(default_factory=list)


def ini_groups(content: str) -> list[Group] | None:
    """Return the groups of an INI inventory in order, None for another format.

    A line naming a host and then a bare word is the hosts(5) format, which
    shares the file name and lists addresses rather than an inventory.
    """
    groups: dict[str, Group] = {}
    current: Group | None = None
    part = "hosts"
    for number, raw in enumerate(content.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith(";"):
            continue
        header = INI_SECTION.match(line)
        if header:
            name, _, part = header.group(1).strip().partition(":")
            part = part or "hosts"
            current = groups.setdefault(name, Group(name, number, number))
            current.last = number
            continue
        if current is None:
            current = groups.setdefault(UNGROUPED, Group(UNGROUPED, number, number))
        current.last = number
        tokens = line.split()
        if part == "vars":
            current.variables.append(line.split("=", 1)[0].strip())
        elif part == "children":
            current.children.append(tokens[0])
        else:
            if len(tokens) > 1 and "=" not in tokens[1]:
                return None
            current.hosts.extend(expand_ranges(tokens[0]))
    return list(groups.values())


def listing(label: str, names: list[str]) -> str:
    """Name up to LISTED_NAMES of a list, and how many more there are."""
    shown = ", ".join(names[:LISTED_NAMES])
    more = len(names) - LISTED_NAMES
    return f"{label} {shown}" + (f" and {more} more" if more > 0 else "")


def group_summary(group: Group) -> str:
    """Say which hosts and groups a group holds and which variables it sets."""
    parts: list[str] = []
    if group.hosts:
        parts.append(listing("holds hosts", list(dict.fromkeys(group.hosts))))
    if group.children:
        parts.append(listing("holds groups", list(dict.fromkeys(group.children))))
    if group.variables:
        parts.append(listing("sets", list(dict.fromkeys(group.variables))))
    if not parts:
        return ""
    text = "; ".join(parts)
    return truncate(f"{text[0].upper()}{text[1:]}.", MAX_SUMMARY_LENGTH)


class InventoryParser(TextParser):
    """INI inventory parser: groups, their hosts and the groups they hold."""

    FAMILY = "ansible"

    def get_entities(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return each group with its lines, then each host once."""
        groups = ini_groups(content) or []
        entities = [
            {
                "name": qualified("group", group.name),
                "type": "group",
                "line": str(group.first),
                "end_line": str(group.last),
            }
            for group in groups
        ]
        hosts = dict.fromkeys(host for group in groups for host in group.hosts)
        entities.extend(
            {"name": qualified("host", host), "type": "host"} for host in hosts
        )
        return entities

    def get_relations(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return an edge from every group to each host and group it holds."""
        relations: dict[tuple[str, str, str], dict[str, str]] = {}
        for group in ini_groups(content) or []:
            source = qualified("group", group.name)
            targets = [(qualified("host", one), HAS_HOST) for one in group.hosts]
            targets += [(qualified("group", one), HAS_CHILD) for one in group.children]
            for target, kind in targets:
                relations[(source, target, kind)] = {
                    "source": source,
                    "target": target,
                    "type": kind,
                    "scope": "symbol",
                }
        return list(relations.values())

    def get_values(self, content: str, rel_path: str) -> list[KeyValue]:
        """Return what each group holds; a variable is named, never its value."""
        return [
            KeyValue(qualified("group", group.name), summary, ())
            for group in ini_groups(content) or []
            if (summary := group_summary(group))
        ]


class AnsibleCfgParser(TextParser):
    """ansible.cfg parser: its sections and the inventories it reads."""

    FAMILY = "ansible"

    def get_entities(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return each section with the lines it spans."""
        spans: dict[str, list[int]] = {}
        current: list[int] | None = None
        for number, raw in enumerate(content.splitlines(), start=1):
            line = raw.split("#", 1)[0].split(";", 1)[0].strip()
            if not line:
                continue
            header = INI_SECTION.match(line)
            if header:
                current = spans.setdefault(header.group(1).strip(), [number, number])
            if current is not None:
                current[1] = number
        return [
            {
                "name": qualified("section", name),
                "type": "section",
                "line": str(first),
                "end_line": str(last),
            }
            for name, (first, last) in spans.items()
        ]

    def get_relations(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return an edge to every inventory the configuration reads."""
        directory = posixpath.dirname(rel_path)
        return [
            {
                "source": qualified("section", "defaults"),
                "target": posixpath.relpath(target, directory or "."),
                "type": INCLUDES,
                "scope": "file",
            }
            for target in configured_inventories(rel_path, content)
        ]

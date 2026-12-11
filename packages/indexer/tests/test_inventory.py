"""Ansible's INI files: an inventory of groups and hosts, and ansible.cfg."""

from __future__ import annotations

import pytest

from enggraph.indexer.parsers import get_parser, is_default_source
from enggraph.indexer.parsers.inventory import (
    AnsibleCfgParser,
    InventoryParser,
    is_ini_inventory_path,
)

INVENTORY = """alpha.example.com

[web]
web[01:02].example.com ansible_port=2222
beta.example.com

[db]
db.example.com

[prod:children]
web
db

[prod:vars]
ansible_user=deploy
ansible_become_pass=hunter2
"""

ETC_HOSTS = """127.0.0.1 localhost
192.0.2.10 alpha.example.com alpha
"""

CONFIG = """[defaults]
inventory = ./envs/prod/hosts
roles_path = roles

[ssh_connection]
pipelining = True
"""


@pytest.mark.parametrize(
    ("path", "parser"),
    [
        ("ops/hosts", InventoryParser),
        ("inventory.ini", InventoryParser),
        ("inventories/prod/staging", InventoryParser),
        ("ops/ansible.cfg", AnsibleCfgParser),
    ],
)
def test_an_extensionless_ansible_file_is_indexed(path: str, parser: type) -> None:
    """Neither an extension nor a shebang chooses these, their names do."""
    assert is_default_source(path)
    assert isinstance(get_parser(path), parser)


def test_variables_under_an_inventory_are_no_inventory() -> None:
    """group_vars holds YAML without an extension, not hosts."""
    assert not is_ini_inventory_path("inventories/prod/group_vars/all")
    assert not is_default_source("inventories/prod/group_vars/all")


def test_an_inventory_gives_its_groups_with_lines_and_its_hosts() -> None:
    """A group spans the sections naming it; a host range is expanded."""
    entities = InventoryParser().get_entities(INVENTORY, "hosts")
    assert entities == [
        {"name": "group.ungrouped", "type": "group", "line": "1", "end_line": "1"},
        {"name": "group.web", "type": "group", "line": "3", "end_line": "5"},
        {"name": "group.db", "type": "group", "line": "7", "end_line": "8"},
        {"name": "group.prod", "type": "group", "line": "10", "end_line": "16"},
        {"name": "host.alpha.example.com", "type": "host"},
        {"name": "host.web01.example.com", "type": "host"},
        {"name": "host.web02.example.com", "type": "host"},
        {"name": "host.beta.example.com", "type": "host"},
        {"name": "host.db.example.com", "type": "host"},
    ]


def test_a_group_points_at_its_hosts_and_the_groups_it_holds() -> None:
    """The edges leave the group, and resolve inside the file."""
    relations = InventoryParser().get_relations(INVENTORY, "hosts")
    pairs = {(one["source"], one["target"], one["type"]) for one in relations}
    assert ("group.web", "host.web02.example.com", "has_host") in pairs
    assert ("group.prod", "group.db", "has_child") in pairs
    assert all(one["scope"] == "symbol" for one in relations)


def test_a_group_summary_names_variables_and_never_their_values() -> None:
    """A password set in an inventory stays out of the graph."""
    values = {
        one.name: one.summary
        for one in InventoryParser().get_values(INVENTORY, "hosts")
    }
    assert values["group.prod"] == (
        "Holds groups web, db; sets ansible_user, ansible_become_pass."
    )
    assert "hunter2" not in " ".join(values.values())


def test_a_hosts_file_of_addresses_is_no_inventory() -> None:
    """hosts(5) shares the name: an address then a bare name gives nothing."""
    parser = InventoryParser()
    assert parser.get_entities(ETC_HOSTS, "files/hosts") == []
    assert parser.get_relations(ETC_HOSTS, "files/hosts") == []


def test_ansible_cfg_gives_its_sections_and_its_inventory() -> None:
    """The inventory edge leaves [defaults] and is a path from the file."""
    parser = AnsibleCfgParser()
    assert parser.get_entities(CONFIG, "ops/ansible.cfg") == [
        {"name": "section.defaults", "type": "section", "line": "1", "end_line": "3"},
        {
            "name": "section.ssh_connection",
            "type": "section",
            "line": "5",
            "end_line": "6",
        },
    ]
    assert parser.get_relations(CONFIG, "ops/ansible.cfg") == [
        {
            "source": "section.defaults",
            "target": "envs/prod/hosts",
            "type": "includes",
            "scope": "file",
        }
    ]

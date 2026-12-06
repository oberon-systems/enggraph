"""The networks and addresses a tree declares, mentions or lists."""

from __future__ import annotations

import pytest

from enggraph.indexer.networklinks import (
    NetworkName,
    is_network_file,
    network_names,
    networks_in,
    unique_network_names,
)

DATA = """# see docs: the private network 198.18.0.0/16
docker:
  bip: 192.0.2.1/26
vpn::subnet: '198.51.100.0 255.255.255.0'
cidr_block: "203.0.113.0/25"
upstream: 192.0.2.10:8080
api: http://198.51.100.7/v1
v6: 2001:db8::1/64
"""
TERRAFORM = """resource "aws_subnet" "web" {
  cidr_block = "192.0.2.0/24"
}

resource "aws_security_group" "web" {
  ingress {
    cidr_blocks = ["198.51.100.0/24"]
  }
}
"""


def cidrs(text: str) -> list[str]:
    """Spell what a text holds the way the table stores it."""
    return [str(one) for one in networks_in(text)]


def test_data_names_networks_addresses_and_masks() -> None:
    """A prefix, a dotted mask, a port and a URL are all read."""
    assert cidrs(DATA) == [
        "198.18.0.0/16",
        "192.0.2.0/26",
        "198.51.100.0/24",
        "203.0.113.0/25",
        "192.0.2.10/32",
        "198.51.100.7/32",
        "2001:db8::/64",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "0.0.0.0/0",
        "::/0",
        "127.0.0.1",
        "169.254.1.1",
        "224.0.0.5",
        "255.255.255.0",
        "fe80::1",
        "::1",
        "version v1.2.3.4",
        "1.2.3.4.5",
        "std::vector and 12:30:00",
        "192.168.0.0/8",
        "172.16.0.0/8",
    ],
)
def test_special_addresses_and_wide_typos_are_dropped(text: str) -> None:
    """The same everywhere, or no network anyone wrote."""
    assert cidrs(text) == []


@pytest.mark.parametrize(
    "text",
    ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "172.0.0.0/8", "2001:d00::/24"],
)
def test_whole_private_ranges_and_wide_networks_are_only_listed(text: str) -> None:
    """Mentioned, what a bogon or firewall list holds is found but links nothing."""
    assert [one.role for one in network_names("acl.yaml", f"allow: {text}\n")] == [
        "lists"
    ]


def test_a_declared_network_is_kept_however_wide() -> None:
    """A cloud network declared as a whole private range is still owned."""
    tf = 'resource "azurerm_virtual_network" "core" {\n  cidr = "10.0.0.0/8"\n}\n'
    assert [one.role for one in network_names("net.tf", tf)] == ["declares"]


def test_a_range_inside_a_private_aggregate_is_mentioned() -> None:
    """Only the aggregate itself is listed."""
    names = network_names("a.yaml", "10.20.0.0/16 and 192.168.200.1/24")
    assert [(one.cidr, one.role) for one in names] == [
        ("10.20.0.0/16", "mentions"),
        ("192.168.200.0/24", "mentions"),
    ]


def test_a_cidr_block_key_declares_and_the_rest_is_mentioned() -> None:
    """In data, the key decides; nothing else declares."""
    roles = {one.cidr: one.role for one in network_names("live/vpc.yaml", DATA)}
    assert roles["203.0.113.0/25"] == "declares"
    assert {role for cidr, role in roles.items() if cidr != "203.0.113.0/25"} == {
        "mentions"
    }


def test_a_terraform_subnet_declares_and_a_security_group_mentions() -> None:
    """The resource type decides in Terraform."""
    assert network_names("net/main.tf", TERRAFORM) == [
        NetworkName("192.0.2.0/24", "net/main.tf", "declares"),
        NetworkName("198.51.100.0/24", "net/main.tf", "mentions"),
    ]


def test_a_document_only_mentions() -> None:
    """Even a cidr_block written in prose."""
    names = network_names("docs/network.md", "cidr_block: 192.0.2.0/24\n")
    assert [one.role for one in names] == ["mentions"]


def test_files_read_for_networks() -> None:
    """Data, Terraform and documents, by extension."""
    assert all(
        is_network_file(one)
        for one in ("data/node.yaml", "a.yml", "live/terragrunt.hcl", "main.tf")
    )
    assert is_network_file("docs/Network.MD")
    assert not is_network_file("src/app.py")


def test_a_fixture_holds_no_network() -> None:
    """A test tree naming a real range would otherwise link to its owner."""
    rows = [
        NetworkName("192.0.2.0/24", "tests/fixtures/net.yaml", "mentions"),
        NetworkName("192.0.2.0/24", "data/net.yaml", "mentions"),
        NetworkName("192.0.2.0/24", "data/net.yaml", "mentions"),
    ]
    assert unique_network_names(rows) == [
        NetworkName("192.0.2.0/24", "data/net.yaml", "mentions")
    ]

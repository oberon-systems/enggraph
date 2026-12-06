"""Networks and addresses a project declares, mentions or lists.

A Terraform subnet or VPC, and a `cidr_block` key in data, declares its
network; any other address or network in data, Terraform or a document is
mentioned, or listed when it is too wide for anyone to own. The MCP server
links each declared or mentioned row to the narrowest network of another
project holding it; a listed row is only found, never linked.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

from enggraph.indexer import projectlinks

DECLARES = "declares"
MENTIONS = "mentions"
LISTS = "lists"
MAX_PER_FILE = 500
DATA_EXTENSIONS = (".yaml", ".yml", ".hcl")
NETWORK_EXTENSIONS = (
    *DATA_EXTENSIONS,
    *projectlinks.TERRAFORM_EXTENSIONS,
    *projectlinks.PROSE_EXTENSIONS,
)
IPV4 = re.compile(
    r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})"
    r"(?:/(\d{1,2})(?!\d)|[ \t]+(255\.\d{1,3}\.\d{1,3}\.\d{1,3}))?(?!\w|\.\d)"
)
IPV6 = re.compile(r"(?<![\w:])([0-9A-Fa-f:]{2,39})(?:/(\d{1,3}))?(?![\w:])")
DECLARING_KEY = re.compile(
    r"""^\s*-?\s*["']?(?:cidr_block|ip_cidr_range)["']?\s*[:=]""", re.M
)
NETWORK_RESOURCES = frozenset(
    {
        "aws_subnet",
        "aws_vpc",
        "aws_vpc_ipv4_cidr_block_association",
        "azurerm_subnet",
        "azurerm_virtual_network",
        "digitalocean_vpc",
        "google_compute_subnetwork",
        "hcloud_network",
        "hcloud_network_subnet",
        "openstack_networking_subnet_v2",
        "yandex_vpc_subnet",
    }
)
# Whole private and special ranges are what bogon and firewall lists hold;
# mentioned, they are listed: linked, they would tie every project to another.
AGGREGATES = frozenset(
    ipaddress.ip_network(one)
    for one in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
        "2000::/3",
    )
)
SHORTEST_DECLARED = {4: 8, 6: 16}
SHORTEST_MENTIONED = {4: 12, 6: 32}
# Wider than this, host bits mean a typo: 192.168.0.0/8 is no network anyone has.
STRICT_WIDER_THAN = {4: 16, 6: 48}


@dataclass(frozen=True)
class NetworkName:
    """A network or an address, the file holding it and what the file does."""

    cidr: str
    source_id: str
    role: str


Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def is_network_file(rel_path: str) -> bool:
    """Report whether a file is read for the networks it holds."""
    return rel_path.lower().endswith(NETWORK_EXTENSIONS)


def _kept(network: Network) -> bool:
    return network.prefixlen > 0 and not (
        network.is_loopback
        or network.is_link_local
        or network.is_multicast
        or network.is_unspecified
        or network.is_reserved
    )


def _network(address: str, prefix: str) -> Network | None:
    try:
        network = ipaddress.ip_network(
            f"{address}/{prefix}" if prefix else address, strict=False
        )
    except ValueError:
        return None
    if network.prefixlen < STRICT_WIDER_THAN[
        network.version
    ] and network.network_address != ipaddress.ip_address(address):
        return None
    return network if _kept(network) else None


def networks_in(text: str) -> list[Network]:
    """Return every network and address a text holds, in order, each once."""
    found: list[Network] = []
    for match in IPV4.finditer(text):
        address, prefix, mask = match.groups()
        network = _network(address, prefix or mask or "")
        if network is None and mask:
            network = _network(address, "")
        if network is not None:
            found.append(network)
    for match in IPV6.finditer(text):
        address, prefix = match.groups()
        if "::" in address or address.count(":") == 7:
            network = _network(address, prefix or "")
            if network is not None:
                found.append(network)
    return list(dict.fromkeys(found))


def _declared(rel_path: str, content: str) -> set[Network]:
    if rel_path.endswith(projectlinks.TERRAFORM_EXTENSIONS):
        return {
            network
            for kind, body in projectlinks.resource_bodies(content)
            if kind in NETWORK_RESOURCES
            for network in networks_in(body)
        }
    if rel_path.lower().endswith(DATA_EXTENSIONS):
        return {
            network
            for line in content.splitlines()
            if DECLARING_KEY.match(line)
            for network in networks_in(line)
        }
    return set()


def _role(network: Network, declared: set[Network]) -> str:
    if network in declared and network.prefixlen >= SHORTEST_DECLARED[network.version]:
        return DECLARES
    if network in AGGREGATES or network.prefixlen < SHORTEST_MENTIONED[network.version]:
        return LISTS
    return MENTIONS


def network_names(rel_path: str, content: str) -> list[NetworkName]:
    """Return the networks a file declares, mentions and lists."""
    declared = _declared(rel_path, content)
    return [
        NetworkName(str(network), rel_path, _role(network, declared))
        for network in networks_in(content)[:MAX_PER_FILE]
    ]


def unique_network_names(names: list[NetworkName]) -> list[NetworkName]:
    """Return each row once, without what a fixture holds."""
    kept = {one for one in names if not projectlinks.is_fixture(one.source_id)}
    return sorted(kept, key=lambda one: (one.cidr, one.source_id, one.role))

"""Clustering of a graph rebuilt from the database, with no database."""

from __future__ import annotations

import networkx as nx

from enggraph.core.graphs import (
    cluster,
    cluster_by_file,
    cluster_held,
    communities_of,
    community_labels,
    skeleton,
    split,
)


def clique(graph: nx.Graph, names: list[str]) -> None:
    """Join every pair of these nodes."""
    for index, one in enumerate(names):
        for other in names[index + 1 :]:
            graph.add_edge(one, other)


def bridged() -> nx.Graph:
    """Two cliques of four joined by one edge, and a node with no edge."""
    graph = nx.Graph()
    clique(graph, ["a1", "a2", "a3", "a4"])
    clique(graph, ["b1", "b2", "b3", "b4"])
    graph.add_edge("a1", "b1")
    graph.add_node("z")
    return graph


def test_an_empty_graph_has_no_community() -> None:
    """Nothing to cluster is no community at all."""
    assert cluster(nx.Graph()) == {}


def test_nodes_with_no_edge_are_communities_of_one() -> None:
    """Isolates are numbered in name order."""
    graph = nx.Graph()
    graph.add_nodes_from(["b", "a"])
    assert cluster(graph) == {0: ["a"], 1: ["b"]}


def test_cliques_are_communities_numbered_from_the_largest() -> None:
    """Equal sizes fall back to the first member; isolates come last."""
    assert cluster(bridged()) == {
        0: ["a1", "a2", "a3", "a4"],
        1: ["b1", "b2", "b3", "b4"],
        2: ["z"],
    }


def test_the_same_graph_clusters_the_same_way() -> None:
    """The fixed seed keeps a community from moving between runs."""
    assert cluster(bridged()) == cluster(bridged())


def test_an_oversized_community_is_split_on_its_subgraph() -> None:
    """Cliques part on the second pass, members with no edge one each."""
    graph = bridged()
    members = ["a1", "a2", "a3", "a4", "b1", "b2", "b3", "b4"]
    assert sorted(split(graph, members)) == [
        ["a1", "a2", "a3", "a4"],
        ["b1", "b2", "b3", "b4"],
    ]
    assert split(graph, ["z", "a2"]) == [["a2"], ["z"]]


def test_communities_are_read_back_and_named_after_their_hub() -> None:
    """A community of one gets no label."""
    graph = bridged()
    for community_id, members in cluster(graph).items():
        for one in members:
            graph.nodes[one]["community"] = community_id
            graph.nodes[one]["label"] = one.upper()
    grouped = communities_of(graph)
    assert sorted(grouped) == [0, 1, 2]
    assert community_labels(graph, grouped) == {0: "A1", 1: "B1"}


def test_a_leaf_is_held_out_of_the_graph_with_the_node_it_hangs_off() -> None:
    """Two nodes joined only to each other stay: neither hangs off the other."""
    edges = [("f", "k1"), ("f", "k2"), ("f", "g"), ("g", "h"), ("x", "y")]
    graph, held = skeleton(["f", "g", "h", "k1", "k2", "x", "y", "z"], edges)
    assert held == {"k1": "f", "k2": "f", "h": "g"}
    assert sorted(graph.nodes) == ["f", "g", "x", "y", "z"]
    assert sorted(graph.edges) == [("f", "g"), ("x", "y")]


def test_a_leaf_lands_in_the_community_of_the_node_it_hangs_off() -> None:
    """A data file's keys are clustered with it without being clustered over."""
    whole = bridged()
    for anchor in ("a1", "a2", "b1"):
        for index in range(3):
            whole.add_edge(anchor, f"{anchor}-key{index}")
    graph, held = skeleton(list(whole.nodes), list(whole.edges))
    grouped = cluster_held(graph, held)
    where = {node: at for at, members in grouped.items() for node in members}
    assert len(held) == 9
    assert all(where[leaf] == where[anchor] for leaf, anchor in held.items())
    assert sorted(where) == sorted(whole.nodes)
    assert [len(members) for members in grouped.values()] == [10, 7, 1]


def test_a_large_graph_is_clustered_by_its_files() -> None:
    """Every symbol lands with its file, and files that call each other group."""
    nodes: list[tuple[str, str | None]] = [("ext::requests", None)]
    edges = []
    for side in ("a", "b"):
        for index in range(1, 5):
            path = f"{side}{index}.cc"
            nodes += [(path, path), (f"{path}::f@L1", path), (f"{path}::g@L9", path)]
            edges.append((path, f"{path}::f@L1"))
            edges.append((f"{path}::f@L1", f"{path}::g@L9"))
        for one in range(1, 5):
            for other in range(one + 1, 5):
                edges.append((f"{side}{one}.cc::f@L1", f"{side}{other}.cc::g@L9"))
    edges += [("a1.cc::f@L1", "b1.cc::f@L1"), ("a2.cc::g@L9", "ext::requests")]
    grouped = cluster_by_file(nodes, edges)
    where = {node: at for at, members in grouped.items() for node in members}
    assert sorted(where) == sorted(node for node, _ in nodes)
    assert all(where[node] == where[path] for node, path in nodes if path)
    assert where["ext::requests"] == where["a2.cc"]
    assert where["a1.cc"] == where["a4.cc"] != where["b1.cc"] == where["b4.cc"]

"""The parser contract every language implementation follows."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, NamedTuple

from tree_sitter import Language, Node, Parser, Query, QueryCursor


def node_text(node: Node) -> str:
    """Return the decoded source text of a node."""
    return (node.text or b"").decode("utf-8", "replace")


def qualified(entity_type: str, name: str) -> str:
    """Name an entity by its kind and its declared name."""
    return f"{entity_type}.{name}"


def strip_literal(value: str) -> str:
    """Strip the quoting a grammar keeps around string literals."""
    return value.strip().strip("'\"`")


# What a code reference names: a module, a module that may be the name a
# `from` import takes, a called name, a base class, the type a Go method
# declared in another file of its package belongs to, the qualified name a PHP
# symbol declares, a constant or field a scope reads, the handler of an HTTP
# route, a router another one mounts.
IMPORTS = "imports"
IMPORTS_NAME = "imports_name"
CALLS = "calls"
INHERITS = "inherits"
RECEIVER = "receiver"
DECLARES = "declares"
READS = "reads"
HANDLED_BY = "handled_by"
MOUNTS = "mounts"


class CodeSymbol(NamedTuple):
    """A function, method, class, constant or field a file declares.

    `detail` is what the node's metadata carries besides, as a route's method.
    """

    key: str
    label: str
    kind: str
    line: int
    parent: str
    detail: tuple[tuple[str, str | bool], ...] = ()


class SymbolForTests(CodeSymbol):
    """A symbol compiled for tests only: a test, or a helper of one."""

    __slots__ = ()


class CodeReference(NamedTuple):
    """An import, call or base named inside a symbol, or the file for `""`."""

    scope: str
    kind: str
    name: str
    receiver: str
    line: int


class KeyValue(NamedTuple):
    """What a key holds: a summary of its value and the words of it by lines.

    `name` is what the key's entity is named by. Each piece is its first and
    last line, from one, and the text its words are taken from.
    """

    name: str
    summary: str
    pieces: tuple[tuple[int, int, str], ...]


def symbol_key(label: str, line: int) -> str:
    """Name a symbol inside its file the way the upstream extractor did."""
    return f"{label}@L{line}"


class CodeParser:
    """Base class for language specific AST parsers.

    Subclasses supply two tree-sitter queries and the capture names carry the
    meaning. In ENTITY_QUERY a capture name is the node type to store
    ("function", "class", "method"); in RELATION_QUERY it is the edge type
    ("calls", "inherits", "imports"). Both queries are optional, so a grammar
    that only yields entities needs nothing else.

    FAMILY groups the languages whose files may refer to each other's symbols,
    which keeps a call in a `.ts` file from resolving to a Rust function that
    happens to share a name.
    """

    ENTITY_QUERY: str = ""
    RELATION_QUERY: str = ""
    FAMILY: str = ""
    # The chunk kind the words of a value are stored under.
    VALUE_KIND: str = "value"
    # Node types that can own a call, for attributing a call site to its
    # caller. Empty means the grammar takes no part in cross-file linking.
    SCOPE_TYPES: frozenset[str] = frozenset()

    def __init__(self, language: Any) -> None:  # noqa: ANN401
        """Compile the queries against the given tree-sitter language."""
        self.language = Language(language)
        self.parser = Parser(self.language)
        self.entity_query = self._compile(self.ENTITY_QUERY)
        self.relation_query = self._compile(self.RELATION_QUERY)

    def _compile(self, source: str) -> Query | None:
        """Compile a query, or return None when the subclass declared none."""
        return Query(self.language, source) if source.strip() else None

    def parse(self, content: str) -> Node:
        """Return the root node of the parsed content."""
        return self.parser.parse(content.encode("utf-8")).root_node

    def capture_nodes(self, query: Query, root: Node) -> dict[str, list[Node]]:
        """Run a query and return its captures by name, each in source order."""
        # Tree-sitter hands each list over in the order of node addresses.
        return {
            name: sorted(nodes, key=lambda node: (node.start_byte, -node.end_byte))
            for name, nodes in QueryCursor(query).captures(root).items()
        }

    def capture_texts(self, query: Query, root: Node) -> Iterator[tuple[str, str]]:
        """Yield (capture name, captured text) pairs for a query."""
        for capture_name, nodes in self.capture_nodes(query, root).items():
            for node in nodes:
                yield capture_name, node_text(node)

    def get_entities(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return the deduplicated entities declared in content.

        rel_path is unused by most grammars; the Ansible parser needs it to
        tell a task file from a handler file.
        """
        if self.entity_query is None:
            return []
        return unique_pairs(
            (name.strip(), kind)
            for kind, name in self.capture_texts(self.entity_query, self.parse(content))
        )

    def get_relations(self, content: str, rel_path: str) -> list[dict[str, str]]:
        """Return the deduplicated relations found in content.

        Each relation carries the scope its target is resolved in: "file" for
        something the tree holds, "symbol" for a name another file declares.
        """
        if self.relation_query is None:
            return []
        pairs: list[tuple[str, str]] = []
        for kind, text in self.capture_texts(self.relation_query, self.parse(content)):
            target = strip_literal(text) if kind == "imports" else text.strip()
            pairs.append((target, kind))
        return [
            {
                "target": entry["name"],
                "type": entry["type"],
                "scope": "file" if entry["type"] == "imports" else "symbol",
            }
            for entry in unique_pairs(iter(pairs))
        ]

    def get_values(self, content: str, rel_path: str) -> list[KeyValue]:
        """Return what the keys among the entities hold; most formats hold none."""
        return []

    def extract_code(
        self, content: str
    ) -> tuple[list[CodeSymbol], list[CodeReference]]:
        """Return the symbols of a file and what they refer to, unresolved.

        Only a language the code extractor reads implements it; `parent` and
        `scope` are symbol keys, empty for the file itself.
        """
        raise NotImplementedError(f"{type(self).__name__} extracts no code")

    def get_call_sites(self, content: str) -> list[tuple[str, str, list[int]]]:
        """Return each call as its name, its receiver and its scope lines.

        The receiver is the text before the dot, empty for a bare call. Scope
        lines are the 1-based start lines of the enclosing scopes, innermost
        first, so the caller is the first of them some node of the graph
        starts on.
        """
        if self.relation_query is None or not self.SCOPE_TYPES:
            return []
        captures = self.capture_nodes(self.relation_query, self.parse(content))
        sites: list[tuple[str, str, list[int]]] = []
        for node in captures.get("calls", []):
            name = node_text(node).strip()
            if not name:
                continue
            receiver = ""
            if node.parent is not None:
                target = node.parent.child_by_field_name("object")
                if target is not None and target != node:
                    receiver = node_text(target).strip()
            lines: list[int] = []
            parent = node.parent
            while parent is not None:
                if parent.type in self.SCOPE_TYPES:
                    lines.append(parent.start_point[0] + 1)
                parent = parent.parent
            sites.append((name, receiver, lines))
        return sites


class TextParser(CodeParser):
    """Base class for a format no published grammar reads.

    Such a format is read line by line in Python: subclasses override
    get_entities and get_relations, and nothing is compiled.
    """

    def __init__(self) -> None:
        """Leave both queries empty: there is no language to compile them for."""
        self.entity_query = None
        self.relation_query = None


def node_lines(node: Node) -> tuple[int, int]:
    """Return the first and the last line of a node, counted from one."""
    row, column = node.end_point
    last = row if column > 0 or row == node.start_point[0] else row - 1
    return node.start_point[0] + 1, last + 1


def spanned(name: str, kind: str, node: Node) -> dict[str, str]:
    """Name an entity with the lines it spans, which is what a model reads of it."""
    first, last = node_lines(node)
    return {"name": name, "type": kind, "line": str(first), "end_line": str(last)}


def unique_entities(entities: Iterator[dict[str, str]]) -> list[dict[str, str]]:
    """Drop blank and repeated entities, keeping the first of each name and type."""
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, str]] = []
    for entity in entities:
        key = (entity["name"], entity["type"])
        if not entity["name"] or key in seen:
            continue
        seen.add(key)
        result.append(entity)
    return result


def unique_pairs(pairs: Iterator[tuple[str, str]]) -> list[dict[str, str]]:
    """Turn (name, kind) pairs into name/type dicts, dropping blanks and dupes."""
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, str]] = []
    for name, kind in pairs:
        if not name or (name, kind) in seen:
            continue
        seen.add((name, kind))
        result.append({"name": name, "type": kind})
    return result

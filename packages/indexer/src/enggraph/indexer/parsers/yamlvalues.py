"""Read what a top-level YAML key holds, from the tree-sitter tree.

A key node keeps a short summary of its value, and the words of the value
by runs of lines, so a value is found by search and its lines are read from
the tree. A value that looks like a secret reaches neither.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator

from tree_sitter import Node

from enggraph.indexer.parsers.base import KeyValue, node_text, strip_literal

SCALAR_CHARS = 120
ITEM_CHARS = 40
SUMMARY_KEYS = 8
SUMMARY_ITEMS = 5
PIECE_LINES = 40
KEY_WORDS_LIMIT = 64 * 1024
FILE_WORDS_LIMIT = 512 * 1024
HIDDEN = "value not shown: it reads as a secret"
EMPTY = "empty"

PAIRS = frozenset({"block_mapping_pair", "flow_pair"})
MAPPINGS = frozenset({"block_mapping", "flow_mapping"})
SEQUENCES = frozenset({"block_sequence", "flow_sequence"})
SCALARS = frozenset({"plain_scalar", "double_quote_scalar", "single_quote_scalar"})
WRAPPERS = frozenset({"block_node", "flow_node"})
NAMING_KEYS = ("name", "id")

SECRET_PARTS = frozenset(
    {
        "credential",
        "credentials",
        "pass",
        "passphrase",
        "passwd",
        "password",
        "passwords",
        "pwd",
        "secret",
        "secrets",
        "token",
        "tokens",
        "apikey",
        "privkey",
    }
)
SECRET_PAIRS = frozenset({("api", "key"), ("access", "key"), ("private", "key")})
SECRET_PREFIXES = ("ENC[", "-----BEGIN", "$ANSIBLE_VAULT")
SECRET_TAGS = ("vault", "secret")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
NAME_SEPARATORS = re.compile(r"[^a-z0-9]+")
WHITESPACE = re.compile(r"\s")
# A random token: long, unbroken, mixing cases and digits, close to uniform.
ENTROPY_LENGTH = 32
ENTROPY_BITS = 4.0


def is_secret_key(name: str) -> bool:
    """Say whether a key's name says its value is a secret."""
    spaced = CAMEL_BOUNDARY.sub(" ", strip_literal(name)).lower()
    parts = [part for part in NAME_SEPARATORS.split(spaced) if part]
    if any(part in SECRET_PARTS for part in parts):
        return True
    return any(pair in SECRET_PAIRS for pair in zip(parts, parts[1:], strict=False))


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(
        count / len(text) * math.log2(count / len(text)) for count in counts.values()
    )


def is_secret_text(text: str) -> bool:
    """Say whether a value reads as a secret whatever its key is called."""
    stripped = text.strip()
    if stripped.startswith(SECRET_PREFIXES):
        return True
    return (
        len(stripped) >= ENTROPY_LENGTH
        and not WHITESPACE.search(stripped)
        and any(char.isupper() for char in stripped)
        and any(char.islower() for char in stripped)
        and any(char.isdigit() for char in stripped)
        and _entropy(stripped) >= ENTROPY_BITS
    )


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _unwrap(node: Node | None) -> tuple[Node | None, bool]:
    """Return the content of a value node and whether a tag hides it."""
    hidden = False
    while node is not None and node.type in WRAPPERS:
        inner: Node | None = None
        for child in node.named_children:
            if child.type == "tag":
                hidden = hidden or any(tag in node_text(child) for tag in SECRET_TAGS)
            elif child.type not in ("anchor", "comment"):
                inner = child
        node = inner
    return node, hidden


def _scalar(node: Node) -> str:
    text = node_text(node)
    return text.strip() if node.type == "plain_scalar" else strip_literal(text)


def _block_lines(node: Node) -> list[str]:
    return [line.strip() for line in node_text(node).splitlines()[1:] if line.strip()]


def _pair_key(pair: Node) -> str:
    key = pair.child_by_field_name("key")
    return "" if key is None else _scalar_or_text(key)


def _scalar_or_text(node: Node) -> str:
    body, _ = _unwrap(node)
    if body is not None and body.type in SCALARS:
        return _scalar(body)
    return node_text(node).strip()


def _pairs(mapping: Node) -> list[Node]:
    return [child for child in mapping.named_children if child.type in PAIRS]


def _items(sequence: Node) -> list[Node]:
    if sequence.type == "flow_sequence":
        return [child for child in sequence.named_children if child.type != "comment"]
    return [
        child.named_children[0]
        for child in sequence.named_children
        if child.type == "block_sequence_item" and child.named_children
    ]


def _label(item: Node) -> str:
    """Name a list item: a scalar by itself, a mapping by its name or id."""
    body, hidden = _unwrap(item)
    if body is None or hidden:
        return ""
    if body.type in SCALARS:
        text = _scalar(body)
        return "" if is_secret_text(text) else _clip(text, ITEM_CHARS)
    if body.type == "alias":
        return node_text(body)
    if body.type in MAPPINGS:
        pairs = {_pair_key(pair): pair for pair in _pairs(body)}
        for key in (*NAMING_KEYS, *pairs):
            if key in pairs and not is_secret_key(key):
                label = _label(pairs[key].child_by_field_name("value"))
                if label and label not in ("list", "mapping"):
                    return label
        return _clip(next(iter(pairs), ""), ITEM_CHARS)
    return "list" if body.type in SEQUENCES else ""


def summarize_value(key: str, value: Node | None) -> str:
    """Say what a key holds in one short line."""
    body, hidden = _unwrap(value)
    if hidden or is_secret_key(key):
        return HIDDEN
    if body is None:
        return EMPTY
    if body.type in SCALARS:
        text = _scalar(body)
        return HIDDEN if is_secret_text(text) else _clip(text, SCALAR_CHARS)
    if body.type == "block_scalar":
        lines = _block_lines(body)
        if not lines:
            return EMPTY
        if is_secret_text("\n".join(lines)):
            return HIDDEN
        return _clip(f"text, {len(lines)} lines: {lines[0]}", SCALAR_CHARS)
    if body.type == "alias":
        return f"alias of {node_text(body).lstrip('*')}"
    if body.type in MAPPINGS:
        keys = [_clip(_pair_key(pair), ITEM_CHARS) for pair in _pairs(body)]
        return _listing(f"mapping of {len(keys)} keys", keys[:SUMMARY_KEYS], len(keys))
    if body.type in SEQUENCES:
        items = _items(body)
        labels = [label for label in map(_label, items[:SUMMARY_ITEMS]) if label]
        return _listing(f"list of {len(items)}", labels, len(items))
    return ""


def _listing(head: str, names: list[str], total: int) -> str:
    if not names:
        return head
    more = ", ..." if total > len(names) else ""
    return f"{head}: {', '.join(names)}{more}"


def value_words(node: Node) -> Iterator[str]:
    """Yield the keys, scalars and comments under a node, secrets left out."""
    if node.type in PAIRS:
        key = node.child_by_field_name("key")
        name = "" if key is None else _scalar_or_text(key)
        yield name
        value = node.child_by_field_name("value")
        if value is not None and not is_secret_key(name):
            yield from value_words(value)
        return
    if node.type in WRAPPERS and _unwrap(node)[1]:
        return
    if node.type in SCALARS or node.type == "block_scalar":
        text = _scalar(node) if node.type in SCALARS else node_text(node)
        if not is_secret_text(text):
            yield text
        return
    if node.type == "comment":
        yield node_text(node).lstrip("#")
        return
    if node.type in ("alias", "anchor"):
        yield node_text(node)[1:]
        return
    for child in node.named_children:
        yield from value_words(child)


def _first_line(node: Node) -> int:
    return node.start_point[0] + 1


def _last_line(node: Node) -> int:
    row, column = node.end_point
    return row if column == 0 and row > node.start_point[0] else row + 1


def _container(node: Node) -> Node | None:
    """Return the mapping or list a pair, an item or a value holds, if any."""
    if node.type in PAIRS:
        value = node.child_by_field_name("value")
        return None if value is None else _container(value)
    body, hidden = _unwrap(node)
    if hidden or body is None:
        return None
    return body if body.type in MAPPINGS | SEQUENCES else None


def _piece(nodes: list[Node], path: list[str]) -> tuple[int, int, str]:
    words = [*path, *(word for node in nodes for word in value_words(node))]
    return _first_line(nodes[0]), _last_line(nodes[-1]), " ".join(words)


def value_pieces(node: Node, path: list[str]) -> Iterator[tuple[int, int, str]]:
    """Yield the runs of lines of a node, each with its words.

    A run holds whole children of the node up to PIECE_LINES lines; a larger
    child is split the same way, its key carried into the words of its runs.
    """
    body = _container(node)
    if body is None or _last_line(node) - _first_line(node) < PIECE_LINES:
        yield _piece([node], path)
        return
    if node.type in PAIRS:
        if is_secret_key(_pair_key(node)):
            yield _piece([node], path)
            return
        path = [*path, _pair_key(node)]
    run: list[Node] = []
    for child in body.named_children:
        if child.type == "block_sequence_item" and child.named_children:
            child = child.named_children[0]
        too_long = _last_line(child) - _first_line(child) >= PIECE_LINES
        if too_long and _container(child) is not None:
            if run:
                yield _piece(run, path)
                run = []
            yield from value_pieces(child, path)
            continue
        if run and _last_line(child) - _first_line(run[0]) >= PIECE_LINES:
            yield _piece(run, path)
            run = []
        run.append(child)
    if run:
        yield _piece(run, path)


def top_level_pairs(root: Node) -> Iterator[Node]:
    """Yield the pairs of every document's top-level block mapping."""
    for document in root.named_children:
        if document.type != "document":
            continue
        for block in document.named_children:
            if block.type != "block_node":
                continue
            for mapping in block.named_children:
                if mapping.type != "block_mapping":
                    continue
                yield from (
                    pair
                    for pair in mapping.named_children
                    if pair.type == "block_mapping_pair"
                    and pair.child_by_field_name("key") is not None
                )


def key_values(root: Node, unquote: bool = False) -> list[KeyValue]:
    """Return what every top-level key holds, one entry per key name.

    A key named again in a later document adds its runs to the first one's.
    """
    found: dict[str, KeyValue] = {}
    spent = 0
    for pair in top_level_pairs(root):
        key = pair.child_by_field_name("key")
        name = node_text(key).strip() if key is not None else ""
        if unquote:
            name = strip_literal(name)
        if not name:
            continue
        summary = summarize_value(name, pair.child_by_field_name("value"))
        pieces: list[tuple[int, int, str]] = []
        own = 0
        if spent < FILE_WORDS_LIMIT:
            for piece in value_pieces(pair, []):
                own += len(piece[2])
                if own > KEY_WORDS_LIMIT:
                    break
                pieces.append(piece)
            spent += own
        earlier = found.get(name)
        if earlier is None:
            found[name] = KeyValue(name, summary, tuple(pieces))
        else:
            found[name] = earlier._replace(pieces=earlier.pieces + tuple(pieces))
    return list(found.values())

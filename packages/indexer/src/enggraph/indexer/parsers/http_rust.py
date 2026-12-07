"""The HTTP routes of a Rust file: axum, actix-web and rocket.

A builder chain rooted at a router constructor is one router, named by the
binding or the function it ends in. A function under a route attribute is a
router of that one route, so mounting it is a mount like any other.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple

from tree_sitter import Node

from enggraph.indexer.parsers.base import node_text, strip_literal, symbol_key
from enggraph.indexer.parsers.http import (
    CALL_MARK,
    HTTP_VERBS,
    KEY_MARK,
    WHOLE_FILE,
    HttpSites,
    MountSite,
    Router,
    RouteSite,
)

Split = Callable[[Node, int], tuple[str, str]]

# A constructor, by the last segment of its path and its name: whether it
# makes a whole application, and whether its first argument is a prefix.
RUST_ROUTERS = {
    ("Router", "new"): (False, False),
    ("App", "new"): (True, False),
    ("web", "scope"): (False, True),
    ("Scope", "new"): (False, True),
    ("web", "resource"): (False, True),
    ("Resource", "new"): (False, True),
    ("rocket", "build"): (True, False),
    ("rocket", "custom"): (True, False),
}
RUST_VERBS = {verb: verb.upper() for verb in HTTP_VERBS} | {
    "any": "ANY",
    "route": "ANY",
}
RUST_MOUNTS = frozenset({"nest", "nest_service", "merge", "service", "mount"})
RUST_CHAIN = frozenset({"route", "route_service", "to"}) | RUST_MOUNTS
RUST_SERVE = frozenset({"serve"})
RUST_WRAPPERS = frozenset({"await_expression", "try_expression"})
SPACES = re.compile(r"\s+")
MAX_ANONYMOUS = 80


class RustScope(NamedTuple):
    """The function a node is in, and the module depth it sits at."""

    key: str
    name: str
    span: tuple[int, int]
    depth: int


def rust_line(node: Node) -> int:
    """Return the line a node starts on."""
    return node.start_point[0] + 1


def rust_text(node: Node | None) -> str:
    """Return a node's text, stripped."""
    return node_text(node).strip() if node is not None else ""


def rust_string(node: Node | None) -> str | None:
    """Return a string literal's text; None for anything else."""
    if node is None or node.type != "string_literal":
        return None
    return strip_literal(node_text(node))


def rust_arguments(call: Node) -> list[Node]:
    """Return the arguments a call is given."""
    arguments = call.child_by_field_name("arguments")
    return [
        one
        for one in (arguments.named_children if arguments is not None else [])
        if one.type not in ("line_comment", "block_comment")
    ]


def rust_field(call: Node) -> tuple[str, Node | None]:
    """Split a method call `value.field(...)` into the field and the value."""
    function = call.child_by_field_name("function")
    if function is None or function.type != "field_expression":
        return "", None
    field = function.child_by_field_name("field")
    return rust_text(field), function.child_by_field_name("value")


def rust_path(node: Node | None) -> tuple[str, str]:
    """Return the last path segment and the name of `a::b::name`."""
    if node is None:
        return "", ""
    if node.type == "identifier":
        return "", rust_text(node)
    if node.type == "scoped_identifier":
        path = node.child_by_field_name("path")
        last = rust_text(path).rpartition("::")[2] if path is not None else ""
        return last, rust_text(node.child_by_field_name("name"))
    return "", ""


class RustRoutes:
    """Walks one Rust file for its routers, routes and mounts."""

    def __init__(self, sites: HttpSites, split: Split) -> None:
        """Gather into `sites`, splitting paths the way the extractor does."""
        self.sites = sites
        self.split = split
        self.made: dict[int, Router] = {}

    def walk(self, root: Node) -> None:
        """Note every router, route and mount of the file."""
        stack: list[tuple[Node, RustScope]] = [(root, RustScope("", "", WHOLE_FILE, 0))]
        while stack:
            node, scope = stack.pop()
            if node.type == "function_item":
                scope = self.function(node, scope)
            elif node.type == "mod_item":
                scope = scope._replace(depth=scope.depth + 1)
            elif node.type == "call_expression":
                self.call(node, scope)
            stack.extend((child, scope) for child in reversed(node.named_children))

    def function(self, node: Node, scope: RustScope) -> RustScope:
        """Open a function's scope and note the route its attributes declare."""
        name = rust_text(node.child_by_field_name("name"))
        owner = node.parent.parent if node.parent is not None else None
        method = owner is not None and owner.type in ("impl_item", "trait_item")
        label = f".{name}()" if method else f"{name}()"
        key = symbol_key(label, rust_line(node))
        if not method:
            self.attributed(node, name)
        return RustScope(key, name, (node.start_byte, node.end_byte), scope.depth)

    def attributed(self, node: Node, name: str) -> None:
        """Note `#[get("/p")]` or `#[route("/p", method = "GET")]` on a function."""
        sibling = node.prev_named_sibling
        while sibling is not None and sibling.type in (
            "attribute_item",
            "line_comment",
            "block_comment",
        ):
            attribute = sibling.named_children[0] if sibling.named_children else None
            sibling = sibling.prev_named_sibling
            if attribute is None or attribute.type != "attribute":
                continue
            verb = rust_text(attribute.named_children[0]).rpartition("::")[2]
            tokens = attribute.child_by_field_name("arguments")
            if verb not in RUST_VERBS or tokens is None:
                continue
            given = tokens.named_children
            path = rust_string(given[0]) if given else None
            if path is None or not path.startswith("/"):
                continue
            methods = (
                tuple(
                    text.upper()
                    for before, one in zip(given, given[1:], strict=False)
                    if rust_text(before) == "method"
                    and (text := rust_string(one) or "")
                )
                if verb == "route"
                else (RUST_VERBS[verb],)
            ) or ("ANY",)
            router = Router(name, rust_line(node), "", False)
            self.sites.routers.append(router)
            self.sites.routes.append(
                RouteSite(
                    f"{KEY_MARK}{router.key}", methods, path, attribute, name, "", False
                )
            )
            return

    def router(self, root: Node, scope: RustScope) -> Router | None:
        """Return the router a constructor call makes, naming it once."""
        if root.start_byte in self.made:
            return self.made[root.start_byte]
        last, name = rust_path(root.child_by_field_name("function"))
        made = RUST_ROUTERS.get((last, name))
        if made is None:
            return None
        app, prefixed = made
        given = rust_arguments(root)
        prefix = (rust_string(given[0]) or "") if prefixed and given else ""
        router = Router(
            self.chain_name(root, scope),
            rust_line(root),
            prefix,
            app,
            scope.key,
            scope.span if scope.key else WHOLE_FILE,
        )
        self.made[root.start_byte] = router
        self.sites.routers.append(router)
        return router

    def chain_name(self, root: Node, scope: RustScope) -> str:
        """Name a builder chain by its binding, the function it ends, or itself."""
        top = root
        while top.parent is not None:
            parent = top.parent
            if parent.type == "field_expression" and parent.parent is not None:
                if parent.parent.type != "call_expression":
                    break
                top = parent.parent
            elif parent.type in RUST_WRAPPERS:
                top = parent
            else:
                break
        parent = top.parent
        if parent is not None and parent.type == "let_declaration":
            pattern = parent.child_by_field_name("pattern")
            if pattern is not None and pattern.type == "identifier":
                return rust_text(pattern)
        if parent is not None and scope.name:
            tail = (
                parent.type == "block"
                and parent.named_children
                and parent.named_children[-1] == top
                and parent.parent is not None
                and parent.parent.type == "function_item"
            )
            if tail or parent.type == "return_expression":
                return scope.name
        return SPACES.sub(" ", rust_text(root))[:MAX_ANONYMOUS]

    def root(self, node: Node | None) -> Node | None:
        """Return the start of the builder chain a node is part of."""
        while node is not None:
            if node.type in RUST_WRAPPERS:
                node = node.named_children[0] if node.named_children else None
                continue
            if node.type != "call_expression":
                return node
            field, value = rust_field(node)
            if not field:
                return node
            node = value
        return None

    def receiver(self, node: Node | None, scope: RustScope) -> str:
        """Name the router a chain is rooted at: a constructor or a binding."""
        root = self.root(node)
        if root is None:
            return ""
        if root.type == "identifier":
            return rust_text(root)
        made = self.router(root, scope) if root.type == "call_expression" else None
        return f"{KEY_MARK}{made.key}" if made is not None else ""

    def call(self, call: Node, scope: RustScope) -> None:
        """Note what one call of a builder chain declares, or a server."""
        function = call.child_by_field_name("function")
        last, name = rust_path(function)
        if name in RUST_SERVE and last in ("axum", ""):
            given = rust_arguments(call)
            if len(given) == 2:
                self.served(given[1], call)
            return
        field, value = rust_field(call)
        if not field:
            self.router(call, scope)
            return
        if field == "into_make_service":
            self.served(value, call)
            return
        if field not in RUST_CHAIN:
            return
        owner = self.receiver(value, scope)
        if not owner:
            return
        given = rust_arguments(call)
        # A chain spans lines: each link is placed where its method is named.
        at = call.child_by_field_name("function")
        at = at.child_by_field_name("field") if at is not None else None
        at = at if at is not None else call
        if field == "route" and len(given) == 2:
            path = rust_string(given[0])
            if path is not None and path.startswith("/"):
                for method, handler in self.methods(given[1], scope):
                    self.sites.routes.append(
                        RouteSite(owner, (method,), path, at, *handler, False)
                    )
        elif field == "route" and len(given) == 1:
            for method, handler in self.methods(given[0], scope):
                self.sites.routes.append(
                    RouteSite(owner, (method,), "", at, *handler, False)
                )
        elif field == "to" and len(given) == 1:
            self.sites.routes.append(
                RouteSite(
                    owner, ("ANY",), "", at, *self.handler(given[0], scope), False
                )
            )
        elif field in ("nest", "nest_service", "mount") and len(given) == 2:
            prefix = rust_string(given[0])
            targets = self.targets(given[1], scope)
            if prefix is not None and targets:
                self.sites.mounts.append(MountSite(owner, targets, prefix, at))
        elif field in ("merge", "service") and len(given) == 1:
            targets = self.targets(given[0], scope)
            if targets:
                self.sites.mounts.append(MountSite(owner, targets, "", at))

    def methods(
        self, node: Node, scope: RustScope
    ) -> list[tuple[str, tuple[str, str]]]:
        """Return each method and handler of `get(h).post(h2)` or `web::get().to(h)`."""
        found: list[tuple[str, tuple[str, str]]] = []
        walked: Node | None = node
        handler: tuple[str, str] = ("", "")
        while walked is not None and walked.type == "call_expression":
            given = rust_arguments(walked)
            field, value = rust_field(walked)
            if field == "to":
                handler = self.handler(given[0] if given else None, scope)
                walked = value
                continue
            if field:
                if field in RUST_VERBS and given:
                    found.append((RUST_VERBS[field], self.handler(given[-1], scope)))
                walked = value
                continue
            _, name = rust_path(walked.child_by_field_name("function"))
            if name in RUST_VERBS:
                found.append(
                    (
                        RUST_VERBS[name],
                        self.handler(given[-1], scope) if given else handler,
                    )
                )
            break
        return found[::-1]

    def handler(self, node: Node | None, scope: RustScope) -> tuple[str, str]:
        """Return the function a handler argument names and the path it is under."""
        if node is None or node.type not in ("identifier", "scoped_identifier"):
            return "", ""
        return self.split(node, scope.depth)

    def targets(self, node: Node, scope: RustScope) -> tuple[str, ...]:
        """Name what a mount mounts: a router, a handler, a call, or `routes![..]`."""
        if node.type == "macro_invocation":
            tokens = next(
                (one for one in node.named_children if one.type == "token_tree"), None
            )
            return tuple(
                SPACES.sub("", one)
                for one in rust_text(tokens)[1:-1].split(",")
                if SPACES.sub("", one)
            )
        if node.type in ("identifier", "scoped_identifier"):
            name, path = self.split(node, scope.depth)
            return (f"{path}::{name}" if path else name,) if name else ()
        root = self.root(node)
        if root is not None and root.type == "call_expression":
            made = self.router(root, scope)
            if made is not None:
                return (f"{KEY_MARK}{made.key}",)
            function = root.child_by_field_name("function")
            if (
                root == node
                and function is not None
                and function.type
                in (
                    "identifier",
                    "scoped_identifier",
                )
            ):
                name, path = self.split(function, scope.depth)
                if name:
                    called = f"{path}::{name}" if path else name
                    return (f"{called}{CALL_MARK}",)
        return ()

    def served(self, node: Node | None, at: Node) -> None:
        """Note what a server is given: a router of the file, or its maker."""
        root = self.root(node)
        if root is None:
            return
        if root.type == "identifier":
            held = self.sites.router(rust_text(root), rust_line(at), at.start_byte)
            if held is not None:
                self.sites.served.add(held.key)
        elif root.type == "call_expression":
            _, name = rust_path(root.child_by_field_name("function"))
            if name:
                self.sites.served_calls.add(name)


def rust_http(root: Node, sites: HttpSites, split: Split) -> None:
    """Note every router, route and mount a Rust file declares."""
    RustRoutes(sites, split).walk(root)

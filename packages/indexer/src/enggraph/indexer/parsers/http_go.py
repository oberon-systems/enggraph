"""The HTTP routes of a Go file: net/http, chi, gorilla/mux, gin, echo, fiber.

A route counts only on a router the file knows: one it constructs, a group
or subrouter of one, or a parameter typed as one, so a client call such as
`http.Get(url)` is never a route.
"""

from __future__ import annotations

from typing import NamedTuple

from tree_sitter import Node

from enggraph.indexer.parsers.base import node_text, strip_literal, symbol_key
from enggraph.indexer.parsers.http import (
    CALL_MARK,
    KEY_MARK,
    WHOLE_FILE,
    HttpSites,
    MountSite,
    Router,
    RouteSite,
)

# Each constructor says whether it makes a whole application.
GO_ROUTERS = {
    ("chi", "NewRouter"): False,
    ("chi", "NewMux"): False,
    ("mux", "NewRouter"): False,
    ("http", "NewServeMux"): False,
    ("gin", "Default"): True,
    ("gin", "New"): True,
    ("echo", "New"): True,
    ("fiber", "New"): True,
}
GO_ROUTER_TYPES = frozenset(
    {
        ("chi", "Router"),
        ("chi", "Mux"),
        ("mux", "Router"),
        ("http", "ServeMux"),
        ("gin", "Engine"),
        ("gin", "RouterGroup"),
        ("gin", "IRouter"),
        ("gin", "IRoutes"),
        ("echo", "Echo"),
        ("echo", "Group"),
        ("fiber", "App"),
        ("fiber", "Router"),
    }
)
GO_VERBS = {
    **{
        name: name.upper()
        for name in ("Get", "Post", "Put", "Patch", "Delete", "Head", "Options")
    },
    **{
        name: name
        for name in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
    },
    "Any": "ANY",
    "All": "ANY",
}
GO_HANDLES = frozenset({"Handle", "HandleFunc"})
GO_METHODS = frozenset({"Method", "MethodFunc"})
# A server function and the position of the handler it is given.
GO_SERVERS = {"ListenAndServe": 1, "ListenAndServeTLS": 3, "Serve": 1, "ServeTLS": 1}
DEFAULT_MUX = "DefaultServeMux"


class GoScope(NamedTuple):
    """The function a node is in: its key, its receiver variable, its bytes."""

    key: str
    variable: str
    span: tuple[int, int]


def go_line(node: Node) -> int:
    """Return the line a node starts on."""
    return node.start_point[0] + 1


def go_text(node: Node | None) -> str:
    """Return a node's text, stripped."""
    return node_text(node).strip() if node is not None else ""


def go_string(node: Node | None) -> str | None:
    """Return a string literal's text; None for anything else."""
    if node is None or node.type not in (
        "interpreted_string_literal",
        "raw_string_literal",
    ):
        return None
    return strip_literal(node_text(node))


def go_arguments(call: Node) -> list[Node]:
    """Return the arguments a call is given."""
    arguments = call.child_by_field_name("arguments")
    return [
        one
        for one in (arguments.named_children if arguments is not None else [])
        if one.type != "comment"
    ]


def go_selector(node: Node | None) -> tuple[str, Node | None]:
    """Split `operand.field` into the field and the operand node."""
    if node is None or node.type != "selector_expression":
        return "", None
    return go_text(node.child_by_field_name("field")), node.child_by_field_name(
        "operand"
    )


def go_type(node: Node | None) -> tuple[str, str]:
    """Return the package and the name of a qualified type, through a pointer."""
    while node is not None and node.type == "pointer_type":
        node = node.named_children[0] if node.named_children else None
    if node is None or node.type != "qualified_type":
        return "", ""
    return go_text(node.child_by_field_name("package")), go_text(
        node.child_by_field_name("name")
    )


def go_http(root: Node, sites: HttpSites) -> None:
    """Note every router, route and mount a Go file declares."""
    claimed: set[int] = set()
    stack: list[tuple[Node, GoScope]] = [(root, GoScope("", "", WHOLE_FILE))]
    while stack:
        node, scope = stack.pop()
        if node.type in ("function_declaration", "method_declaration"):
            scope = go_function(sites, node)
        elif node.type == "func_literal" and node.start_byte not in claimed:
            go_parameters(sites, node, "", scope.key)
        elif node.type in ("short_var_declaration", "assignment_statement"):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None:
                for name, value in zip(
                    left.named_children, right.named_children, strict=False
                ):
                    go_assigned(sites, go_text(name), value, scope)
        elif node.type == "var_spec":
            value = node.child_by_field_name("value")
            names = node.children_by_field_name("name")
            if value is not None:
                for name, one in zip(names, value.named_children, strict=False):
                    go_assigned(sites, go_text(name), one, scope)
        elif node.type == "call_expression":
            go_call(sites, node, scope, claimed)
        elif node.type == "composite_literal":
            go_server_literal(sites, node)
        stack.extend((child, scope) for child in reversed(node.named_children))


def go_function(sites: HttpSites, node: Node) -> GoScope:
    """Return the scope a function opens, noting its parameters typed as routers."""
    name = go_text(node.child_by_field_name("name"))
    label = f".{name}()" if node.type == "method_declaration" else f"{name}()"
    key = symbol_key(label, go_line(node))
    variable = ""
    receiver = node.child_by_field_name("receiver")
    for parameter in receiver.named_children if receiver is not None else []:
        if parameter.type == "parameter_declaration":
            variable = go_text(parameter.child_by_field_name("name"))
    go_parameters(sites, node, "", key)
    return GoScope(key, variable, (node.start_byte, node.end_byte))


def go_parameters(sites: HttpSites, node: Node, prefix: str, made_in: str) -> list[str]:
    """Note the parameters typed as routers, scoped to the function; return keys."""
    parameters = node.child_by_field_name("parameters")
    keys: list[str] = []
    for parameter in parameters.named_children if parameters is not None else []:
        if parameter.type != "parameter_declaration":
            continue
        if go_type(parameter.child_by_field_name("type")) not in GO_ROUTER_TYPES:
            continue
        for name in parameter.children_by_field_name("name"):
            router = Router(
                go_text(name),
                go_line(name),
                prefix,
                False,
                made_in,
                (node.start_byte, node.end_byte),
            )
            sites.routers.append(router)
            keys.append(router.key)
    return keys


def go_assigned(sites: HttpSites, name: str, value: Node, scope: GoScope) -> None:
    """Note a router an assignment constructs, or a group it takes of one."""
    if not name.isidentifier() or value.type != "call_expression":
        return
    line = go_line(value)
    field, operand = go_selector(value.child_by_field_name("function"))
    if operand is not None and operand.type == "identifier":
        app = GO_ROUTERS.get((go_text(operand), field))
        if app is not None:
            sites.routers.append(Router(name, line, "", app, scope.key, scope.span))
            return
    prefix: str | None = None
    owner = operand
    if field == "Group":
        given = go_arguments(value)
        prefix = go_string(given[0]) if given else None
    elif field == "Subrouter" and operand is not None:
        inner, owner = go_selector(operand.child_by_field_name("function"))
        given = go_arguments(operand) if inner == "PathPrefix" else []
        prefix = go_string(given[0]) if given else None
    if prefix is None or owner is None or owner.type != "identifier":
        return
    if sites.router(go_text(owner), line, value.start_byte) is None:
        return
    router = Router(name, line, prefix, False, scope.key, scope.span)
    sites.routers.append(router)
    sites.mounts.append(
        MountSite(go_text(owner), (f"{KEY_MARK}{router.key}",), "", value)
    )


def go_call(sites: HttpSites, call: Node, scope: GoScope, claimed: set[int]) -> None:
    """Note a route, a mount, a closure router or a server a call declares."""
    field, operand = go_selector(call.child_by_field_name("function"))
    # chi's `r.With(middleware).Get(...)` routes on r.
    while operand is not None and operand.type == "call_expression":
        inner, operand = go_selector(operand.child_by_field_name("function"))
        if inner != "With":
            return
    if operand is None or operand.type != "identifier":
        return
    owner = go_text(operand)
    arguments = go_arguments(call)
    line = go_line(call)
    if owner == "http" and field in GO_SERVERS:
        at = GO_SERVERS[field]
        if len(arguments) > at:
            go_served(sites, arguments[at], call)
        return
    if owner == "http" and field in GO_HANDLES:
        if sites.router(DEFAULT_MUX, line) is None:
            sites.routers.append(Router(DEFAULT_MUX, line, "", True))
        owner = DEFAULT_MUX
    elif sites.router(owner, line, call.start_byte) is None:
        return
    if field in ("Route", "Group") and arguments:
        literal = arguments[-1]
        prefix = go_string(arguments[0]) if len(arguments) == 2 else ""
        if literal.type == "func_literal" and prefix is not None:
            claimed.add(literal.start_byte)
            keys = go_parameters(sites, literal, prefix, scope.key)
            sites.mounts.append(
                MountSite(owner, tuple(f"{KEY_MARK}{key}" for key in keys), "", call)
            )
        return
    if field == "Mount" and len(arguments) == 2:
        prefix = go_string(arguments[0])
        target = go_target(arguments[1])
        if prefix is not None and target:
            sites.mounts.append(MountSite(owner, (target,), prefix, call))
        return
    if field in GO_HANDLES and len(arguments) == 2:
        go_handle(sites, owner, call, arguments, scope, line)
        return
    if field in GO_METHODS and len(arguments) == 3:
        method = go_string(arguments[0])
        path = go_string(arguments[1])
        if method and path is not None:
            go_route(sites, owner, (method.upper(),), path, call, arguments, scope)
        return
    if field == "Handle" and len(arguments) >= 3:
        method = go_string(arguments[0])
        path = go_string(arguments[1])
        if method and not method.startswith("/") and path is not None:
            go_route(sites, owner, (method.upper(),), path, call, arguments, scope)
        return
    if field in GO_VERBS and len(arguments) >= 2:
        path = go_string(arguments[0])
        if path is not None:
            go_route(sites, owner, (GO_VERBS[field],), path, call, arguments, scope)


def go_handle(
    sites: HttpSites,
    owner: str,
    call: Node,
    arguments: list[Node],
    scope: GoScope,
    line: int,
) -> None:
    """Note `Handle(pattern, h)`: a mount when h is a router, else a route.

    A Go 1.22 pattern may start with its method, and gorilla/mux chains
    `.Methods(...)` after the call.
    """
    pattern = go_string(arguments[0])
    if pattern is None:
        return
    method, _, rest = pattern.partition(" ")
    if rest.strip().startswith("/") and method.isupper():
        methods, path = (method,), rest.strip()
    else:
        methods, path = go_chained_methods(call) or ("ANY",), pattern
    handler = arguments[1]
    prefix = ""
    if handler.type == "call_expression":
        field, operand = go_selector(handler.child_by_field_name("function"))
        given = go_arguments(handler)
        if go_text(operand) == "http" and field == "StripPrefix" and len(given) == 2:
            prefix = go_string(given[0]) or ""
            handler = given[1]
    if handler.type == "identifier" and sites.router(
        go_text(handler), line, call.start_byte
    ):
        sites.mounts.append(
            MountSite(owner, (go_text(handler),), prefix.rstrip("/"), call)
        )
        return
    go_route(sites, owner, methods, path, call, arguments, scope)


def go_chained_methods(call: Node) -> tuple[str, ...]:
    """Return the methods a `.Methods("GET", ...)` chained after a call names."""
    parent = call.parent
    if parent is None or parent.type != "selector_expression":
        return ()
    field, _ = go_selector(parent)
    outer = parent.parent
    if field != "Methods" or outer is None or outer.type != "call_expression":
        return ()
    return tuple(
        text.upper() for one in go_arguments(outer) if (text := go_string(one))
    )


def go_route(
    sites: HttpSites,
    owner: str,
    methods: tuple[str, ...],
    path: str,
    call: Node,
    arguments: list[Node],
    scope: GoScope,
) -> None:
    """Note a route on a router of the file, handled by its last argument."""
    if path and not path.startswith("/"):
        return
    handler, receiver = go_handler(arguments[-1], scope.variable)
    sites.routes.append(
        RouteSite(owner, methods, path, call, handler, receiver, loose=False)
    )


def go_handler(node: Node, variable: str) -> tuple[str, str]:
    """Return the function a handler argument names, through one wrapping call."""
    if node.type == "identifier":
        return go_text(node), ""
    if node.type == "selector_expression":
        field, operand = go_selector(node)
        owner = go_text(operand)
        return field, "self" if variable and owner == variable else owner
    if node.type == "call_expression":
        given = go_arguments(node)
        if len(given) == 1:
            return go_handler(given[0], variable)
    return "", ""


def go_target(node: Node) -> str:
    """Name what a mount mounts: a router name, `pkg.Var`, or a call."""
    if node.type == "identifier":
        return go_text(node)
    if node.type == "selector_expression":
        field, operand = go_selector(node)
        if operand is not None and operand.type == "identifier":
            return f"{go_text(operand)}.{field}"
    if node.type == "call_expression":
        function = node.child_by_field_name("function")
        if function is not None and function.type == "identifier":
            return f"{go_text(function)}{CALL_MARK}"
        field, operand = go_selector(function)
        if operand is not None and operand.type == "identifier":
            return f"{go_text(operand)}.{field}{CALL_MARK}"
    return ""


def go_served(sites: HttpSites, node: Node, at: Node) -> None:
    """Note what a server is given: a router of the file or the function making one."""
    target = go_target(node)
    if target.endswith(CALL_MARK):
        sites.served_calls.add(target.removesuffix(CALL_MARK).rpartition(".")[2])
        return
    held = sites.router(target, go_line(at), at.start_byte) if target else None
    if held is not None:
        sites.served.add(held.key)


def go_server_literal(sites: HttpSites, node: Node) -> None:
    """Note the handler an `http.Server{Handler: h}` literal is given."""
    if go_type(node.child_by_field_name("type")) != ("http", "Server"):
        return
    body = node.child_by_field_name("body")
    for element in body.named_children if body is not None else []:
        key = element.child_by_field_name("key")
        value = element.child_by_field_name("value")
        if (
            element.type == "keyed_element"
            and go_text(key) == "Handler"
            and value is not None
            and value.named_children
        ):
            go_served(sites, value.named_children[0], node)

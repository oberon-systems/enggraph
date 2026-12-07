"""The HTTP routes a file serves and the routers holding them.

A route is a symbol named by its method and path, a router one named by the
variable holding it. A route keeps the prefix of a router its own file
creates; the prefixes a router is mounted under in other files are a link,
resolved with the rest of the project.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import NamedTuple

from tree_sitter import Node

from enggraph.indexer.parsers.base import (
    HANDLED_BY,
    MOUNTS,
    CodeSymbol,
    node_text,
    strip_literal,
    symbol_key,
)

ROUTE = "route"
ROUTER = "router"
HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
# A Python decorator of one of these names on a router declares a route.
PYTHON_ROUTE_DECORATORS = HTTP_VERBS | {"websocket", "api_route", "route"}
# The constructors of a Python router, each saying whether it is a whole app.
PYTHON_ROUTERS = {
    "FastAPI": True,
    "Starlette": True,
    "Flask": True,
    "APIRouter": False,
    "Blueprint": False,
}
PYTHON_PREFIXES = ("prefix", "url_prefix")
# A call of one of these on a router mounts another under the keyword's prefix.
PYTHON_MOUNTS = {
    "include_router": "prefix",
    "register_blueprint": "url_prefix",
    "mount": "",
}
ECMASCRIPT_VERBS = HTTP_VERBS | {"all"}
# Called bare, as a member of the name before the dot, or after `new`.
ECMASCRIPT_ROUTERS = {
    ("express", ""): True,
    ("Router", "express"): False,
    ("Router", ""): False,
    ("fastify", ""): True,
    ("Fastify", ""): True,
    ("Hono", ""): True,
    ("Koa", ""): True,
}
Refer = Callable[[str, str, str, str, Node], None]
# A mount target or a route receiver naming a router of the file by its key.
KEY_MARK = "@"
# A mount target ending so is a call: the routers the called function makes.
CALL_MARK = "()"
WHOLE_FILE = (0, 0)


class Router(NamedTuple):
    """A router a file creates, under the name holding it.

    `scope` is the byte range the name holds the router in, the whole file
    when empty; `made_in` is the key of the function making it.
    """

    name: str
    line: int
    prefix: str
    app: bool
    made_in: str = ""
    scope: tuple[int, int] = WHOLE_FILE

    @property
    def key(self) -> str:
        """Return the router's symbol key."""
        return symbol_key(self.name, self.line)


class RouteSite(NamedTuple):
    """A route a file declares on the router a name holds."""

    receiver: str
    methods: tuple[str, ...]
    path: str
    node: Node
    handler: str
    handler_receiver: str
    loose: bool = True


class MountSite(NamedTuple):
    """A router mounting what each target names under a prefix."""

    receiver: str
    targets: tuple[str, ...]
    prefix: str
    node: Node


def join_path(prefix: str, path: str) -> str:
    """Join a router's prefix and a path below it; `/` alone is the prefix."""
    if prefix and path in ("", "/"):
        return prefix
    return prefix + path


class HttpSites:
    """What one file says about routes, gathered while its tree is walked."""

    def __init__(self) -> None:
        """Start with nothing found."""
        self.routers: list[Router] = []
        self.routes: list[RouteSite] = []
        self.mounts: list[MountSite] = []
        self.constants: dict[str, str] = {}
        # The routers and the called functions a server is given: each is an app.
        self.served: set[str] = set()
        self.served_calls: set[str] = set()

    def router(self, name: str, line: int, at: int = -1) -> Router | None:
        """Return the router a name holds at a line: the last one before, else after.

        A router scoped around byte `at` wins, the innermost one first.
        """
        if name.startswith(KEY_MARK):
            return next(
                (one for one in self.routers if one.key == name[len(KEY_MARK) :]),
                None,
            )
        held = [one for one in self.routers if one.name == name]
        scoped = [
            one
            for one in held
            if one.scope != WHOLE_FILE and one.scope[0] <= at < one.scope[1]
        ]
        if scoped:
            return max(scoped, key=lambda one: one.scope[0])
        held = [one for one in held if one.scope == WHOLE_FILE]
        before = [one for one in held if one.line <= line]
        if before:
            return before[-1]
        return held[0] if held else None

    def made(self, router: Router) -> Router:
        """Return a router as an app when a server is given it."""
        called = callable_of(router.made_in)
        if router.key in self.served or (called and called in self.served_calls):
            return router._replace(app=True)
        return router

    def finish(self, symbols: list[CodeSymbol], refer: Refer) -> None:
        """Declare the routers and routes, and refer to handlers and mounts."""
        seen: set[str] = set()
        for one in self.routers:
            if one.key in seen:
                continue
            seen.add(one.key)
            made = self.made(one)
            detail: tuple[tuple[str, str | bool], ...] = (
                ("prefix", made.prefix),
                ("app", made.app),
            )
            if made.made_in:
                detail += (("made_in", made.made_in),)
            symbols.append(CodeSymbol(one.key, one.name, ROUTER, one.line, "", detail))
        for site in self.routes:
            line = site.node.start_point[0] + 1
            held = self.router(site.receiver, line, site.node.start_byte)
            if held is None and (not site.loose or not site.path.startswith("/")):
                continue
            path = join_path(held.prefix, site.path) if held else site.path
            for method in site.methods:
                label = f"{method} {path}"
                key = symbol_key(label, line)
                symbols.append(
                    CodeSymbol(
                        key,
                        label,
                        ROUTE,
                        line,
                        held.key if held else "",
                        (
                            ("method", method),
                            ("path", path),
                            ("router", held.name if held else site.receiver),
                        ),
                    )
                )
                if site.handler:
                    refer(
                        key, HANDLED_BY, site.handler, site.handler_receiver, site.node
                    )
        for site in self.mounts:
            line = site.node.start_point[0] + 1
            held = self.router(site.receiver, line, site.node.start_byte)
            if held is None:
                continue
            for target in site.targets:
                own = (
                    None
                    if target.endswith(CALL_MARK)
                    else self.router(target, line, site.node.start_byte)
                )
                named = f"{KEY_MARK}{own.key}" if own is not None else target
                if own != held:
                    refer(held.key, MOUNTS, named, site.prefix, site.node)


def callable_of(key: str) -> str:
    """Return the bare name of a function's symbol key, `.Routes()@L4` as Routes."""
    label = key.rpartition("@L")[0] if "@L" in key else key
    return label.lstrip(".").removesuffix(CALL_MARK)


def python_string(node: Node | None) -> str | None:
    """Return a plain Python string literal's text; None for anything else."""
    if node is None or node.type != "string":
        return None
    if any(child.type == "interpolation" for child in node.named_children):
        return None
    return "".join(
        node_text(child)
        for child in node.named_children
        if child.type == "string_content"
    )


def python_arguments(call: Node) -> tuple[list[Node], dict[str, Node]]:
    """Split a call's arguments into the positional ones and the keywords."""
    arguments = call.child_by_field_name("arguments")
    positional: list[Node] = []
    keywords: dict[str, Node] = {}
    for one in arguments.named_children if arguments is not None else []:
        if one.type == "keyword_argument":
            name = one.child_by_field_name("name")
            value = one.child_by_field_name("value")
            if name is not None and value is not None:
                keywords[node_text(name)] = value
        elif one.type != "comment":
            positional.append(one)
    return positional, keywords


def python_text(node: Node | None, constants: dict[str, str]) -> str | None:
    """Return the string a literal or a module constant of the file spells."""
    if node is not None and node.type == "identifier":
        return constants.get(node_text(node))
    return python_string(node)


def python_called(call: Node) -> tuple[str, str]:
    """Return the name a call calls and the name before its dot, if one."""
    function = call.child_by_field_name("function")
    if function is None:
        return "", ""
    if function.type == "identifier":
        return node_text(function), ""
    if function.type == "attribute":
        name = function.child_by_field_name("attribute")
        receiver = function.child_by_field_name("object")
        return (
            node_text(name) if name is not None else "",
            node_text(receiver) if receiver is not None else "",
        )
    return "", ""


def python_assignment(
    sites: HttpSites, target: str, value: Node | None, line: int, top: bool
) -> bool:
    """Note a router or a string constant an assignment makes; say if a router."""
    if value is None:
        return False
    if top and value.type == "string":
        text = python_string(value)
        if text is not None:
            sites.constants[target] = text
        return False
    if value.type != "call":
        return False
    name, _ = python_called(value)
    if name not in PYTHON_ROUTERS:
        return False
    _, keywords = python_arguments(value)
    prefix = next(
        (
            text
            for key in PYTHON_PREFIXES
            if (text := python_text(keywords.get(key), sites.constants)) is not None
        ),
        "",
    )
    sites.routers.append(Router(target, line, prefix, PYTHON_ROUTERS[name]))
    return True


def python_decorated(sites: HttpSites, node: Node, handler: str) -> None:
    """Note the routes the decorators of a definition declare for it."""
    for decorator in node.named_children:
        if decorator.type != "decorator" or not decorator.named_children:
            continue
        call = decorator.named_children[0]
        if call.type != "call":
            continue
        verb, receiver = python_called(call)
        if verb not in PYTHON_ROUTE_DECORATORS or not receiver.isidentifier():
            continue
        positional, keywords = python_arguments(call)
        path = python_text(
            positional[0] if positional else keywords.get("path"), sites.constants
        )
        if path is None or (path and not path.startswith("/")):
            continue
        if verb in ("route", "api_route"):
            listed = keywords.get("methods")
            methods = (
                tuple(
                    text.upper()
                    for one in listed.named_children
                    if (text := python_string(one))
                )
                if listed is not None and listed.type in ("list", "tuple", "set")
                else ("ANY",)
                if listed is not None
                else ()
            ) or ("GET",)
        else:
            methods = ("WS",) if verb == "websocket" else (verb.upper(),)
        sites.routes.append(RouteSite(receiver, methods, path, decorator, handler, ""))


def python_mount(sites: HttpSites, call: Node) -> None:
    """Note a router mounting another, once per name a loop gives it."""
    verb, receiver = python_called(call)
    if verb not in PYTHON_MOUNTS or not receiver.isidentifier():
        return
    positional, keywords = python_arguments(call)
    if verb == "mount":
        prefix = python_text(positional[0], sites.constants) if positional else None
        mounted = positional[1] if len(positional) > 1 else keywords.get("app")
    else:
        keyword = PYTHON_MOUNTS[verb]
        prefix = python_text(keywords.get(keyword), sites.constants) or ""
        mounted = positional[0] if positional else None
    if (
        prefix is None
        or mounted is None
        or mounted.type not in ("identifier", "attribute")
    ):
        return
    target = node_text(mounted).strip()
    head, _, rest = target.partition(".")
    names = python_loop(call, head)
    targets = tuple(f"{one}.{rest}" if rest else one for one in names) or (target,)
    sites.mounts.append(MountSite(receiver, targets, prefix, call))


def python_loop(node: Node, name: str) -> list[str]:
    """Return the names a `for` around a node walks the variable through."""
    walked = node.parent
    while walked is not None and walked.type not in (
        "function_definition",
        "class_definition",
        "module",
    ):
        if walked.type == "for_statement":
            left = walked.child_by_field_name("left")
            right = walked.child_by_field_name("right")
            if (
                left is not None
                and node_text(left) == name
                and right is not None
                and right.type in ("tuple", "list")
            ):
                return [
                    node_text(one).strip()
                    for one in right.named_children
                    if one.type in ("identifier", "attribute")
                ]
        walked = walked.parent
    return []


def ecmascript_string(node: Node | None) -> str | None:
    """Return a plain string literal's text; None for anything else."""
    if node is None or node.type != "string":
        return None
    return strip_literal(node_text(node))


def ecmascript_arguments(call: Node) -> list[Node]:
    """Return the arguments a call is given."""
    arguments = call.child_by_field_name("arguments")
    return [
        one
        for one in (arguments.named_children if arguments is not None else [])
        if one.type != "comment"
    ]


def ecmascript_member(node: Node | None) -> tuple[str, Node | None]:
    """Split `object.property` into the property and the object node."""
    if node is None or node.type != "member_expression":
        return "", None
    name = node.child_by_field_name("property")
    return (
        node_text(name) if name is not None else "",
        node.child_by_field_name("object"),
    )


def ecmascript_router(value: Node | None) -> bool | None:
    """Say whether a value creates an app, a router, or (None) neither."""
    if value is None or value.type not in ("call_expression", "new_expression"):
        return None
    made = value.child_by_field_name(
        "constructor" if value.type == "new_expression" else "function"
    )
    if made is None:
        return None
    if made.type == "identifier":
        return ECMASCRIPT_ROUTERS.get((node_text(made), ""))
    name, owner = ecmascript_member(made)
    if owner is None or owner.type != "identifier":
        return None
    return ECMASCRIPT_ROUTERS.get((name, node_text(owner)))


def ecmascript_prefix(value: Node) -> str:
    """Return the `prefix` an options object given to a router names."""
    for argument in ecmascript_arguments(value):
        if argument.type != "object":
            continue
        for pair in argument.named_children:
            key = pair.child_by_field_name("key")
            if (
                pair.type == "pair"
                and key is not None
                and strip_literal(node_text(key)) == "prefix"
            ):
                return ecmascript_string(pair.child_by_field_name("value")) or ""
    return ""


def ecmascript_declared(
    sites: HttpSites, name: str, value: Node | None, line: int
) -> None:
    """Note a router a declaration creates."""
    app = ecmascript_router(value)
    if app is not None and value is not None:
        sites.routers.append(Router(name, line, ecmascript_prefix(value), app))


def ecmascript_handler(arguments: list[Node]) -> tuple[str, str]:
    """Return the handler a route is given last, if it names one."""
    last = arguments[-1] if arguments else None
    if last is None:
        return "", ""
    if last.type == "identifier":
        return node_text(last), ""
    name, owner = ecmascript_member(last)
    if owner is not None and owner.type in ("identifier", "this"):
        return name, node_text(owner)
    return "", ""


def ecmascript_call(sites: HttpSites, call: Node, imports: dict[str, str]) -> None:
    """Note a route or a mount a call on a router declares."""
    verb, owner = ecmascript_member(call.child_by_field_name("function"))
    arguments = ecmascript_arguments(call)
    if verb in ECMASCRIPT_VERBS:
        receiver, path = ecmascript_route_of(owner, arguments)
        if receiver and path is not None:
            handler, handler_receiver = ecmascript_handler(arguments)
            sites.routes.append(
                RouteSite(
                    receiver, (verb.upper(),), path, call, handler, handler_receiver
                )
            )
        return
    if owner is None or owner.type != "identifier":
        return
    if verb == "use" or (verb == "route" and len(arguments) == 2):
        prefix = ecmascript_string(arguments[0]) if arguments else None
        mounted = arguments[1:] if prefix is not None else arguments
        targets = tuple(
            target for one in mounted if (target := ecmascript_mounted(one, imports))
        )
        if targets:
            sites.mounts.append(
                MountSite(node_text(owner), targets, prefix or "", call)
            )


def ecmascript_route_of(
    owner: Node | None, arguments: list[Node]
) -> tuple[str, str | None]:
    """Return the router name and the path of `r.get("/p")` or `r.route("/p").get()`."""
    if owner is None:
        return "", None
    if owner.type == "identifier":
        path = ecmascript_string(arguments[0]) if len(arguments) > 1 else None
        return node_text(owner), path if path is None or path.startswith("/") else None
    walked: Node | None = owner
    while walked is not None and walked.type == "call_expression":
        verb, inner = ecmascript_member(walked.child_by_field_name("function"))
        if verb == "route" and inner is not None and inner.type == "identifier":
            given = ecmascript_arguments(walked)
            path = ecmascript_string(given[0]) if len(given) == 1 else None
            return node_text(inner), path if path is None or path.startswith(
                "/"
            ) else None
        if verb not in ECMASCRIPT_VERBS:
            return "", None
        walked = inner
    return "", None


def ecmascript_mounted(node: Node, imports: dict[str, str]) -> str:
    """Name what `use` mounts: a router of the file, or `<module>#<export>`."""
    if node.type == "identifier":
        name = node_text(node)
        return imports.get(name, name)
    if node.type == "call_expression":
        function = node.child_by_field_name("function")
        given = ecmascript_arguments(node)
        module = ecmascript_string(given[0]) if given else None
        if function is not None and node_text(function) == "require" and module:
            return f"{module}#default"
    return ""


def ecmascript_imports(node: Node, source: str, imports: dict[str, str]) -> None:
    """Note the names an import statement binds, each as `<module>#<export>`."""
    clause = next(
        (one for one in node.named_children if one.type == "import_clause"), None
    )
    for one in clause.named_children if clause is not None else []:
        if one.type == "identifier":
            imports[node_text(one)] = f"{source}#default"
        elif one.type == "named_imports":
            for specifier in one.named_children:
                name = specifier.child_by_field_name("name")
                alias = specifier.child_by_field_name("alias") or name
                if name is not None and alias is not None:
                    imports[node_text(alias)] = f"{source}#{node_text(name)}"


def ecmascript_required(name: str, value: Node | None, imports: dict[str, str]) -> None:
    """Note `const name = require("module")` as the module's default export."""
    if value is None or value.type != "call_expression":
        return
    function = value.child_by_field_name("function")
    given = ecmascript_arguments(value)
    module = ecmascript_string(given[0]) if given else None
    if function is not None and node_text(function) == "require" and module:
        imports[name] = f"{module}#default"

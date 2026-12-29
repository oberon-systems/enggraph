"""Build the graph: entities in one pass, edges in a second.

The passes are separate so a call to something defined further down the tree
still resolves, which a single pass cannot promise.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from importlib.resources import files

import psycopg2
from psycopg2.extensions import connection as Connection
from psycopg2.extensions import cursor as Cursor

from enggraph.core import hierarchy, queue, trees
from enggraph.core.config import (
    KNOWN_PROJECT_TYPES,
    MAX_NODE_ID_LENGTH,
    PROJECT_NAME,
    PROJECT_ROOT,
    SOURCE_GRAPHIFYY,
)
from enggraph.core.failures import Refusal
from enggraph.core.graphs import recluster
from enggraph.core.identifiers import entity_node_id, project_name, truncate
from enggraph.core.selection import resolve
from enggraph.core.storage import (
    adopt_legacy_hash,
    built_images,
    clear_file_artifacts,
    clear_producer_artifacts,
    count_project_links,
    ensure_external_node,
    ensure_project,
    entities_named,
    entity_lines,
    files_linking_into,
    get_db_connection,
    get_file_entities,
    get_file_hash,
    get_link_revision,
    get_project_link_revision,
    indexed_paths,
    inherit_communities,
    insert_edge,
    placeholder_edges,
    prune_missing_files,
    prune_orphans,
    refresh_file_summary_words,
    refresh_summary_words,
    replace_network_names,
    replace_project_links,
    replace_sourced_edges,
    save_entity_summaries,
    save_value_chunks,
    set_link_revision,
    set_project_link_revision,
    upsert_entity_node,
    upsert_file_hash,
    upsert_file_node,
)
from enggraph.core.trees import Tree
from enggraph.indexer import (
    formats,
    networklinks,
    projectlinks,
    puppetdata,
    workspacedata,
)
from enggraph.indexer.codegraph import (
    c_callers,
    csharp_callers,
    describe_entities,
    file_revision,
    heirs,
    importers,
    is_own_code,
    jvm_callers,
    link_files,
    link_revision,
    package_mates,
    php_callers,
    ruby_callers,
    rust_callers,
    to_relink,
    write_file,
)
from enggraph.indexer.discovery import iter_project_files, parse_name
from enggraph.indexer.parsers import (
    LEGACY_PARSERS_REVISION,
    CodeParser,
    get_parser,
    inventory,
)
from enggraph.indexer.parsers.registry import fingerprint
from enggraph.indexer.resolution import (
    CARGO_TOML,
    NoteIndex,
    RustCrate,
    cargo_crate,
    go_mod_candidates,
    go_module_path,
    has_placeholder,
    is_go,
    is_rust,
    manifest_candidates,
    placeholder_id,
    resolve_file_target,
    resolve_symbol,
)
from enggraph.indexer.summaries import extract_summary

LOG = logging.getLogger(__name__)

# How many of the files a run left without a node it names before summarizing
# the rest as a count.
GAP_REPORT_LIMIT = 20
# Past this many reparsed files a run relinks every file rather than asking
# which files point into each one.
RELINK_ALL_ABOVE = 200


def compute_hash(content: str) -> str:
    """Hash a file's content. The parser revision is stored beside it."""
    return hashlib.md5(content.encode("utf-8")).hexdigest()


def legacy_hash(content: str) -> str:
    """Hash a file as runs did before each parser had its own revision."""
    fingerprint = f"{LEGACY_PARSERS_REVISION}\0{content}"
    return hashlib.md5(fingerprint.encode("utf-8")).hexdigest()


def stored_current(
    cursor: Cursor, project: str, rel_path: str, content: str, revision: str
) -> tuple[bool, str]:
    """Say whether a file is as the graph holds it, and return its content hash.

    The content alone decides: a file an older parser read is read again once
    somebody asks for it, through `reread_files`, or by a fresh run. A hash
    stored the old way is adopted rather than read again.
    """
    file_hash = compute_hash(content)
    stored = get_file_hash(cursor, project, rel_path)
    if stored is None:
        return False, file_hash
    digest, stored_revision = stored
    if stored_revision is None:
        legacy = legacy_hash(content)
        if digest != legacy:
            return False, file_hash
        adopt_legacy_hash(cursor, project, rel_path, legacy, file_hash, revision)
        return True, file_hash
    return digest == file_hash, file_hash


def index_file(
    cursor: Cursor,
    project: str,
    rel_path: str,
    content: str,
    parse_as: str | None = None,
) -> list[dict[str, str]]:
    """Store the file node and its entities. Returns the entities written."""
    parser = get_parser(parse_as or rel_path)
    entities = parser.get_entities(content, rel_path) if parser else []

    upsert_file_node(
        cursor,
        project,
        rel_path,
        extract_summary(rel_path, content, entities),
    )
    clear_file_artifacts(cursor, project, rel_path)

    for entity in entities:
        upsert_entity_node(cursor, project, rel_path, entity)
    describe_entities(
        cursor, project, content.splitlines(), entity_lines(cursor, project, rel_path)
    )
    if parser is not None:
        describe_values(cursor, project, rel_path, entities, parser, content)
    return entities


def describe_values(
    cursor: Cursor,
    project: str,
    rel_path: str,
    entities: list[dict[str, str]],
    parser: CodeParser,
    content: str,
) -> None:
    """Give each key or heading node the summary and the words of what it holds."""
    written = {entity["name"] for entity in entities}
    values = [
        (entity_node_id(rel_path, one.name), one)
        for one in parser.get_values(content, rel_path)
        if one.name in written
    ]
    if not values:
        return
    save_entity_summaries(
        cursor, project, [(node_id, one.summary) for node_id, one in values]
    )
    save_value_chunks(
        cursor,
        project,
        [(node_id, one.pieces) for node_id, one in values],
        parser.VALUE_KIND,
    )


def link_file(
    cursor: Cursor,
    project: str,
    rel_path: str,
    content: str,
    known_files: set[str],
    symbols: dict[str, list[str]],
    entities: list[dict[str, str]],
    parse_as: str | None = None,
    notes: NoteIndex | None = None,
) -> int:
    """Store the edges leaving a file. Returns the edge count.

    Runs after every file has been indexed, so a call to something defined
    further down the tree still resolves.
    """
    source_id = truncate(rel_path, MAX_NODE_ID_LENGTH)
    # The nodes this file actually has. An entity read back from the database
    # carries its own id, which is not always what its stored name rebuilds:
    # the name column is truncated shorter than the id is.
    known_ids = {
        entity.get("id") or entity_node_id(rel_path, entity["name"])
        for entity in entities
    }
    edges = 0
    for target_id in known_ids:
        insert_edge(cursor, project, source_id, target_id, "contains")
        edges += 1

    parser = get_parser(parse_as or rel_path)
    if parser is None:
        return edges

    relations = parser.get_relations(content, rel_path)
    # File relations come first: knowing which files this one pulls in is what
    # makes a call or a handler name resolve to the right definition below.
    relations.sort(key=lambda relation: relation["scope"] != "file")
    imported: set[str] = set()
    orphaned: list[str] = []
    for relation in relations:
        target = relation["target"]
        relation_type = relation["type"]
        if relation.get("source"):
            edge_source_id = entity_node_id(rel_path, relation["source"])
        else:
            edge_source_id = source_id
        # A relation leaving an entity the parser did not also declare has no
        # node to hang on. The edge is dropped rather than attempted: the
        # foreign key would abort the transaction and take the whole file's
        # edges with it.
        if edge_source_id != source_id and edge_source_id not in known_ids:
            orphaned.append(relation["source"])
            continue

        if relation["scope"] == "file":
            target_id = resolve_file_target(
                relation_type, target, rel_path, known_files, notes
            )
            if target_id is None:
                if not has_placeholder(target, rel_path):
                    continue
                target_id = placeholder_id(relation_type, target)
                ensure_external_node(cursor, project, target_id, "external_import")
            else:
                imported.add(target_id)
        else:
            target_id = resolve_symbol(target, rel_path, symbols, imported)
            if target_id is None:
                target_id = truncate(target, MAX_NODE_ID_LENGTH)
                ensure_external_node(cursor, project, target_id, "external_symbol")
        if target_id == edge_source_id:
            continue
        insert_edge(cursor, project, edge_source_id, target_id, relation_type)
        edges += 1
    if orphaned:
        LOG.warning(
            "%s: dropped %d edge(s) leaving an undeclared entity (%s)",
            rel_path,
            len(orphaned),
            ", ".join(sorted(set(orphaned))[:GAP_REPORT_LIMIT]),
        )
    return edges


MAX_INVENTORY_FILES = 5000
MAX_PROSE_FILES = 5000
MAX_NETWORK_FILES = 10000
INVENTORY_EXTENSIONS = ("", ".ini", ".yml", ".yaml")


def _reader(tree: Tree) -> Callable[[str], str | None]:
    """Return a reader of tree files that reads each file once."""
    cache: dict[str, str | None] = {}

    def read(rel_path: str) -> str | None:
        if rel_path not in cache:
            content = None
            if tree.is_file(rel_path):
                content, _ = tree.read(rel_path)
            cache[rel_path] = content
        return cache[rel_path]

    return read


def _inventory_dir(rel_dir: str) -> bool:
    name = posixpath.basename(rel_dir)
    return not name.startswith(".") and name not in inventory.INVENTORY_VARS_DIRS


def _inventory_file(rel_path: str) -> bool:
    name = posixpath.basename(rel_path)
    return (
        not name.startswith(".") and posixpath.splitext(name)[1] in INVENTORY_EXTENSIONS
    )


def _inventory_files(
    tree: Tree, rel_paths: list[str], read: Callable[[str], str | None]
) -> list[str]:
    """Return the Ansible inventory files of a tree, indexed or not."""
    files, folders = projectlinks.inventory_probes(rel_paths)
    directories = {posixpath.dirname(one) for one in files}
    for directory in sorted(directories):
        config = posixpath.join(directory, inventory.ANSIBLE_CFG)
        content = read(config)
        for target in (
            inventory.configured_inventories(config, content) if content else []
        ):
            (folders if tree.is_dir(target) else files).append(target)
    found = [one for one in files if tree.is_file(one)]
    for folder in folders:
        if not tree.is_dir(folder):
            continue
        current = None
        for rel_path in tree.walk(folder, _inventory_dir, _inventory_file):
            # Checked between directories, so one is never listed in part.
            if posixpath.dirname(rel_path) != current:
                if len(found) > MAX_INVENTORY_FILES:
                    break
                current = posixpath.dirname(rel_path)
            found.append(rel_path)
    return sorted(set(found))[:MAX_INVENTORY_FILES]


@cache
def project_links_revision() -> str:
    """Fingerprint the code recording a project's links and the zones it reads."""
    code = fingerprint(__name__, "record_project_links").encode("ascii")
    zones = files("enggraph.core").joinpath("zones.txt").read_bytes()
    return hashlib.sha256(code + zones).hexdigest()[:16]


def refresh_project_links(
    conn: Connection,
    cursor: Cursor,
    project: str,
    tree: Tree,
    rel_paths: list[str],
    moved: bool,
) -> bool:
    """Record what a project provides and takes when its tree moved, or never was.

    Return whether they were recorded. Newer code alone records nothing: it is
    used from the next run that finds the tree moved.
    """
    if not moved and get_project_link_revision(cursor, project) is not None:
        return False
    revision = project_links_revision()
    try:
        provided, taken = record_project_links(cursor, project, tree, rel_paths)
        matched, ambiguous = count_project_links(cursor, project)
        set_project_link_revision(cursor, project, revision)
        conn.commit()
    except Exception:
        conn.rollback()
        LOG.exception("Failed to record what %s provides and takes", project)
        return False
    LOG.info(
        "Links: %d names provided, %d taken, %d matched to another project, "
        "%d ambiguous",
        provided,
        taken,
        matched,
        ambiguous,
    )
    return True


def record_project_links(
    cursor: Cursor, project: str, tree: Tree, rel_paths: list[str]
) -> tuple[int, int]:
    """Store what a tree provides to other projects and takes from them."""
    read = _reader(tree)
    manifests: dict[str, str] = {}
    for rel_path in projectlinks.manifest_candidates(rel_paths):
        content = read(rel_path)
        if content is not None:
            manifests[rel_path] = content
    exports, imports = projectlinks.collect(
        rel_paths,
        manifests,
        placeholder_edges(cursor, project, list(projectlinks.PLACEHOLDER_KINDS)),
        built_images(cursor, project),
    )
    for rel_path in _inventory_files(tree, rel_paths, read):
        content = read(rel_path)
        if content is not None:
            imports.extend(projectlinks.inventory_hosts(rel_path, content))
    prose = [one for one in rel_paths if projectlinks.is_prose(one)]
    for rel_path in sorted(prose)[:MAX_PROSE_FILES]:
        content = read(rel_path)
        if content is not None:
            imports.extend(projectlinks.document_hosts(rel_path, content))

    data: dict[str, str] = {}
    for rel_path in rel_paths:
        if rel_path.endswith(workspacedata.DATA_EXTENSIONS):
            content = read(rel_path)
            if content is not None and workspacedata.HIERARCHY_LINE.search(content):
                data[rel_path] = content
    for space in workspacedata.workspaces(data):
        for rel_path in workspacedata.workspace_files(space, rel_paths):
            content = read(rel_path)
            if content is not None:
                data[rel_path] = content
    space_edges, provided, taken = projectlinks.workspace_links(rel_paths, data)
    exports.extend(provided)
    imports.extend(taken)

    puppet: dict[str, str] = {}
    if any(rel_path.endswith(puppetdata.PUPPET_EXTENSION) for rel_path in rel_paths):
        for rel_path in rel_paths:
            if rel_path.endswith(
                (puppetdata.PUPPET_EXTENSION, *puppetdata.DATA_EXTENSIONS)
            ):
                content = read(rel_path)
                if content is not None:
                    puppet[rel_path] = content
    edges, puppet_taken = projectlinks.puppet_links(puppet)
    imports.extend(puppet_taken)
    for source, found in (
        (puppetdata.EDGE_SOURCE, edges),
        (workspacedata.EDGE_SOURCE, space_edges),
    ):
        replace_sourced_edges(
            cursor,
            project,
            source,
            [(edge.source_id, edge.target_id, edge.relation) for edge in found],
        )
    exports = projectlinks.unique_exports(exports)
    imports = projectlinks.unique_imports(imports)
    replace_project_links(
        cursor,
        project,
        [(one.kind, one.name, one.node_id) for one in exports],
        [(one.kind, one.name, one.source_id, one.relation) for one in imports],
    )
    networks: list[networklinks.NetworkName] = []
    holding = [one for one in rel_paths if networklinks.is_network_file(one)]
    for rel_path in sorted(holding)[:MAX_NETWORK_FILES]:
        content = read(rel_path)
        if content is not None:
            networks.extend(networklinks.network_names(rel_path, content))
    replace_network_names(
        cursor,
        project,
        [
            (one.cidr, one.source_id, one.role)
            for one in networklinks.unique_network_names(networks)
        ],
    )
    return len(exports), len(imports)


def go_modules(tree: Tree, rel_paths: list[str]) -> dict[str, str]:
    """Map the module path of each go.mod above the Go files to its directory."""
    modules: dict[str, str] = {}
    for candidate in go_mod_candidates(rel_paths):
        if not tree.is_file(candidate):
            continue
        content, _ = tree.read(candidate)
        module = go_module_path(content) if content else ""
        if module:
            modules.setdefault(module, posixpath.dirname(candidate))
    return modules


def rust_crates(tree: Tree, rel_paths: list[str]) -> list[RustCrate]:
    """Read the package of each Cargo.toml above the Rust files."""
    crates: list[RustCrate] = []
    for candidate in manifest_candidates(rel_paths, is_rust, CARGO_TOML):
        if not tree.is_file(candidate):
            continue
        content, _ = tree.read(candidate)
        crate = cargo_crate(candidate, content) if content else None
        if crate is not None:
            crates.append(crate)
    return crates


def code_dependents(
    cursor: Cursor, project: str, paths: set[str], readable: list[str]
) -> set[str]:
    """Return the code files whose references may resolve into one of these."""
    return (
        heirs(cursor, project, paths, importers(cursor, project, paths))
        | package_mates(paths, readable)
        | php_callers(cursor, project, paths)
        | rust_callers(cursor, project, paths)
        | jvm_callers(cursor, project, paths)
        | csharp_callers(cursor, project, paths)
        | ruby_callers(cursor, project, paths)
        | c_callers(cursor, project, paths)
    )


def index_own_code(
    conn: Connection,
    project: str,
    tree: Tree,
    files: list[str],
    discovered: list[str],
    gaps: dict[str, str],
    fresh: bool = False,
) -> tuple[int, int, bool]:
    """Extract the code our own parsers read: symbols written, edges, any moved.

    A file whose hash is unchanged is not read past its hash. References are
    resolved again for the files that changed and the files importing them
    (for PHP, Rust, Java, Kotlin, Scala, C#, Ruby, C and C++ also naming what
    they declare, C and C++ also including them at any depth), or for all of
    them once the set of files itself changed. An import resolves against
    every discovered file, whoever extracts it.
    """
    with conn.cursor() as cursor:
        previous = {one for one in indexed_paths(cursor, project) if is_own_code(one)}
        never_linked = get_link_revision(cursor, project) is None
    readable: list[str] = []
    changed: set[str] = set()
    symbols = 0
    for rel_path in files:
        content, reason = tree.read(rel_path)
        if content is None:
            gaps[rel_path] = reason
            continue
        readable.append(rel_path)
        revision = file_revision(rel_path)
        with conn.cursor() as cursor:
            current, file_hash = stored_current(
                cursor, project, rel_path, content, revision
            )
            if current and not fresh:
                continue
            try:
                symbols += write_file(cursor, project, rel_path, content)
                upsert_file_hash(cursor, project, rel_path, file_hash, revision)
                conn.commit()
            except Exception:
                conn.rollback()
                gaps[rel_path] = "failed to extract"
                LOG.exception("Failed to extract %s", rel_path)
                continue
        changed.add(rel_path)

    with conn.cursor() as cursor:
        dirty = to_relink(
            readable,
            previous,
            changed,
            lambda paths: code_dependents(cursor, project, paths, readable),
            fresh or never_linked,
        )
        modules = go_modules(tree, readable) if any(map(is_go, dirty)) else {}
        crates = rust_crates(tree, readable) if any(map(is_rust, dirty)) else []
        try:
            edges, dropped = link_files(
                cursor, project, discovered, dirty, modules, crates
            )
            if len(dirty) == len(readable):
                set_link_revision(cursor, project, link_revision())
            conn.commit()
        except Exception:
            conn.rollback()
            LOG.exception("Failed to link the code of %s", project)
            return symbols, 0, True
    LOG.info(
        "code: %d of %d files extracted, %d linked, %d edges, "
        "%d calls dropped as ambiguous",
        len(changed),
        len(readable),
        len(dirty),
        edges,
        dropped,
    )
    return symbols, edges, bool(changed) or set(readable) != previous


def unchanged_text(
    cursor: Cursor, project: str, tree: Tree, rel_path: str
) -> tuple[str, str] | None:
    """Return the text and hash of a file the graph holds as it is on the tree.

    One written to since is left to the run its change owes, which queues its
    vectors and summaries too.
    """
    stored = get_file_hash(cursor, project, rel_path)
    content, _ = tree.read(rel_path)
    if stored is None or content is None or stored[0] != compute_hash(content):
        return None
    return content, stored[0]


@contextmanager
def one_file(cursor: Cursor, rel_path: str, done: list[str]) -> Iterator[None]:
    """Add a file to `done`, or undo what was written of it and go on without it."""
    cursor.execute("SAVEPOINT one_file;")
    try:
        yield
    except Exception:
        cursor.execute("ROLLBACK TO SAVEPOINT one_file;")
        LOG.exception("Failed to read %s again", rel_path)
        return
    cursor.execute("RELEASE SAVEPOINT one_file;")
    done.append(rel_path)


def reread_code(
    conn: Connection, project: str, tree: Tree, asked: list[str], known: list[str]
) -> list[str]:
    """Extract the asked code files again and link them and what leans on them."""
    done: list[str] = []
    with conn.cursor() as cursor:
        for rel_path in asked:
            held = unchanged_text(cursor, project, tree, rel_path)
            if held is None:
                continue
            with one_file(cursor, rel_path, done):
                write_file(cursor, project, rel_path, held[0])
                upsert_file_hash(
                    cursor, project, rel_path, held[1], file_revision(rel_path)
                )
        if done:
            readable = [one for one in known if is_own_code(one)]
            paths = set(done)
            dirty = paths | code_dependents(cursor, project, paths, readable)
            modules = go_modules(tree, readable) if any(map(is_go, dirty)) else {}
            crates = rust_crates(tree, readable) if any(map(is_rust, dirty)) else []
            link_files(cursor, project, known, dirty, modules, crates)
    conn.commit()
    return done


def reread_native(
    conn: Connection, project: str, tree: Tree, asked: list[str], known: list[str]
) -> list[str]:
    """Parse the asked files again and link them and the files pointing into them."""
    done: list[str] = []
    relink: set[str] = set()
    with conn.cursor() as cursor:
        for rel_path in asked:
            held = unchanged_text(cursor, project, tree, rel_path)
            if held is None:
                continue
            parse_as = parse_name(tree, rel_path)
            relink |= files_linking_into(cursor, project, rel_path)
            with one_file(cursor, rel_path, done):
                index_file(cursor, project, rel_path, held[0], parse_as)
                upsert_file_hash(
                    cursor,
                    project,
                    rel_path,
                    held[1],
                    file_revision(parse_as or rel_path),
                )
        texts: dict[str, tuple[str, str]] = {}
        names: set[str] = set()
        for rel_path in sorted({*done, *relink}):
            if is_own_code(rel_path):
                continue
            content, _ = tree.read(rel_path)
            if content is None:
                continue
            parse_as = parse_name(tree, rel_path)
            texts[rel_path] = (content, parse_as)
            parser = get_parser(parse_as or rel_path)
            if parser is not None:
                names |= {
                    one["target"]
                    for one in parser.get_relations(content, rel_path)
                    if one["scope"] != "file"
                }
        symbols: dict[str, list[str]] = {}
        for name, node_id, rel_path in entities_named(cursor, project, sorted(names)):
            if not is_own_code(rel_path):
                symbols.setdefault(name, []).append(node_id)
        known_files = set(known)
        notes = NoteIndex(known_files)
        for rel_path, (content, parse_as) in texts.items():
            link_file(
                cursor,
                project,
                rel_path,
                content,
                known_files,
                symbols,
                get_file_entities(cursor, project, rel_path),
                parse_as,
                notes,
            )
    conn.commit()
    return done


def reread_files(project: str, asked: list[str]) -> list[str]:
    """Read a few files again with the parsers of today; return those that were.

    Nothing else of the tree is read: the rest of the graph is taken as the
    last run left it, and what no longer has an edge is pruned by the next one.
    """
    tree = trees.of(project)
    if not tree.available():
        raise Refusal(trees.unserved(project))
    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            known = sorted(indexed_paths(cursor, project))
        conn.commit()
        held = set(known)
        wanted = [one for one in dict.fromkeys(asked) if one in held]
        done: list[str] = []
        for read, paths in (
            (reread_code, [one for one in wanted if is_own_code(one)]),
            (reread_native, [one for one in wanted if not is_own_code(one)]),
        ):
            if not paths:
                continue
            try:
                done += read(conn, project, tree, paths, known)
            except Exception:
                conn.rollback()
                LOG.exception("Failed to read %d file(s) again", len(paths))
        if done:
            with conn.cursor() as cursor:
                hierarchy.refresh_landings(cursor, project, done)
                refresh_file_summary_words(
                    cursor,
                    project,
                    done,
                    sorted({hierarchy.parent_of(one) for one in done}),
                )
                inherit_communities(cursor, project, done)
                nodes = [
                    entity["id"]
                    for rel_path in done
                    for entity in get_file_entities(cursor, project, rel_path)
                ]
            conn.commit()
            queue.nodes_changed(project, [*done, *nodes])
        return done
    finally:
        conn.close()


def clear_legacy_producer(conn: Connection, project: str) -> bool:
    """Drop what the removed upstream extractor wrote, once per project.

    Nothing indexes the producer, so the delete reads every node and edge of
    the project; Valkey remembers it was done. Returns whether it ran.
    """
    if queue.producer_cleared(project, SOURCE_GRAPHIFYY):
        return False
    with conn.cursor() as cursor:
        clear_producer_artifacts(cursor, project, SOURCE_GRAPHIFYY)
    conn.commit()
    queue.mark_producer_cleared(project, SOURCE_GRAPHIFYY)
    return True


def resolve_project() -> tuple[str, str]:
    """Settle the name and the host path of the tree being indexed.

    The host path says where the checkout lives and is what the projects table
    records; it is not where this container reads the tree, so it has to
    arrive separately. The API takes it from the projects row, and a
    hand-rolled `docker run` has to pass it.
    """
    root_path = PROJECT_ROOT.strip()
    if not root_path:
        raise Refusal(
            "PROJECT_ROOT is not set. It is the host path of the tree being "
            "indexed, and it is what tells one project in the database from "
            "another. Pass it, or index through the API instead."
        )
    project = project_name(PROJECT_NAME, root_path)
    return project, root_path


def scan_and_build_graph(
    project: str,
    root_path: str,
    project_type: str | None = None,
    fresh: bool = False,
) -> dict[str, int]:
    """Walk one project and build its graph. Returns what the run wrote.

    Every argument used to be an environment variable read once at import,
    which is what tied a run to a container started for it. They are
    parameters now, so the API can index any bound project in its own
    process.
    """
    tree = trees.of(project)
    if not tree.available():
        raise Refusal(trees.unserved(project))

    if project_type is not None and project_type not in KNOWN_PROJECT_TYPES:
        LOG.warning(
            "type=%s is not one of %s; storing it anyway",
            project_type,
            ", ".join(sorted(KNOWN_PROJECT_TYPES)),
        )
    conn = get_db_connection()
    try:
        # Before anything else: every other table references this row, and a
        # name already claimed by a different checkout has to stop the run
        # rather than merge two codebases into one graph.
        with conn.cursor() as cursor:
            ensure_project(cursor, project, root_path, project_type)
            conn.commit()

        with conn.cursor() as cursor:
            selection = resolve(cursor, project)
        discovered = list(iter_project_files(tree, selection.ignore))
        with conn.cursor() as cursor:
            recorded = formats.record(cursor, project, tree, discovered)
            conn.commit()
        own_files = [one for one in discovered if is_own_code(one)]
        native_files = [one for one in discovered if not is_own_code(one)]
        LOG.info(
            "Indexing %d files of project %s from %s "
            "(%d via our code extractor, %d via our parsers)",
            len(discovered),
            project,
            root_path,
            len(own_files),
            len(native_files),
        )
        LOG.info(
            "Selection for %s: formats %s, ignore from %s",
            tree.where,
            " ".join(recorded) or "none",
            ", ".join(f"{level.origin} {level.name}" for level in selection.levels)
            or "no level",
        )

        # Every selected file the run leaves without a node of its own, and
        # why. Both producers add to it, and it is what the closing report
        # accounts for.
        gaps: dict[str, str] = {}

        # Read before either producer writes: what moved is measured against it.
        with conn.cursor() as cursor:
            previous = indexed_paths(cursor, project)
        conn.commit()

        nodes, edges, code_moved = index_own_code(
            conn, project, tree, own_files, discovered, gaps, fresh
        )
        LOG.info("code extractor: %d symbols written, %d edges", nodes, edges)

        clear_legacy_producer(conn, project)

        # Seeded with the code files so a relation leaving an infrastructure
        # file - a Dockerfile copying a module, a playbook naming a script -
        # resolves to the file node the code extractor already wrote, rather
        # than becoming an external placeholder next to it.
        known_files: set[str] = set(own_files)
        symbols: dict[str, list[str]] = {}
        all_entities: dict[str, list[dict[str, str]]] = {}
        entity_total = 0
        edge_total = 0
        failures = 0
        pruned = 0
        directories = 0
        reparsed: set[str] = set()
        referrers: set[str] = set()

        with conn.cursor() as cursor:
            for rel_path in native_files:
                content, reason = tree.read(rel_path)
                if content is None:
                    gaps[rel_path] = reason
                    continue

                parse_as = parse_name(tree, rel_path)
                revision = file_revision(parse_as or rel_path)
                current, file_hash = stored_current(
                    cursor, project, rel_path, content, revision
                )

                if current and not fresh:
                    entities = get_file_entities(cursor, project, rel_path)
                else:
                    # What points into this file loses its edges with the
                    # entities, so those files are linked again below.
                    if len(reparsed) < RELINK_ALL_ABOVE and rel_path in previous:
                        referrers |= files_linking_into(cursor, project, rel_path)
                    try:
                        entities = index_file(
                            cursor, project, rel_path, content, parse_as
                        )
                        upsert_file_hash(cursor, project, rel_path, file_hash, revision)
                    except Exception:
                        conn.rollback()
                        failures += 1
                        gaps[rel_path] = "failed to index"
                        LOG.exception("Failed to index %s", rel_path)
                        continue
                    conn.commit()
                    reparsed.add(rel_path)

                all_entities[rel_path] = entities
                known_files.add(rel_path)
                entity_total += len(entities)
                for entity in entities:
                    symbols.setdefault(entity["name"], []).append(
                        entity_node_id(rel_path, entity["name"])
                    )

            conn.commit()
            added = {
                one for one in discovered if one not in gaps and one not in previous
            }
            removed = previous - set(discovered)
            moved = bool(fresh or code_moved or reparsed or added or removed)
            if not moved:
                LOG.info("Nothing moved in %s: the graph is kept as it is", project)
                refresh_project_links(conn, cursor, project, tree, discovered, False)
            else:
                # A file added or gone can change what any relation resolves to.
                if fresh or added or removed or len(reparsed) >= RELINK_ALL_ABOVE:
                    relink = set(native_files)
                else:
                    relink = reparsed | referrers
                notes = NoteIndex(known_files)
                for rel_path in native_files:
                    if rel_path not in known_files or rel_path not in relink:
                        continue
                    content, _ = tree.read(rel_path)
                    if content is None:
                        continue
                    try:
                        edge_total += link_file(
                            cursor,
                            project,
                            rel_path,
                            content,
                            known_files,
                            symbols,
                            all_entities.get(rel_path, []),
                            parse_name(tree, rel_path),
                            notes,
                        )
                    except Exception:
                        conn.rollback()
                        failures += 1
                        LOG.exception("Failed to link %s", rel_path)
                        continue
                    conn.commit()

                # Files only read again: every step below reads the whole
                # project, so it is done for those files alone.
                narrow = not (fresh or code_moved or added or removed)
                try:
                    if narrow:
                        changed = sorted(reparsed)
                        directories = hierarchy.refresh_landings(
                            cursor, project, changed
                        )
                        refresh_file_summary_words(
                            cursor,
                            project,
                            changed,
                            sorted({hierarchy.parent_of(one) for one in changed}),
                        )
                    else:
                        gone = prune_missing_files(cursor, project, discovered)
                        pruned = gone + prune_orphans(cursor, project)
                        directories = hierarchy.rebuild(cursor, project)
                        refresh_summary_words(cursor, project)
                    conn.commit()
                except psycopg2.Error:
                    conn.rollback()
                    pruned = 0
                    directories = 0
                    LOG.exception("Failed to prune orphan nodes")

                refresh_project_links(conn, cursor, project, tree, discovered, True)

                # Clustering runs last, over what both producers wrote, so a
                # playbook and the module it deploys can share a community.
                try:
                    if narrow:
                        inherit_communities(cursor, project, sorted(reparsed))
                    else:
                        recluster(cursor, project)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    LOG.exception("Failed to cluster the graph")
                LOG.info(
                    "%s: %d file(s) read again, refreshed %s",
                    project,
                    len(reparsed),
                    "for them alone" if narrow else "over the whole project",
                )

        LOG.info(
            "Done with %s: %d files selected, %d with a node, %d entities, "
            "%d edges, %d directories, %d pruned, %d failures",
            project,
            len(discovered),
            len(discovered) - len(gaps),
            entity_total,
            edge_total,
            directories,
            pruned,
            failures,
        )
        if gaps:
            LOG.warning("%d selected files produced no node:", len(gaps))
            for rel_path, reason in sorted(gaps.items())[:GAP_REPORT_LIMIT]:
                LOG.warning("  %s (%s)", rel_path, reason)
            if len(gaps) > GAP_REPORT_LIMIT:
                LOG.warning("  ... and %d more", len(gaps) - GAP_REPORT_LIMIT)
        if moved:
            queue.wake_summaries(project)
        return {
            "files": len(discovered),
            "with_node": len(discovered) - len(gaps),
            "entities": entity_total,
            "edges": edge_total,
            "directories": directories,
            "pruned": pruned,
            "failures": failures,
            "gaps": len(gaps),
            "moved": int(moved),
        }
    finally:
        conn.close()

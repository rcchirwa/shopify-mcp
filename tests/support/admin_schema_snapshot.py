"""Generate and discover the Admin API schema snapshot the contract suite checks (Story 9.16).

Four pieces, shared by the offline contract test
(``tests/unit/shopify/test_admin_schema_contract.py``) and the live refresh
runner (``tests/live/test_admin_schema_snapshot.py``) so the two can never
disagree about which documents exist or how the snapshot is trimmed:

- :func:`discover_documents` sweeps every module under ``src/shopify_mcp`` for
  module-level UPPER_CASE string constants that hold a GraphQL operation, or
  that look like GraphQL but do not parse.
  Repo-wide by construction, never a file list: operations live outside
  ``shopify/queries`` too (``tools/media/_graphql.py``, ``client.py``).
- :func:`builder_documents` is the explicit registry for documents assembled at
  call time, which no constant sweep can see.
- :func:`scan_for_unseen_queries` reads the source and reports each string that
  looks like GraphQL and is in neither of the two.
- :func:`generate_sdl` trims a full introspected schema down to exactly what
  those documents reach, as deterministic SDL.

**Deprecated arguments and input fields must be in the introspection.** The
standard introspection query omits them unless ``input_value_deprecation=True``.
Leaving them out is what made ``productUpdate(input:)`` look removed on
2026-01 when it is only deprecated. Shopify still accepts it, and a snapshot
without it rejects it: a false drift report. :data:`INTROSPECTION_OPTIONS` is
the one place the runner reads its introspection flags from.
"""

import ast
import importlib
import re
from collections.abc import Collection, Iterable
from pathlib import Path
from typing import Any

from graphql import (
    GraphQLEnumType,
    GraphQLError,
    GraphQLInputObjectType,
    GraphQLInterfaceType,
    GraphQLNamedType,
    GraphQLObjectType,
    GraphQLScalarType,
    GraphQLSchema,
    GraphQLType,
    GraphQLUnionType,
    OperationDefinitionNode,
    TypeInfo,
    TypeInfoVisitor,
    Visitor,
    get_named_type,
    parse,
    type_from_ast,
    visit,
)
from graphql.language import (
    DirectiveNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    VariableDefinitionNode,
)
from graphql.type import specified_directives, specified_scalar_types
from graphql.utilities.print_schema import print_block, print_deprecated, print_input_value

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
SNAPSHOT_PATH = REPO_ROOT / "tests" / "unit" / "shopify" / "admin_schema_snapshot.graphql"

# Entry points: importing them starts or configures the server.
_EXCLUDED_MODULES = frozenset({"shopify_mcp.__main__", "shopify_mcp.server"})

INTROSPECTION_OPTIONS: dict[str, bool] = {
    "descriptions": False,
    "input_value_deprecation": True,
}

_SPECIFIED_DIRECTIVE_NAMES = frozenset(d.name for d in specified_directives)

_HEADER_RE = re.compile(r"^# api_version: (\S+)  captured: (\d{4}-\d{2}-\d{2})$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


# Any one of: a selection set (a brace, whitespace, then a name, a spread or a
# comment); a selection set inside another; a line that starts with a GraphQL
# keyword and has a brace after it. "Hello {name}" and "mutation failed" do not
# match. Other text with braces can match: that fails loudly, never silently.
_LOOKS_LIKE_GRAPHQL_RE = re.compile(
    r"\{\s+(?:\.\.\.|[#_A-Za-z])"
    r"|\{\s*[_A-Za-z][^{}]*\{"
    r"|^\s*(?:query|mutation|subscription|fragment)\b[^{]*\{",
    re.MULTILINE,
)


def _is_operation_document(text: str) -> bool:
    """True for an operation, and for text that looks like GraphQL but does not parse.

    A broken document is kept, not dropped: the contract suite then fails on it
    by name, and :func:`generate_sdl` refuses it (Story 10.135)."""
    try:
        document = parse(text)
    except GraphQLError:
        return _LOOKS_LIKE_GRAPHQL_RE.search(text) is not None
    return any(isinstance(d, OperationDefinitionNode) for d in document.definitions)


def _assigned_names(node: ast.stmt) -> set[str]:
    """The plain names that the statement ``node`` assigns, else an empty set."""
    if isinstance(node, ast.Assign):
        return {t.id for t in node.targets if isinstance(t, ast.Name)}
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return {node.target.id}
    return set()


def _module_level_assignments(path: Path) -> set[str]:
    """Names ASSIGNED at module level, i.e. defined here rather than imported.

    This is what dedupes re-exports: ``shopify/operations/*`` and ``tools/*``
    import the ``shopify/queries/*`` constants, so the same document is visible
    from up to three modules but is assigned in exactly one."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {name for node in tree.body for name in _assigned_names(node)}


def _module_name(path: Path, src_root: Path) -> str:
    parts = path.relative_to(src_root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _constant_documents(path: Path, module_name: str) -> dict[str, str]:
    """``{NAME: document}`` for each UPPER_CASE operation that one module assigns."""
    if module_name in _EXCLUDED_MODULES:
        return {}
    module = importlib.import_module(module_name)
    values = {
        name: getattr(module, name, None)
        for name in sorted(_module_level_assignments(path))
        if name.isupper()
    }
    return {
        name: value
        for name, value in values.items()
        if isinstance(value, str) and _is_operation_document(value)
    }


def discover_documents(src_root: Path = SRC_ROOT, package: str = "shopify_mcp") -> dict[str, str]:
    """Return ``{"<assigning module>.<NAME>": document}`` for every constant operation.

    One entry per distinct document text, labelled by the first module (in
    path order) that assigns it. Merely importing a constant is not assigning
    it, so a re-export never becomes the label; an in-package alias
    (``ALIAS = REAL``) is an assignment and can be. ``src_root`` must be on
    ``sys.path`` (it is for the installed package; the synthetic-module test
    prepends its ``tmp_path``).

    A constant with a syntax error is returned too, so that the contract suite
    fails on it by name. If the constant is a fragment, the entry has the name of
    the fragment. A broken text that no longer looks like GraphQL (for example,
    cut before its first brace) is not returned. If the constant is one of those
    that ``_DOCUMENT_FLOOR`` counts, that check fails, without the name; a new
    constant in this state is not reported here.

    This function does not see a document written as a literal in a call, held in
    a local variable, assigned by tuple unpacking, inside ``if``/``try``, to a
    non-UPPER_CASE name, as a class attribute or dict value, or assembled at call
    time outside :func:`builder_documents` (a builder that is not named
    ``_build_*``, or is not in ``shopify.queries``).
    :func:`scan_for_unseen_queries` reports each of these forms (Story 10.136),
    and its docstring lists what stays unseen."""
    by_text: dict[str, str] = {}
    for path in sorted((src_root / package).rglob("*.py")):
        module_name = _module_name(path, src_root)
        for name, value in _constant_documents(path, module_name).items():
            by_text.setdefault(value, f"{module_name}.{name}")
    return {label: text for text, label in by_text.items()}


def scan_for_unseen_queries(
    src_root: Path = SRC_ROOT,
    package: str = "shopify_mcp",
    builders: Collection[str] | None = None,
) -> tuple[set[str], list[str]]:
    """Return the constant documents that the scan read, and a problem for each unseen query.

    The scan reads each string literal in the source, by position (Story
    10.136). A literal that looks like GraphQL is a problem, with its file and
    line, unless it is:

    - a docstring, or another string that is a statement by itself;
    - in the assignment of a constant that :func:`discover_documents` checks, and
      part of the text of that constant. Code that changes the literal (for
      example ``textwrap.dedent``) makes it a problem: assign the plain text;
    - in a builder in ``builders`` (``<module>.<function>``, by default those in
      :func:`builder_documents`): the suite checks its output. A literal that
      the registered variants do not use is not reported. The exception does not
      include a helper that the builder calls.

    Not seen:

    - a query of which no literal looks like GraphQL alone: ``"query " + body``,
      or small parts in ``%``, ``str.format``, ``"".join`` or an f-string;
    - a query that code makes from a checked constant (``QUERY.replace(...)``,
      ``QUERY + more``), and a valid fragment that is written alone;
    - a query that is read from a file, or is a bytes literal.

    ``FakeClient.execute`` checks such a query when a test sends it (Story
    10.135)."""
    if builders is None:
        builders = {label.partition("[")[0] for label in builder_documents()}
    seen: set[str] = set()
    unseen: list[str] = []
    for path in sorted((src_root / package).rglob("*.py")):
        module_name = _module_name(path, src_root)
        constants = _constant_documents(path, module_name)
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        ignored = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        text_of: dict[int, str] = {}
        for statement in tree.body:
            if (
                isinstance(statement, ast.FunctionDef)
                and f"{module_name}.{statement.name}" in builders
            ):
                ignored.update(id(node) for node in ast.walk(statement))
            for name in _assigned_names(statement) & constants.keys():
                seen.add(constants[name])
                text_of.update((id(node), constants[name]) for node in ast.walk(statement))
        problems: set[int] = set()  # the parts of an f-string can share one line
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if id(node) in ignored or not _is_operation_document(node.value):
                continue
            if node.value not in text_of.get(id(node), ""):
                problems.add(node.lineno)
        where = path.relative_to(src_root).as_posix()
        lines = source.split("\n")
        unseen.extend(f"{where}:{n}: {lines[n - 1].strip()}" for n in sorted(problems))
    return seen, unseen


def builder_documents() -> dict[str, str]:
    """The documents built at call time, labelled ``<module>.<builder>[<variant>]``.

    Every module-level ``_build_*`` function in ``shopify_mcp.shopify.queries``
    must appear here; the contract suite fails on one that does not."""
    from shopify_mcp.shopify.queries import catalog_hygiene as q

    documents: dict[str, str] = {}
    for builder in (
        q._build_get_product_metafields_query,
        q._build_get_product_and_variant_metafields_query,
        q._build_get_product_variant_metafields_page_query,
    ):
        for mode in ("keys", "namespace", "none"):
            documents[f"{builder.__module__}.{builder.__name__}[{mode}]"] = builder(mode)

    # One document covering both resolution shapes the builder can emit.
    batch, _variables = q._build_batch_resolve_query(
        [
            {"mode": "gid", "gid": "gid://shopify/Metafield/1"},
            {
                "mode": "triple",
                "ownerId": "gid://shopify/Product/1",
                "ownerType": "PRODUCT",
                "namespace": "custom",
                "key": "k",
            },
        ]
    )
    batch_builder = q._build_batch_resolve_query
    documents[f"{batch_builder.__module__}.{batch_builder.__name__}[gid+triple]"] = batch
    return documents


def all_documents() -> dict[str, str]:
    """Every operation the package can send: constants plus builder outputs."""
    return {**discover_documents(), **builder_documents()}


# ---------------------------------------------------------------------------
# Snapshot header
# ---------------------------------------------------------------------------


def render_snapshot(api_version: str, captured: str, body: str) -> str:
    """The committed file: a header naming the SERVED version and capture date, then the SDL."""
    return (
        "# Trimmed Admin GraphQL API schema. GENERATED: do not hand-edit.\n"
        f"# api_version: {api_version}  captured: {captured}\n"
        "# Refresh: REFRESH_ADMIN_SCHEMA_SNAPSHOT=1 pytest tests/live/test_admin_schema_snapshot.py\n"
        "# (see README, 'Refreshing the Admin API schema snapshot').\n"
        "\n" + body
    )


def read_snapshot_header(text: str) -> tuple[str, str]:
    """Return ``(api_version, captured_date)`` from a snapshot's header."""
    match = _HEADER_RE.search(text)
    if match is None:
        raise ValueError("snapshot has no '# api_version: …  captured: …' header line")
    return match.group(1), match.group(2)


def snapshot_body(text: str) -> str:
    """The snapshot with its header removed: the part :func:`generate_sdl` produces."""
    lines = text.splitlines(keepends=True)
    while lines and (lines[0].startswith("#") or lines[0] == "\n"):
        lines.pop(0)
    return "".join(lines)


# ---------------------------------------------------------------------------
# SDL generation
# ---------------------------------------------------------------------------


class _Reach:
    """What a set of documents reaches in a schema."""

    def __init__(self, schema: GraphQLSchema) -> None:
        self.schema = schema
        self.types: set[str] = set()
        self.fields: dict[str, set[str]] = {}
        self.directives: set[str] = set()
        # (enclosing type, type condition) for every fragment spread.
        self.spreads: set[tuple[str, str]] = set()

    def add_type(self, type_: GraphQLType) -> None:
        named = get_named_type(type_)
        if named.name in self.types:
            return
        self.types.add(named.name)
        if isinstance(named, GraphQLInputObjectType):
            # Input objects in full: a coerced payload is checked against the
            # real field set, never a placeholder.
            for field in named.fields.values():
                self.add_type(field.type)

    def add_field(self, parent: GraphQLNamedType, name: str) -> bool:
        assert isinstance(parent, (GraphQLObjectType, GraphQLInterfaceType))
        selected = self.fields.setdefault(parent.name, set())
        if name in selected:
            return False
        selected.add(name)
        self.add_type(parent)
        field = parent.fields[name]
        self.add_type(field.type)
        for arg in field.args.values():
            self.add_type(arg.type)
        return True


class _Collector(Visitor):
    def __init__(
        self, reach: _Reach, type_info: TypeInfo, fragments: dict[str, FragmentDefinitionNode]
    ) -> None:
        super().__init__()
        self.reach = reach
        self.type_info = type_info
        self.fragments = fragments

    def enter_field(self, node: FieldNode, *_args: Any) -> None:
        parent = self.type_info.get_parent_type()
        if node.name.value.startswith("__") or parent is None:
            return
        if self.type_info.get_field_def() is None:
            return  # not in the schema: left out, so the contract test reports it
        self.reach.add_field(parent, node.name.value)

    def enter_variable_definition(self, node: VariableDefinitionNode, *_args: Any) -> None:
        type_ = type_from_ast(self.reach.schema, node.type)
        if type_ is not None:
            self.reach.add_type(type_)

    def enter_inline_fragment(self, node: InlineFragmentNode, *_args: Any) -> None:
        self._type_condition()
        if node.type_condition is not None:
            self._spread(node.type_condition.name.value)

    def enter_fragment_spread(self, node: FragmentSpreadNode, *_args: Any) -> None:
        fragment = self.fragments.get(node.name.value)
        if fragment is not None:
            self._spread(fragment.type_condition.name.value)

    def enter_fragment_definition(self, node: FragmentDefinitionNode, *_args: Any) -> None:
        self._type_condition()

    def enter_directive(self, node: DirectiveNode, *_args: Any) -> None:
        directive = self.reach.schema.get_directive(node.name.value)
        if directive is None or directive.name in _SPECIFIED_DIRECTIVE_NAMES:
            return
        self.reach.directives.add(directive.name)
        for arg in directive.args.values():
            self.reach.add_type(arg.type)

    def _type_condition(self) -> None:
        type_ = self.type_info.get_type()
        if type_ is not None:
            self.reach.add_type(type_)

    def _spread(self, condition: str) -> None:
        parent = self.type_info.get_parent_type()
        if parent is not None and self.reach.schema.get_type(condition) is not None:
            self.reach.spreads.add((parent.name, condition))


def _placeholder_field(type_: GraphQLObjectType | GraphQLInterfaceType) -> str:
    """A field for a type reached only as a container (no field selected on it).

    SDL forbids an object or interface with no fields. ``id`` if it exists,
    else the first scalar/enum field by name, so the fill never pulls in a new
    type that would itself need filling."""
    if "id" in type_.fields:
        return "id"
    for name in sorted(type_.fields):
        if isinstance(
            get_named_type(type_.fields[name].type), (GraphQLScalarType, GraphQLEnumType)
        ):
            return name
    return sorted(type_.fields)[0]


def _close(reach: _Reach) -> None:
    """Grow the reach until it is a valid schema on its own.

    Repeats until nothing changes: an implementing type carries every field
    selected on an interface it implements; a union keeps at least one member;
    an object or interface keeps at least one field; and a spread from one
    abstract type into another keeps an object type that links them, or the
    trimmed schema would report the spread as impossible."""
    schema = reach.schema
    changed = True
    while changed:
        changed = False
        for parent_name, condition_name in sorted(reach.spreads):
            parent, condition = schema.get_type(parent_name), schema.get_type(condition_name)
            abstract = (GraphQLInterfaceType, GraphQLUnionType)
            if not (isinstance(parent, abstract) and isinstance(condition, abstract)):
                continue
            linking = sorted(
                {t.name for t in schema.get_possible_types(parent)}
                & {t.name for t in schema.get_possible_types(condition)}
            )
            if linking and not reach.types.intersection(linking):
                linking_type = schema.get_type(linking[0])
                assert linking_type is not None
                reach.add_type(linking_type)
                changed = True
        for name in sorted(reach.types):
            type_ = schema.get_type(name)
            if isinstance(type_, GraphQLUnionType):
                if not any(member.name in reach.types for member in type_.types):
                    reach.add_type(sorted(type_.types, key=lambda t: t.name)[0])
                    changed = True
            elif isinstance(type_, (GraphQLObjectType, GraphQLInterfaceType)):
                if not reach.fields.get(name):
                    changed |= reach.add_field(type_, _placeholder_field(type_))
                for interface in type_.interfaces:
                    if interface.name not in reach.types:
                        continue
                    for field in sorted(reach.fields.get(interface.name, ())):
                        changed |= reach.add_field(type_, field)


def _print_args(args: dict[str, Any]) -> str:
    if not args:
        return ""
    return "(" + ", ".join(print_input_value(name, arg) for name, arg in args.items()) + ")"


def _print_type(reach: _Reach, type_: GraphQLNamedType) -> str:
    if isinstance(type_, GraphQLScalarType):
        return f"scalar {type_.name}"
    if isinstance(type_, GraphQLEnumType):
        values = [
            f"  {name}{print_deprecated(type_.values[name].deprecation_reason)}"
            for name in sorted(type_.values)
        ]
        return f"enum {type_.name}" + print_block(values)
    if isinstance(type_, GraphQLInputObjectType):
        fields = [
            f"  {print_input_value(name, type_.fields[name])}" for name in sorted(type_.fields)
        ]
        return f"input {type_.name}" + print_block(fields)
    if isinstance(type_, GraphQLUnionType):
        members = sorted(m.name for m in type_.types if m.name in reach.types)
        return f"union {type_.name} = " + " | ".join(members)
    assert isinstance(type_, (GraphQLObjectType, GraphQLInterfaceType))
    keyword = "type" if isinstance(type_, GraphQLObjectType) else "interface"
    interfaces = sorted(i.name for i in type_.interfaces if i.name in reach.types)
    implements = f" implements {' & '.join(interfaces)}" if interfaces else ""
    fields = []
    for name in sorted(reach.fields[type_.name]):
        field = type_.fields[name]
        fields.append(
            f"  {name}{_print_args(field.args)}: {field.type}"
            f"{print_deprecated(field.deprecation_reason)}"
        )
    return f"{keyword} {type_.name}{implements}" + print_block(fields)


def generate_sdl(schema: GraphQLSchema, documents: Iterable[str]) -> str:
    """Trim ``schema`` to what ``documents`` reach and print it as SDL.

    Kept: every selected (type, field) with its FULL argument signature
    (deprecated arguments included); every input object reached, with all its
    fields; enums in full; only the union members and interfaces that are
    themselves reached; custom directives the documents use. Types, fields,
    enum values and input fields are sorted by name; arguments keep schema
    order. Regenerating from an unchanged schema is a byte-identical no-op. The
    header is not part of this output."""
    reach = _Reach(schema)
    for root in (schema.query_type, schema.mutation_type):
        if root is not None:
            reach.add_type(root)
    for text in documents:
        document = parse(text)
        fragments = {
            d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)
        }
        type_info = TypeInfo(schema)
        visit(document, TypeInfoVisitor(type_info, _Collector(reach, type_info, fragments)))
    _close(reach)

    blocks = []
    roots = [("query", schema.query_type), ("mutation", schema.mutation_type)]
    blocks.append(
        "schema" + print_block([f"  {op}: {root.name}" for op, root in roots if root is not None])
    )
    for name in sorted(reach.directives):
        directive = schema.get_directive(name)
        assert directive is not None
        repeatable = " repeatable" if directive.is_repeatable else ""
        locations = " | ".join(location.name for location in directive.locations)
        blocks.append(f"directive @{name}{_print_args(directive.args)}{repeatable} on {locations}")
    for name in sorted(reach.types):
        if name in specified_scalar_types:
            continue
        type_ = schema.get_type(name)
        assert type_ is not None
        blocks.append(_print_type(reach, type_))
    return "\n\n".join(blocks) + "\n"

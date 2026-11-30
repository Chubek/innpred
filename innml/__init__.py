"""Compile declarative InnML documents through libstone's S-expression reader."""
from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ._reader import InnMLError, Node, Span, parse

_KINDS = {"profile", "market", "occupancy", "history"}
_SECTIONS = {"source", "forecast", "schedule", "paths", "model", "triggers"}
_MAX_BYTES = 1024 * 1024
_MAX_TOTAL_BYTES = 16 * _MAX_BYTES
_MAX_FILES = 128
_MAX_IMPORTS = 1024
_MAX_IMPORT_DEPTH = 32
_MAX_VISITS = 250_000
_MAX_VALUE_DEPTH = 256
_MAX_BINDING_CHAIN = 128
_MAX_EXPANSION = 8 * _MAX_BYTES
_MAX_INTEGER_BITS = 4096
_MAX_INTEGER_DIGITS = 1234  # Maximum decimal length of a 4,096-bit integer.
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_DURATION = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
_DECLARATIONS = {"define", "import", "export"}


class Symbol(str):
    """An unquoted atom from libstone (retained for compatibility)."""


@dataclass(frozen=True)
class Compilation:
    kind: str
    data: dict
    dependencies: tuple[tuple[Path, Path], ...]
    composed: bool
    locations: dict[tuple[str | int, ...], Span]


def _error(code, span, message, related=()):
    return InnMLError(code=code, span=span, message=message, related=related)


def _related(exc, message, span):
    if any(existing == span for _, existing in exc.related):
        return exc
    return InnMLError(exc.code, exc.span, exc.message,
                      (*exc.related, (message, span)))


def _origin(path):
    return Span(path=path, start=0, end=0, line=1, column=1)


def _items(node):
    return node.value if node.kind == "list" else ()


def _named(node, where, field=False):
    items = _items(node)
    if not items or (items[0].kind != "atom" and not (field and items[0].kind == "quoted")):
        raise _error("invalid_field" if field else "invalid_form", node.span,
                     f"{where} requires {'a field name' if field else 'a named form'}")
    return items[0], items[1:]


def _name(node, label):
    if node.kind != "atom" or not _NAME.fullmatch(node.value):
        raise _error("invalid_name", node.span, f"invalid {label}; expected a bare identifier")
    return node.value


@dataclass(frozen=True, slots=True)
class _Value:
    # A compact DAG: sharing evaluated definitions never shares mutable output.
    data: object
    span: Span
    size: int
    nodes: int
    depth: int
    reference: bool = False


@dataclass(slots=True)
class _Binding:
    name: Node
    expression: Node
    value: _Value | None = None
    active: bool = False


@dataclass(slots=True)
class _Document:
    kind: str
    value: _Value
    bindings: dict[str, _Binding]
    composed: bool
    import_depth: int


@dataclass(slots=True)
class _Scope:
    bindings: dict[str, _Binding]
    aliases: dict[str, tuple[_Document, Span]]


def _scalar(data, span, depth=1):
    if isinstance(data, str):
        size = len(data.encode("utf-8"))
    elif type(data) is int:
        if data.bit_length() > _MAX_INTEGER_BITS:
            raise _error("number_limit", span, "integer exceeds the numeric size limit")
        size = (data.bit_length() + 7) // 8
    else:
        size = 0
    return _Value(data, span, size + 64, 1, depth)


def _check_value(size, depth, span):
    if depth > _MAX_VALUE_DEPTH:
        raise _error("value_depth", span, "value or binding chain is too deeply nested")
    if size > _MAX_EXPANSION:
        raise _error("expansion_limit", span, "expanded values exceed the compilation size limit")


def _collection(data, span):
    # Account for repeated trees, UTF-8 text and keys, and a location-path
    # component for each descendant. Check before constructing Python output.
    size, nodes, depth = 64, 1, 1
    children = data.items() if isinstance(data, dict) else ((None, item) for item in data)
    for key, child in children:
        size += child.size + 8 * child.nodes
        if key is not None:
            size += len(key.encode("utf-8"))
        nodes += child.nodes
        depth = max(depth, child.depth + 1)
        _check_value(size, depth, child.span)
    return _Value(data, span, size, nodes, depth)


def _materialize(value, locations, path=(), reference=None):
    span = value.span if reference is None else reference
    locations[path] = span
    if value.reference:
        reference = span
    if isinstance(value.data, dict):
        return {key: _materialize(child, locations, (*path, key), reference)
                for key, child in value.data.items()}
    if isinstance(value.data, tuple):
        return [_materialize(child, locations, (*path, i), reference)
                for i, child in enumerate(value.data)]
    return value.data


class _Compiler:
    def __init__(self):
        self.cache = {}
        self.dependencies = {}
        self.import_stack = {}
        self.binding_stack = []
        self.visits = 0
        self.imports = 0
        self.source_bytes = 0

    def visit(self, node):
        self.visits += 1
        if self.visits > _MAX_VISITS:
            raise _error("work_limit", node.span, "compilation exceeds the evaluation work limit")

    def canonical(self, path, span):
        try:
            return path.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise _error("source_path", span, f"cannot resolve {str(path)!r}: {exc}") from exc

    def read(self, path, incoming):
        span = incoming or _origin(path)
        remaining = _MAX_TOTAL_BYTES - self.source_bytes
        if remaining <= 0:
            raise _error("import_limit", span, "compilation exceeds the total source byte limit")
        code = "import_io" if incoming else "source_io"
        try:
            # O_NONBLOCK keeps a FIFO or device from blocking a compilation;
            # only regular files are accepted as InnML sources.
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise _error(code, span, f"{str(path)!r} is not a regular file")
                with os.fdopen(descriptor, "rb") as stream:
                    descriptor = -1
                    source = stream.read(min(_MAX_BYTES, remaining) + 1)
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
        except (OSError, ValueError) as exc:
            if isinstance(exc, InnMLError):
                raise
            raise _error(code, span, f"cannot read {str(path)!r}: {exc}") from exc
        if len(source) > _MAX_BYTES:
            raise _error("source_limit", span, "document exceeds 1 MiB")
        self.source_bytes += len(source)
        if self.source_bytes > _MAX_TOTAL_BYTES:
            raise _error("import_limit", span, "compilation exceeds the total source byte limit")
        return parse(source, path)

    def reference(self, node, args, scope, depth):
        if len(args) != 1 or args[0].kind != "atom":
            raise _error("invalid_ref", node.span, "ref requires one bare name or alias.name")
        target = args[0]
        parts = target.value.split(".", 2)
        if len(parts) > 2 or any(not _NAME.fullmatch(part) for part in parts):
            raise _error("invalid_ref", target.span, "ref requires a bare name or alias.name")
        if len(parts) == 1:
            binding = scope.bindings.get(parts[0])
            if binding is None:
                raise _error("unknown_name", target.span, f"unknown binding {target.value!r}")
            value = self.binding(binding, scope, node.span, depth + 1)
        else:
            alias, name = parts
            if alias not in scope.aliases:
                raise _error("unknown_alias", target.span, f"unknown import alias {alias!r}")
            module, alias_span = scope.aliases[alias]
            value = module.value.data.get(name)
            if value is None:
                private = module.bindings.get(name)
                related = [("import alias declared here", alias_span)]
                if private is not None:
                    related.append(("private binding defined here", private.name.span))
                    raise _error("unexported_name", target.span,
                                 f"module {alias!r} does not export {name!r}", related)
                raise _error("unknown_export", target.span,
                             f"module {alias!r} has no binding {name!r}", related)
        total_depth = depth + value.depth - 1
        _check_value(value.size, total_depth, node.span)
        return _Value(value.data, node.span, value.size, value.nodes, value.depth, True)

    def binding(self, binding, scope, use, depth=1):
        if binding.active:
            related = []
            for active, span in self.binding_stack:
                if active is binding or related:
                    related.append((f"binding {active.name.value!r} defined here", active.name.span))
                    if span != active.name.span:
                        related.append((f"binding {active.name.value!r} referenced here", span))
            raise _error("binding_cycle", use, f"cyclic reference to {binding.name.value!r}", related)
        if binding.value is None:
            if len(self.binding_stack) >= _MAX_BINDING_CHAIN:
                raise _error("value_depth", use, "binding chain is too deep")
            binding.active = True
            self.binding_stack.append((binding, use))
            try:
                # Carry the traversal depth through forward references: a
                # chain of shallow forms must not exhaust the Python stack.
                binding.value = self.expression(binding.expression, scope, depth)
            finally:
                self.binding_stack.pop()
                binding.active = False
        return binding.value

    def expression(self, node, scope, depth=1):
        self.visit(node)
        _check_value(0, depth, node.span)
        if node.kind == "list":
            head, args = _named(node, "value")
            name = head.value
            if name == "ref":
                return self.reference(node, args, scope, depth)
            if name == "list":
                children = []
                for item in args:
                    children.append(self.expression(item, scope, depth + 1))
                return _collection(tuple(children), node.span)
            if name == "record":
                return self.fields(args, scope, node.span, "record", depth + 1)
            if name in _DURATION:
                if len(args) == 1:
                    count = self.expression(args[0], scope, depth + 1)
                    if type(count.data) is int and count.data >= 0:
                        _check_value(0, count.depth + 1, node.span)
                        return _scalar(count.data * _DURATION[name], node.span, count.depth + 1)
                raise _error("invalid_duration", node.span,
                             f"{name} requires one nonnegative integer")
            raise _error("invalid_value", head.span, f"invalid value form {name!r}")
        text = node.value
        if node.kind == "atom":
            if text in ("true", "false", "null"):
                return _scalar({"true": True, "false": False, "null": None}[text], node.span)
            if _NUMBER.fullmatch(text):
                integer = not any(c in text for c in ".eE")
                if integer and len(text.removeprefix("-")) > _MAX_INTEGER_DIGITS:
                    raise _error("number_limit", node.span, "integer exceeds the numeric size limit")
                try:
                    number = int(text) if integer else float(text)
                except (ValueError, OverflowError) as exc:
                    raise _error("number_limit", node.span, "number is too large") from exc
                if isinstance(number, float) and not math.isfinite(number):
                    raise _error("invalid_number", node.span, "requires a finite number")
                return _scalar(number, node.span)
        return _scalar(text, node.span)

    def fields(self, forms, scope, span, where, depth=1):
        result = {}
        names = {}
        for form in forms:
            self.visit(form)
            key, args = _named(form, where, field=True)
            name = key.value
            if name in names:
                raise _error("duplicate_field", key.span, f"{where}.{name} is repeated",
                             [("first field declared here", names[name])])
            if len(args) != 1:
                raise _error("field_arity", form.span, f"{where}.{name} requires one value")
            names[name] = key.span
            result[name] = self.expression(args[0], scope, depth)
        return _collection(result, span)

    def declarations(self, forms, kind):
        bindings, imports, exports, body = {}, {}, {}, []
        for form in forms:
            self.visit(form)
            items = _items(form)
            name = items[0].value if items and items[0].kind == "atom" else None
            if name not in _DECLARATIONS or (kind != "module" and len(items) == 2):
                if kind == "module":
                    raise _error("module_form", form.span, "module requires define, import or export")
                body.append(form)
                continue
            head, *args = items
            if name == "export" and kind != "module":
                raise _error("export_outside_module", head.span, "export is only allowed in a module")
            if body:
                raise _error("late_declaration", head.span,
                             f"{name} declarations must precede document fields or sections")
            if name == "define":
                if len(args) != 2:
                    raise _error("invalid_define", form.span, "define requires a name and a value")
                key = _name(args[0], "binding name")
                if key in bindings:
                    raise _error("duplicate_binding", args[0].span, f"binding {key!r} is repeated",
                                 [("first binding defined here", bindings[key].name.span)])
                bindings[key] = _Binding(args[0], args[1])
            elif name == "import":
                if len(args) != 3 or args[0].kind != "quoted" or (
                        args[1].kind != "atom" or args[1].value != "as"):
                    raise _error("invalid_import", form.span, 'import requires ("relative path" as alias)')
                key = _name(args[2], "import alias")
                if key in imports:
                    raise _error("duplicate_alias", args[2].span, f"import alias {key!r} is repeated",
                                 [("first alias declared here", imports[key][1].span)])
                imports[key] = args[0], args[2]
            else:
                if not args:
                    raise _error("invalid_export", form.span, "export requires at least one name")
                for item in args:
                    self.visit(item)
                    key = _name(item, "export name")
                    if key in exports:
                        raise _error("duplicate_export", item.span, f"export {key!r} is repeated",
                                     [("first export declared here", exports[key].span)])
                    exports[key] = item
        return bindings, imports, exports, body

    def profile(self, body, scope, span):
        sections, names = {}, {}
        for form in body:
            head, fields = _named(form, "profile")
            name = head.value
            if name not in _SECTIONS:
                raise _error("unknown_section", head.span, f"unknown profile section {name!r}")
            if name in names:
                raise _error("duplicate_section", head.span, f"profile section {name!r} is repeated",
                             [("first section declared here", names[name])])
            names[name] = head.span
            sections[name] = self.fields(fields, scope, form.span, name)
        return _collection(sections, span)

    def import_module(self, importer, node):
        self.imports += 1
        if self.imports > _MAX_IMPORTS:
            raise _error("import_limit", node.span, "compilation exceeds the import count limit")
        relative = Path(node.value)
        if not node.value or relative.is_absolute() or "\0" in node.value:
            raise _error("invalid_import_path", node.span, "import path must be nonempty and relative")
        path = self.canonical(importer.parent / relative, node.span)
        self.dependencies.setdefault((importer, path), None)
        try:
            return self.document(path, expected="module", incoming=node.span)
        except InnMLError as exc:
            raise _related(exc, f"imported {str(path)!r} here", node.span) from exc

    def document(self, path, expected=None, *, allow_module=True, incoming=None):
        if path in self.import_stack:
            related = [(f"imported {active}", span)
                       for active, span in self.import_stack.items() if span is not None]
            raise _error("import_cycle", incoming, f"cyclic import of {str(path)!r}", related)
        cached = self.cache.get(path)
        if len(self.import_stack) + (cached.import_depth if cached else 0) > _MAX_IMPORT_DEPTH:
            raise _error("import_depth", incoming, "modules are nested too deeply")
        if cached is not None:
            return cached
        if len(self.cache) + len(self.import_stack) >= _MAX_FILES:
            raise _error("import_limit", incoming, "compilation exceeds the file count limit")
        self.import_stack[path] = incoming
        try:
            root = self.read(path, incoming)
            head, forms = _named(root, "document")
            kind = head.value
            known_kinds = _KINDS | {"module"} if allow_module else _KINDS
            if kind not in known_kinds or (expected is not None and kind != expected):
                related = [("import requested here", incoming)] if incoming else ()
                raise _error("wrong_kind", head.span,
                             f"expected {expected or ', '.join(sorted(known_kinds))}, got {kind}",
                             related)
            bindings, imports, exports, body = self.declarations(forms, kind)
            scope = _Scope(bindings, {})
            import_depth = 0
            for alias, (node, alias_node) in imports.items():
                module = self.import_module(path, node)
                scope.aliases[alias] = module, alias_node.span
                import_depth = max(import_depth, module.import_depth + 1)
            for binding in bindings.values():
                self.binding(binding, scope, binding.name.span)
            if kind == "module":
                values = {}
                for key, item in exports.items():
                    binding = bindings.get(key)
                    if binding is None:
                        raise _error("unknown_export", item.span, f"cannot export undefined binding {key!r}")
                    values[key] = binding.value
                value = _collection(values, root.span)
            elif kind == "profile":
                value = self.profile(body, scope, root.span)
            else:
                value = self.fields(body, scope, root.span, kind)
            result = _Document(kind, value, bindings, bool(bindings or imports), import_depth)
            self.cache[path] = result
            return result
        finally:
            del self.import_stack[path]


def _compile(path, expected, allow_module):
    compiler = _Compiler()
    path = Path(path)
    canonical = compiler.canonical(path, _origin(path.absolute()))
    result = compiler.document(canonical, expected, allow_module=allow_module)
    locations = {}
    data = _materialize(result.value, locations)
    return Compilation(result.kind, data, tuple(compiler.dependencies), result.composed, locations)


def compile_document(path: str | Path, expected: str | None = None) -> Compilation:
    """Compile a document (or module) with invocation-local source and binding caches."""
    return _compile(path, expected, allow_module=True)


def load_document(path: str | Path, expected: str | None = None) -> dict:
    """Read a typed data document without domain checks or data-path normalization."""
    return _compile(path, expected, allow_module=False).data


def _quote(text):
    return '"' + (text.replace('\\', '\\\\').replace('"', '\\"')
                  .replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t')) + '"'


def _field_text(data):
    return " ".join(f"({_quote(k)} {_value_text(v)})" for k, v in data.items())


def _value_text(value):
    if isinstance(value, dict):
        return "(record " + _field_text(value) + ")"
    if isinstance(value, list):
        return "(list " + " ".join(map(_value_text, value)) + ")"
    if isinstance(value, str):
        return _quote(value)
    return json.dumps(value, allow_nan=False)


def dump_document(kind: str, data: dict) -> str:
    """Encode a compiled document using canonical literal values."""
    if kind not in _KINDS or not isinstance(data, dict):
        raise ValueError("invalid InnML document")
    if kind == "profile":
        if any(k not in _SECTIONS or not isinstance(v, dict) for k, v in data.items()):
            raise ValueError("invalid profile section")
        body = "\n  ".join(f"({k} {_field_text(v)})" for k, v in data.items())
    else:
        body = _field_text(data)
    return f"({kind}\n  {body})\n"

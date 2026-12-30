"""Zero-``exec`` static AST decoding for ``pycodify``-formatted Python modules.

Evaluates literal constants, containers, ``Path`` divisions (``path_root / 'sub'``),
``Enum`` attribute accesses, local variable bindings, and whitelisted constructor
calls discovered recursively from ``SourceDocument`` field type annotations.
"""

from __future__ import annotations

import ast
import inspect
import sys
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import fields, is_dataclass
from enum import EnumMeta as EnumType
from functools import singledispatch
from operator import attrgetter
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Annotated, ClassVar, Union, get_args, get_origin, get_type_hints

_SAFE_BUILTIN_CONSTRUCTORS: dict[str, Callable[..., object]] = {
    "Path": Path,
    "PurePosixPath": PurePosixPath,
    "PureWindowsPath": PureWindowsPath,
    "dict": dict,
    "frozenset": frozenset,
    "list": list,
    "set": set,
    "slice": slice,
    "tuple": tuple,
}


class StaticDecodeError(ValueError):
    """Raised when a Python module contains unsupported or unapproved AST nodes."""


def _is_replacing_subclass(candidate: object, current: type, root_base: type) -> bool:
    if not inspect.isclass(candidate):
        return False
    return candidate is not current and issubclass(candidate, root_base)


def _lookup_qualname(module_name: str, qualname: str) -> object:
    target: object = sys.modules.get(module_name)
    for part in qualname.split("."):
        target = getattr(target, part, None)
    return target


def _same_class_slot_target(left: type, right: type) -> bool:
    return left is not right and (left.__module__, left.__qualname__) == (
        right.__module__,
        right.__qualname__,
    )


def _is_ghost_subclass(subclass: type, siblings: list[type], root_base: type) -> bool:
    if ".<locals>." not in subclass.__qualname__:
        live = _lookup_qualname(subclass.__module__, subclass.__qualname__)
        if _is_replacing_subclass(live, subclass, root_base):
            return True
    if "__slots__" in subclass.__dict__:
        return False
    return any(
        "__slots__" in other.__dict__ and _same_class_slot_target(other, subclass)
        for other in siblings
    )


def _iter_live_subclasses(base: type) -> Iterable[type]:
    seen: set[type] = set()
    pending: list[type] = list(base.__subclasses__())
    all_seen: list[type] = list(pending)
    while pending:
        sub = pending.pop(0)
        if sub in seen:
            continue
        seen.add(sub)
        children: list[type] = list(sub.__subclasses__())
        pending.extend(children)
        all_seen.extend(children)
        if not _is_ghost_subclass(sub, all_seen, base):
            yield sub


def _walk_generic_type(tp: object, walk: Callable[[object], None]) -> bool:
    origin = get_origin(tp)
    if origin is ClassVar:
        return True
    if origin is Annotated:
        args = get_args(tp)
        if args:
            walk(args[0])
        return True
    if bool(origin) or origin is Union:
        for arg in get_args(tp):
            walk(arg)
        return True
    return False


@singledispatch
def _register_type_entry(
    tp: object, symbols: dict[str, object], walk: Callable[[object], None]
) -> None:
    del symbols
    _walk_generic_type(tp, walk)


@_register_type_entry.register(types.UnionType)
def _(tp: types.UnionType, symbols: dict[str, object], walk: Callable[[object], None]) -> None:
    del symbols
    for arg in get_args(tp):
        walk(arg)


@_register_type_entry.register(EnumType)
def _(tp: EnumType, symbols: dict[str, object], walk: Callable[[object], None]) -> None:
    del walk
    symbols[tp.__name__] = tp


def _walk_callable_hints(fn: object, walk: Callable[[object], None]) -> None:
    if not inspect.isfunction(fn):
        return
    try:
        init_hints: Mapping[str, object] = get_type_hints(fn, include_extras=True)
    except (NameError, TypeError, AttributeError, ValueError):
        try:
            init_hints = fn.__annotations__
        except (NameError, TypeError, AttributeError, ValueError):
            return
    for param_name, param_tp in init_hints.items():
        if param_name != "return":
            walk(param_tp)


@_register_type_entry.register(type)
def _(tp: type, symbols: dict[str, object], walk: Callable[[object], None]) -> None:
    if _walk_generic_type(tp, walk):
        return
    if tp.__module__ == "builtins" or issubclass(tp, BaseException):
        return
    if is_dataclass(tp):
        symbols[tp.__name__] = tp
        init_fields = tuple(f for f in fields(tp) if f.init)
        try:
            hints = get_type_hints(tp, include_extras=True)
        except (NameError, TypeError, AttributeError, ValueError):
            hints = {f.name: f.type for f in init_fields}
        for f in init_fields:
            if f.name in hints:
                walk(hints[f.name])
    else:
        if not inspect.isabstract(tp):
            symbols[tp.__name__] = tp
        _walk_callable_hints(tp.__dict__.get("__init__"), walk)
    for sub in _iter_live_subclasses(tp):
        walk(sub)


def discover_type_symbols(root_types: Iterable[object]) -> dict[str, object]:
    """Recursively discover constructible classes and ``Enum`` types from ``root_types``."""
    symbols: dict[str, object] = dict(_SAFE_BUILTIN_CONSTRUCTORS)
    visited: set[object] = set()

    def _walk(tp: object) -> None:
        try:
            if tp in visited:
                return
            visited.add(tp)
        except TypeError:
            pass
        _register_type_entry(tp, symbols, _walk)

    for item in root_types:
        _walk(item)
    return symbols


@singledispatch
def _numeric_scalar(operand: object) -> int | float:
    raise StaticDecodeError(f"Numeric operand required, got {type(operand).__name__}")


@_numeric_scalar.register(int)
def _(operand: int) -> int | float:
    return operand


@_numeric_scalar.register(float)
def _(operand: float) -> int | float:
    return operand


@_numeric_scalar.register(bool)
def _(operand: bool) -> int | float:
    raise StaticDecodeError(f"Boolean operand {operand!r} is not permitted for unary arithmetic.")


@singledispatch
def _eval_unary_operator(op: ast.unaryop, operand: object) -> object:
    del operand
    raise StaticDecodeError(f"Unsupported unary operator: {type(op).__name__}")


@_eval_unary_operator.register(ast.USub)
def _(op: ast.USub, operand: object) -> object:
    del op
    return -_numeric_scalar(operand)


@_eval_unary_operator.register(ast.UAdd)
def _(op: ast.UAdd, operand: object) -> object:
    del op
    return +_numeric_scalar(operand)


@singledispatch
def _join_path_operand(left: object, right: object) -> object:
    del left, right
    raise StaticDecodeError("Binary '/' is only permitted for pathlib PurePath joining.")


@singledispatch
def _fspath_segment(right: object) -> str:
    raise StaticDecodeError(
        f"Path '/' segment must be str or PurePath, got {type(right).__name__}."
    )


@_fspath_segment.register(str)
def _(right: str) -> str:
    return right


@_fspath_segment.register(PurePosixPath)
def _(right: PurePosixPath) -> str:
    return str(right)


@_fspath_segment.register(PureWindowsPath)
def _(right: PureWindowsPath) -> str:
    return str(right)


@_join_path_operand.register(PurePosixPath)
def _(left: PurePosixPath, right: object) -> object:
    return left / _fspath_segment(right)


@_join_path_operand.register(PureWindowsPath)
def _(left: PureWindowsPath, right: object) -> object:
    return left / _fspath_segment(right)


@singledispatch
def _eval_binary_operator(op: ast.operator, left: object, right: object) -> object:
    del left, right
    raise StaticDecodeError(f"Unsupported binary operator: {type(op).__name__}")


@_eval_binary_operator.register(ast.Div)
def _(op: ast.Div, left: object, right: object) -> object:
    del op
    return _join_path_operand(left, right)


@_eval_binary_operator.register(ast.Add)
def _(op: ast.Add, left: object, right: object) -> object:
    del op, left, right
    raise StaticDecodeError("Binary '+' is not supported in static source documents.")


@singledispatch
def _resolve_enum_attribute(owner: object, attr: str) -> object:
    del owner
    raise StaticDecodeError(
        f"Attribute access is only permitted on admitted Enum classes, got {attr!r}."
    )


@_resolve_enum_attribute.register(EnumType)
def _(owner: EnumType, attr: str) -> object:
    try:
        return owner[attr]  # type: ignore[index]
    except KeyError as exc:
        raise StaticDecodeError(f"Unknown enum member {owner.__name__}.{attr}") from exc


@_resolve_enum_attribute.register(type)
def _(owner: type, attr: str) -> object:
    raise StaticDecodeError(
        f"Attribute access is only permitted on admitted Enum classes, not {owner.__name__}.{attr}."
    )


_EMPTY_WILDCARD_MODULES: Mapping[str, Mapping[str, object]] = types.MappingProxyType({})

_DISALLOWED_METHOD_OWNER_TYPES: tuple[type, ...] = (
    PurePath,
    str,
    bytes,
    int,
    float,
    tuple,
    list,
    set,
    frozenset,
    dict,
    slice,
    types.ModuleType,
)


@singledispatch
def _admitted_method_owner(owner: object) -> object:
    return owner


def _reject_builtin_method_owner(owner: object) -> object:
    raise StaticDecodeError(f"Method calls on builtin or path value {owner!r} are forbidden.")


for _disallowed_owner_cls in _DISALLOWED_METHOD_OWNER_TYPES:
    _admitted_method_owner.register(_disallowed_owner_cls, _reject_builtin_method_owner)


def _resolve_callable_member(owner: object, attr: str) -> Callable[..., object]:
    if attr.startswith("_"):
        raise StaticDecodeError(f"Private attribute call is forbidden: {attr!r}")
    admitted = _admitted_method_owner(owner)
    try:
        member: object = attrgetter(attr)(admitted)
    except AttributeError as exc:
        raise StaticDecodeError(f"Unapproved attribute call: {attr!r}") from exc
    if callable(member):
        return member
    raise StaticDecodeError(f"Attribute {attr!r} is not callable.")


@singledispatch
def _unpack_assignment_sequence(value: object) -> tuple[object, ...]:
    raise StaticDecodeError(f"Cannot unpack non-sequence value {value!r} in static assignment.")


@_unpack_assignment_sequence.register(tuple)
def _(value: tuple[object, ...]) -> tuple[object, ...]:
    return value


@_unpack_assignment_sequence.register(list)
def _(value: list[object]) -> tuple[object, ...]:
    return tuple(value)


class _TargetBinder(ast.NodeVisitor):
    """Bind ``ast.Name`` or ``ast.Tuple`` / ``ast.List`` destructuring targets without ``exec``."""

    def __init__(self, bindings: dict[str, object], value: object) -> None:
        self._bindings = bindings
        self._value = value

    def _bind_sequence(self, elements: list[ast.expr]) -> None:
        items = _unpack_assignment_sequence(self._value)
        if len(items) != len(elements):
            raise StaticDecodeError(
                f"Assignment unpacking expected {len(elements)} values, got {len(items)}."
            )
        for elt, item in zip(elements, items):
            _TargetBinder(self._bindings, item).visit(elt)

    def visit_Name(self, node: ast.Name) -> None:
        self._bindings[node.id] = self._value

    def visit_Tuple(self, node: ast.Tuple) -> None:
        self._bind_sequence(node.elts)

    def visit_List(self, node: ast.List) -> None:
        self._bind_sequence(node.elts)

    def generic_visit(self, node: ast.AST) -> None:
        raise StaticDecodeError("Only name or tuple/list unpacking assignments are supported.")


class _CallTargetResolver(ast.NodeVisitor):
    """Resolve ``ast.Name`` or owner-qualified ``ast.Attribute`` call targets."""

    def __init__(
        self,
        bindings: Mapping[str, object],
        aliases: Mapping[str, object],
        symbols: Mapping[str, object],
        eval_expr: Callable[[ast.AST], object],
    ) -> None:
        self._bindings = bindings
        self._aliases = aliases
        self._symbols = symbols
        self._eval_expr = eval_expr

    def visit_Name(self, node: ast.Name) -> Callable[..., object]:
        for scope in (self._bindings, self._aliases, self._symbols):
            if node.id in scope:
                target = scope[node.id]
                if callable(target):
                    return target
                break
        raise StaticDecodeError(f"Unapproved constructor call: {node.id!r}")

    def visit_Attribute(self, node: ast.Attribute) -> Callable[..., object]:
        if node.attr.startswith("_"):
            raise StaticDecodeError(f"Private attribute call is forbidden: {node.attr!r}")
        try:
            owner = self._eval_expr(node.value)
        except StaticDecodeError:
            target = self._symbols.get(node.attr)
            if callable(target):
                return target
            raise StaticDecodeError(f"Unapproved attribute call: {node.attr!r}") from None
        return _resolve_callable_member(owner, node.attr)

    def generic_visit(self, node: ast.AST) -> Callable[..., object]:
        raise StaticDecodeError(f"Unsupported call target: {type(node).__name__}")


class _ExprStatementEvaluator(ast.NodeVisitor):
    """Evaluate approved top-level ``ast.Call`` statements while rejecting arbitrary expressions."""

    def __init__(self, eval_call: Callable[[ast.Call], object]) -> None:
        self._eval_call = eval_call

    def visit_Call(self, node: ast.Call) -> None:
        self._eval_call(node)

    def generic_visit(self, node: ast.AST) -> None:
        raise StaticDecodeError(
            "Only call expression statements are supported at module top level."
        )


@singledispatch
def _expand_call_argument(
    arg: ast.expr, visit_fn: Callable[[ast.AST], object], out: list[object]
) -> None:
    out.append(visit_fn(arg))


@singledispatch
def _star_sequence(val: object) -> Iterable[object]:
    raise StaticDecodeError(
        f"Starred argument requires a sequence/set container, got {type(val).__name__}."
    )


@_star_sequence.register(tuple)
def _(val: tuple[object, ...]) -> Iterable[object]:
    return val


@_star_sequence.register(list)
def _(val: list[object]) -> Iterable[object]:
    return val


@_star_sequence.register(set)
def _(val: set[object]) -> Iterable[object]:
    return val


@_star_sequence.register(frozenset)
def _(val: frozenset[object]) -> Iterable[object]:
    return val


@_expand_call_argument.register(ast.Starred)
def _(arg: ast.Starred, visit_fn: Callable[[ast.AST], object], out: list[object]) -> None:
    out.extend(_star_sequence(visit_fn(arg.value)))


@singledispatch
def _as_mapping(value: object, err_msg: str) -> Mapping[object, object]:
    del value
    raise StaticDecodeError(err_msg)


@_as_mapping.register(dict)
def _(value: dict[object, object], err_msg: str) -> Mapping[object, object]:
    del err_msg
    return value


@_as_mapping.register(Mapping)
def _(value: Mapping[object, object], err_msg: str) -> Mapping[object, object]:
    del err_msg
    return value


class _StaticAstModuleDecoder(ast.NodeVisitor):
    """Deterministic ``ast.NodeVisitor`` evaluator with zero ``exec`` or dynamic ``import``."""

    def __init__(
        self,
        symbols: Mapping[str, object],
        *,
        wildcard_modules: Mapping[str, Mapping[str, object]] = _EMPTY_WILDCARD_MODULES,
    ) -> None:
        self._symbols: dict[str, object] = dict(_SAFE_BUILTIN_CONSTRUCTORS)
        self._symbols.update(symbols)
        self._wildcard_modules = wildcard_modules
        self._qualified: dict[tuple[str, str], object] = {
            (getattr(sym, "__module__", ""), getattr(sym, "__name__", name)): sym
            for name, sym in self._symbols.items()
        }
        self._aliases: dict[str, object] = {}
        self.bindings: dict[str, object] = {}
        self._call_resolver = _CallTargetResolver(
            self.bindings,
            self._aliases,
            self._symbols,
            self.visit,
        )
        self._expr_evaluator = _ExprStatementEvaluator(self.visit_Call)

    def decode(self, source: str) -> dict[str, object]:
        tree = ast.parse(source)
        stmts = list(tree.body)
        if bool(ast.get_docstring(tree, clean=False)) and stmts:
            stmts = stmts[1:]
        for stmt in stmts:
            self.visit(stmt)
        return dict(self.bindings)

    def generic_visit(self, node: ast.AST) -> object:
        raise StaticDecodeError(
            f"Unsupported AST construct in static source document: {type(node).__name__}"
        )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        module_exports = self._wildcard_modules.get(module)
        for alias in node.names:
            if alias.name == "*":
                if module_exports:
                    self._aliases.update(module_exports)
                    continue
                raise StaticDecodeError(
                    "Wildcard imports are forbidden in static source documents."
                )
            local = alias.asname or alias.name
            if module_exports and alias.name in module_exports:
                self._aliases[local] = module_exports[alias.name]
            elif (module, alias.name) in self._qualified:
                self._aliases[local] = self._qualified[(module, alias.name)]
            elif alias.name in self._symbols:
                self._aliases[local] = self._symbols[alias.name]

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            if alias.name in self._symbols:
                self._aliases[local] = self._symbols[alias.name]

    def visit_Assign(self, node: ast.Assign) -> None:
        val = self.visit(node.value)
        for target_node in node.targets:
            _TargetBinder(self.bindings, val).visit(target_node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        for val_node in (node.value,) if bool(node.value) else ():
            assert val_node
            _TargetBinder(self.bindings, self.visit(val_node)).visit(node.target)

    def visit_Expr(self, node: ast.Expr) -> None:
        self._expr_evaluator.visit(node.value)

    def visit_Pass(self, node: ast.Pass) -> None:
        del node

    def visit_Constant(self, node: ast.Constant) -> object:
        return node.value

    def visit_Name(self, node: ast.Name) -> object:
        for scope in (self.bindings, self._aliases, self._symbols):
            if node.id in scope:
                return scope[node.id]
        raise StaticDecodeError(
            f"Unapproved or unbound identifier in static source document: {node.id!r}"
        )

    def visit_Tuple(self, node: ast.Tuple) -> tuple[object, ...]:
        return tuple(self.visit(elt) for elt in node.elts)

    def visit_List(self, node: ast.List) -> list[object]:
        return [self.visit(elt) for elt in node.elts]

    def visit_Set(self, node: ast.Set) -> set[object]:
        return {self.visit(elt) for elt in node.elts}

    def visit_Dict(self, node: ast.Dict) -> dict[object, object]:
        out: dict[object, object] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            val = self.visit(v_node)
            if bool(k_node):
                assert k_node
                out[self.visit(k_node)] = val
            else:
                out.update(_as_mapping(val, "Dictionary unpacking requires a mapping value."))
        return out

    def visit_UnaryOp(self, node: ast.UnaryOp) -> object:
        return _eval_unary_operator(node.op, self.visit(node.operand))

    def visit_BinOp(self, node: ast.BinOp) -> object:
        return _eval_binary_operator(node.op, self.visit(node.left), self.visit(node.right))

    def visit_Attribute(self, node: ast.Attribute) -> object:
        return _resolve_enum_attribute(self.visit(node.value), node.attr)

    def visit_Call(self, node: ast.Call) -> object:
        callee: Callable[..., object] = self._call_resolver.visit(node.func)
        pos_args: list[object] = []
        for arg in node.args:
            _expand_call_argument(arg, self.visit, pos_args)
        kw_args: dict[str, object] = {}
        for kw in node.keywords:
            val = self.visit(kw.value)
            if kw.arg:
                kw_args[kw.arg] = val
            else:
                for k, v in _as_mapping(val, "Keyword unpacking requires a mapping.").items():
                    kw_args[str(k)] = v
        return callee(*pos_args, **kw_args)


@singledispatch
def _build_constructor_symbol_map(constructors: object) -> dict[str, object]:
    del constructors
    return {}


@_build_constructor_symbol_map.register(Iterable)
def _(constructors: Iterable[object]) -> dict[str, object]:
    return discover_type_symbols(constructors)


@_build_constructor_symbol_map.register(dict)
def _(constructors: dict[str, Callable[..., object]]) -> dict[str, object]:
    return dict(constructors)


@_build_constructor_symbol_map.register(Mapping)
def _(constructors: Mapping[str, Callable[..., object]]) -> dict[str, object]:
    return dict(constructors)


def parse_python_assignments(
    source: str,
    *,
    constructors: Mapping[str, Callable[..., object]] | Iterable[object] = (),
    wildcard_modules: Mapping[str, Mapping[str, object]] = _EMPTY_WILDCARD_MODULES,
) -> dict[str, object]:
    """Statically parse top-level Python variable assignments without ``exec``."""
    return _StaticAstModuleDecoder(
        _build_constructor_symbol_map(constructors),
        wildcard_modules=wildcard_modules,
    ).decode(source)

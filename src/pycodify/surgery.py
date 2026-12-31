"""AST-validated Python module line-span, import, and token-rename surgery."""

from __future__ import annotations

import ast
import io
import tokenize
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .imports import resolve_imports


@dataclass(frozen=True)
class LineSpanEdit:
    """1-indexed inclusive ``[start_lineno, end_lineno]`` replacement or deletion."""

    start_lineno: int
    end_lineno: int
    replacement: str = ""

    def is_within_bounds(self, total_lines: int) -> bool:
        """Return True when ``1 <= start_lineno <= end_lineno <= total_lines``."""
        return 1 <= self.start_lineno <= self.end_lineno <= total_lines


def _has_consecutive_blank_at(lines: list[str], one_based_index: int) -> bool:
    if one_based_index <= 1 or one_based_index > len(lines):
        return False
    return not lines[one_based_index - 1].strip() and not lines[one_based_index - 2].strip()


def apply_line_span_edits(
    source: str,
    edits: Sequence[LineSpanEdit],
    *,
    validate_syntax: bool = True,
) -> str:
    """Apply non-overlapping 1-indexed line-span replacements while preserving module syntax."""
    if not edits:
        return source
    lines = source.splitlines()
    total = len(lines)
    ordered = sorted(edits, key=lambda item: (item.start_lineno, item.end_lineno))
    prev_end = 0
    for edit in ordered:
        if not edit.is_within_bounds(total):
            raise ValueError(
                f"Invalid line span [{edit.start_lineno}, {edit.end_lineno}] for {total}-line file."
            )
        if edit.start_lineno <= prev_end:
            raise ValueError(
                f"Overlapping line-span edits around lines {prev_end}..{edit.start_lineno}."
            )
        prev_end = edit.end_lineno

    had_trailing_newline = source.endswith("\n") or not source
    for edit in reversed(ordered):
        rep_lines = edit.replacement.splitlines() if edit.replacement else []
        lines[edit.start_lineno - 1 : edit.end_lineno] = rep_lines
        while not rep_lines and _has_consecutive_blank_at(lines, edit.start_lineno):
            del lines[edit.start_lineno - 1]

    rendered = "\n".join(lines)
    if had_trailing_newline and rendered:
        rendered += "\n"
    if validate_syntax:
        ast.parse(rendered)
    return rendered


class _HeaderScanner(ast.NodeVisitor):
    """Locate module docstring, ``__future__`` imports, and top-level import header lines."""

    def __init__(self) -> None:
        self.after_future_line: int = 0
        self.after_imports_line: int = 0
        self.existing_pairs: set[tuple[str, str]] = set()
        self.bound_names: set[str] = set()
        self._in_header: bool = True
        self._stmt_index: int = 0
        self._has_module_docstring: bool = False

    def scan(self, tree: ast.Module) -> None:
        self._has_module_docstring = bool(ast.get_docstring(tree, clean=False))
        for idx, stmt in enumerate(tree.body):
            self._stmt_index = idx
            self.visit(stmt)

    def _end_line(self, stmt: ast.stmt) -> int:
        return stmt.end_lineno or stmt.lineno

    def visit_Expr(self, node: ast.Expr) -> None:
        if self._stmt_index == 0 and self._has_module_docstring:
            end = self._end_line(node)
            self.after_future_line = end
            self.after_imports_line = end
            return
        self._in_header = False

    def visit_Import(self, node: ast.Import) -> None:
        if self._in_header:
            self.after_imports_line = self._end_line(node)
        for alias in node.names:
            local = alias.asname or alias.name.split(".", 1)[0]
            self.bound_names.add(local)
            if alias.asname:
                self.existing_pairs.add((alias.name, alias.asname))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        end = self._end_line(node)
        if mod == "__future__" and node.level == 0:
            if self._in_header:
                self.after_future_line = end
                self.after_imports_line = max(self.after_imports_line, end)
        elif self._in_header:
            self.after_imports_line = end
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            self.bound_names.add(local)
            if node.level == 0 and mod:
                self.existing_pairs.add((mod, alias.name))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._in_header = False
        self.bound_names.add(node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._in_header = False
        self.bound_names.add(node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._in_header = False
        self.bound_names.add(node.name)

    def generic_visit(self, node: ast.AST) -> None:
        del node
        self._in_header = False


def ensure_module_imports(
    source: str,
    required_imports: Iterable[tuple[str, str]],
    *,
    current_module: str = "",
    validate_syntax: bool = True,
) -> str:
    """Insert missing ``from module import symbol`` bindings after the module import header."""
    tree = ast.parse(source)
    scanner = _HeaderScanner()
    scanner.scan(tree)

    excluded_modules = {"", "builtins", current_module}
    missing: set[tuple[str, str]] = set()
    for mod, sym in required_imports:
        if not sym or mod in excluded_modules:
            continue
        if (mod, sym) in scanner.existing_pairs or sym in scanner.bound_names:
            continue
        missing.add((mod, sym))
    if not missing:
        return source

    import_lines, _ = resolve_imports(frozenset(missing))
    if not import_lines:
        return source

    lines = source.splitlines()
    insert_at = scanner.after_imports_line
    lines[insert_at:insert_at] = import_lines
    rendered = "\n".join(lines) + ("\n" if source.endswith("\n") or not source else "")
    if validate_syntax:
        ast.parse(rendered)
    return rendered


def insert_top_level_declarations(
    source: str,
    declarations: Sequence[str],
    *,
    validate_syntax: bool = True,
) -> str:
    """Insert formatted top-level declaration blocks immediately after the module import header."""
    clean_decls = [decl.rstrip() for decl in declarations if decl.strip()]
    if not clean_decls:
        return source
    tree = ast.parse(source)
    scanner = _HeaderScanner()
    scanner.scan(tree)
    lines = source.splitlines()
    insert_at = scanner.after_imports_line
    block = "\n\n\n".join(clean_decls)
    prefix_blank = ["", ""] if insert_at > 0 else []
    suffix_blank = ["", ""] if insert_at < len(lines) and lines[insert_at].strip() else []
    insertion = [*prefix_blank, *block.splitlines(), *suffix_blank]
    lines[insert_at:insert_at] = insertion
    rendered = "\n".join(lines) + "\n"
    if validate_syntax:
        ast.parse(rendered)
    return rendered


def _resolve_relative_import(
    current_module: str,
    is_package_init: bool,
    level: int,
    target: str,
) -> str:
    if level <= 0:
        return target
    parts = current_module.split(".") if is_package_init else current_module.split(".")[:-1]
    keep = max(len(parts) - (level - 1), 0)
    prefix = parts[:keep]
    if target:
        return ".".join([*prefix, target]) if prefix else target
    return ".".join(prefix)


class _ImportPathRewriter(ast.NodeVisitor):
    """Collect ``LineSpanEdit`` replacements for renamed module paths."""

    def __init__(
        self,
        module_renames: Mapping[str, str],
        *,
        current_module: str,
        is_package_init: bool,
    ) -> None:
        self.module_renames = module_renames
        self.current_module = current_module
        self.is_package_init = is_package_init
        self.edits: list[LineSpanEdit] = []

    def _map_module(self, dotted: str) -> str:
        if dotted in self.module_renames:
            return self.module_renames[dotted]
        for old_mod, new_mod in self.module_renames.items():
            prefix = f"{old_mod}."
            if dotted.startswith(prefix):
                return f"{new_mod}.{dotted[len(prefix) :]}"
        return dotted

    def visit_Import(self, node: ast.Import) -> None:
        changed = False
        rendered_parts: list[str] = []
        for alias in node.names:
            mapped = self._map_module(alias.name)
            if mapped != alias.name:
                changed = True
                as_name = alias.asname or alias.name.rsplit(".", 1)[-1]
                if mapped == as_name:
                    rendered_parts.append(mapped)
                else:
                    rendered_parts.append(f"{mapped} as {as_name}")
            else:
                rendered_parts.append(
                    f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                )
        if changed:
            indent = " " * node.col_offset
            end = node.end_lineno or node.lineno
            self.edits.append(
                LineSpanEdit(node.lineno, end, f"{indent}import {', '.join(rendered_parts)}")
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        raw_mod = node.module or ""
        abs_mod = (
            _resolve_relative_import(self.current_module, self.is_package_init, node.level, raw_mod)
            if node.level > 0 and self.current_module
            else raw_mod
        )
        indent = " " * node.col_offset
        end = node.end_lineno or node.lineno
        mapped_mod = self._map_module(abs_mod) if abs_mod else ""
        if abs_mod and mapped_mod != abs_mod:
            names_txt = ", ".join(
                f"{a.name} as {a.asname}" if a.asname else a.name for a in node.names
            )
            self.edits.append(
                LineSpanEdit(node.lineno, end, f"{indent}from {mapped_mod} import {names_txt}")
            )
            return

        # Handle `from parent_pkg import child_submodule` where `parent_pkg.child_submodule` moved
        kept: list[str] = []
        split_imports: list[str] = []
        changed = False
        for alias in node.names:
            cand = f"{abs_mod}.{alias.name}" if abs_mod else alias.name
            mapped_cand = self._map_module(cand)
            if mapped_cand != cand:
                changed = True
                parent, leaf = (
                    mapped_cand.rsplit(".", 1) if "." in mapped_cand else ("", mapped_cand)
                )
                bound = alias.asname or alias.name
                as_clause = f" as {bound}" if bound != leaf else ""
                if parent:
                    split_imports.append(f"{indent}from {parent} import {leaf}{as_clause}")
                else:
                    split_imports.append(f"{indent}import {leaf}{as_clause}")
            else:
                kept.append(f"{alias.name} as {alias.asname}" if alias.asname else alias.name)
        if changed:
            out_lines: list[str] = []
            if kept:
                dots = "." * node.level
                out_lines.append(f"{indent}from {dots}{raw_mod} import {', '.join(kept)}")
            out_lines.extend(split_imports)
            self.edits.append(LineSpanEdit(node.lineno, end, "\n".join(out_lines)))


def rewrite_module_import_paths(
    source: str,
    module_renames: Mapping[str, str],
    *,
    current_module: str = "",
    is_package_init: bool = False,
    validate_syntax: bool = True,
) -> str:
    """Rewrite absolute and relative imports referencing moved/renamed module dotted paths."""
    if not module_renames:
        return source
    tree = ast.parse(source)
    rewriter = _ImportPathRewriter(
        module_renames,
        current_module=current_module,
        is_package_init=is_package_init,
    )
    rewriter.visit(tree)
    if not rewriter.edits:
        return source
    return apply_line_span_edits(source, rewriter.edits, validate_syntax=validate_syntax)


def replace_identifier_tokens(
    source: str,
    renames: Mapping[str, str],
    *,
    skip_attribute_access: bool = False,
    validate_syntax: bool = True,
) -> str:
    """Rename exact Python ``NAME`` tokens without corrupting comments or string literals."""
    active_renames = {k: v for k, v in renames.items() if k and v and k != v}
    if not active_renames:
        return source
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    rewritten: list[tokenize.TokenInfo] = []
    prev_significant_str = ""
    changed = False
    for tok in tokens:
        if tok.type == tokenize.NAME and tok.string in active_renames:
            if not (skip_attribute_access and prev_significant_str == "."):
                tok = tok._replace(string=active_renames[tok.string])
                changed = True
        rewritten.append(tok)
        if tok.type not in (
            tokenize.NL,
            tokenize.NEWLINE,
            tokenize.INDENT,
            tokenize.DEDENT,
            tokenize.COMMENT,
        ):
            prev_significant_str = tok.string
    if not changed:
        return source
    rendered = tokenize.untokenize(rewritten)
    if validate_syntax:
        ast.parse(rendered)
    return rendered


_SINGLE_CLASS_CALLEES: frozenset[str] = frozenset(
    {
        "declare_record",
        "make_dataclass",
        "declare_member",
        "declare_dataclass_member",
        "type",
        "new_class",
    }
)
_BATCH_DICT_CALLEES: frozenset[str] = frozenset(
    {"declare_records", "declare_members", "declare_dataclass_members"}
)
_BATCH_SEQ_CALLEES: frozenset[str] = frozenset({"declare_markers", "declare_empty_members"})
_REGISTER_DECORATOR_CALLEES: frozenset[str] = frozenset(
    {"register_member", "register_dataclass_member", "register_record"}
)
_TRIPLE_SINGLE = "'" * 3
_QUOTE_PREFIXES: tuple[str, ...] = ('"""', _TRIPLE_SINGLE, '"', "'")
_SIMPLE_QUOTES: tuple[str, ...] = ('"', "'")
_TOKEN_RENAME_TYPES: frozenset[int] = frozenset({tokenize.NAME, tokenize.STRING})


class _SingleNodeExtractor(ast.NodeVisitor):
    """Base single-node AST visitor avoiding external ``isinstance`` switches."""

    def generic_visit(self, node: ast.AST) -> None:
        del node


class _CalleeNameExtractor(_SingleNodeExtractor):
    """Extract short callee name from ``ast.Name`` or ``ast.Attribute``."""

    def __init__(self) -> None:
        self.result: str = ""

    def of(self, expr: ast.AST) -> str:
        self.result = ""
        self.visit(expr)
        return self.result

    def visit_Name(self, node: ast.Name) -> None:
        self.result = node.id

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.result = node.attr


class _StmtStartExtractor(_SingleNodeExtractor):
    """Compute decorator-inclusive 1-indexed start line of an AST statement."""

    def __init__(self) -> None:
        self.start: int = 1

    def of(self, stmt: ast.stmt) -> int:
        self.start = stmt.lineno
        self.visit(stmt)
        return self.start

    def _from_decorated(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        if node.decorator_list:
            self.start = min(node.lineno, *(d.lineno for d in node.decorator_list))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._from_decorated(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._from_decorated(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._from_decorated(node)


class _StringLiteralExtractor(_SingleNodeExtractor):
    """Extract ``(value, lineno, col_offset)`` when an AST node is a string constant."""

    def __init__(self) -> None:
        self.found: list[tuple[str, int, int]] = []

    def of(self, node: ast.AST) -> tuple[str, int, int]:
        self.found = []
        self.visit(node)
        return self.found[0] if self.found else ("", 0, 0)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.found.append((node.value, node.lineno, node.col_offset))


def _short_callee_name(expr: ast.AST) -> str:
    return _CalleeNameExtractor().of(expr)


def _stmt_start_lineno(stmt: ast.stmt) -> int:
    return _StmtStartExtractor().of(stmt)


def _stmt_end_lineno(stmt: ast.stmt) -> int:
    return stmt.end_lineno or stmt.lineno


def _string_const_info(node: ast.AST) -> tuple[str, int, int]:
    return _StringLiteralExtractor().of(node)


def _register_decorator_args(dec: ast.expr) -> tuple[ast.expr, ...]:
    if not isinstance(dec, ast.Call):
        return ()
    if _short_callee_name(dec.func) not in _REGISTER_DECORATOR_CALLEES:
        return ()
    return tuple(dec.args)


def _byte_col_to_char_col(line_text: str, byte_col: int) -> int:
    if byte_col <= 0:
        return 0
    raw = line_text.encode("utf-8")
    if byte_col >= len(raw):
        return len(line_text)
    return len(raw[:byte_col].decode("utf-8", errors="ignore"))


def _quote_matching(raw_token: str, new_value: str) -> str:
    for prefix in _QUOTE_PREFIXES:
        if raw_token.startswith(prefix):
            return f"{prefix}{new_value}{prefix}"
    return f"'{new_value}'"


def _record_constant_rename(
    lines: Sequence[str],
    node: ast.AST,
    old_val: str,
    new_val: str,
    pos_edits: dict[tuple[int, int, str], str],
) -> None:
    s_val, lineno, byte_col = _string_const_info(node)
    if s_val != old_val:
        return
    if not (1 <= lineno <= len(lines)):
        return
    line_txt = lines[lineno - 1]
    col = _byte_col_to_char_col(line_txt, byte_col)
    for quote in _SIMPLE_QUOTES:
        raw_tok = f"{quote}{old_val}{quote}"
        if line_txt[col : col + len(raw_tok)] == raw_tok:
            pos_edits[(lineno, col, raw_tok)] = _quote_matching(raw_tok, new_val)


def _apply_exact_token_replacements(
    source: str,
    replacements_by_pos: Mapping[tuple[int, int, str], str],
    *,
    fallback_line_renames: Mapping[tuple[int, str], str],
    validate_syntax: bool = True,
) -> str:
    if not replacements_by_pos and not fallback_line_renames:
        return source
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    rewritten: list[tokenize.TokenInfo] = []
    changed = False
    for tok in tokens:
        if tok.type in _TOKEN_RENAME_TYPES:
            pos_key = (tok.start[0], tok.start[1], tok.string)
            line_key = (tok.start[0], tok.string)
            if pos_key in replacements_by_pos:
                tok = tok._replace(string=replacements_by_pos[pos_key])
                changed = True
            elif tok.type == tokenize.NAME and line_key in fallback_line_renames:
                tok = tok._replace(string=fallback_line_renames[line_key])
                changed = True
        rewritten.append(tok)
    if not changed:
        return source
    rendered = tokenize.untokenize(rewritten)
    if validate_syntax:
        ast.parse(rendered)
    return rendered


def _argument_nodes(args: ast.arguments) -> list[ast.arg]:
    collected = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    if args.vararg:
        collected.append(args.vararg)
    if args.kwarg:
        collected.append(args.kwarg)
    return collected


class _LocalBindingCollector(ast.NodeVisitor):
    """Collect local bindings and ``global`` declarations inside one lexical scope."""

    def __init__(self) -> None:
        self.bound: set[str] = set()
        self.globals_declared: set[str] = set()

    def _record_target(self, target: ast.AST) -> None:
        for child in ast.walk(target):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                self.bound.add(child.id)

    def _bind_named_def(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        self.bound.add(node.name)

    def visit_Global(self, node: ast.Global) -> None:
        self.globals_declared.update(node.names)

    def visit_Assign(self, node: ast.Assign) -> None:
        for tgt in node.targets:
            self._record_target(tgt)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._record_target(node.target)
        if node.value:
            self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._record_target(node.target)
        self.visit(node.value)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._record_target(node.target)
        self.visit(node.value)

    def _visit_loop(self, node: ast.For | ast.AsyncFor) -> None:
        self._record_target(node.target)
        self.visit(node.iter)
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)

    def visit_For(self, node: ast.For) -> None:
        self._visit_loop(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._visit_loop(node)

    def _visit_with_block(self, node: ast.With | ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars:
                self._record_target(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        self._visit_with_block(node)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._visit_with_block(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bound.add(node.name)
        if node.type:
            self.visit(node.type)
        for stmt in node.body:
            self.visit(stmt)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.bound.add(alias.asname or alias.name.split(".", 1)[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name != "*":
                self.bound.add(alias.asname or alias.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind_named_def(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._bind_named_def(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._bind_named_def(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        del node

    def visit_ListComp(self, node: ast.ListComp) -> None:
        del node

    def visit_SetComp(self, node: ast.SetComp) -> None:
        del node

    def visit_DictComp(self, node: ast.DictComp) -> None:
        del node

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        del node


def _scope_shadows_symbol(
    arg_names: Iterable[str],
    body: Sequence[ast.AST],
    symbol: str,
) -> bool:
    collector = _LocalBindingCollector()
    collector.bound.update(arg_names)
    for item in body:
        collector.visit(item)
    if symbol in collector.globals_declared:
        return False
    return symbol in collector.bound


class _ModuleSymbolRenamePlanner(ast.NodeVisitor):
    """Plan lexical-scope-aware identifier and factory string renames for a module symbol."""

    def __init__(
        self,
        source_lines: Sequence[str],
        old_name: str,
        new_name: str,
        *,
        module_aliases: frozenset[str],
        include_declarations: bool,
        allowed_import_modules: frozenset[str],
        restrict_import_modules: bool,
        current_module: str,
        is_package_init: bool,
    ) -> None:
        self.lines = source_lines
        self.old_name = old_name
        self.new_name = new_name
        self.module_aliases = module_aliases
        self.include_declarations = include_declarations
        self.allowed_import_modules = allowed_import_modules
        self.restrict_import_modules = restrict_import_modules
        self.current_module = current_module
        self.is_package_init = is_package_init
        self.pos_edits: dict[tuple[int, int, str], str] = {}
        self.line_edits: dict[tuple[int, str], str] = {}
        self._shadow_depth: int = 0
        self._top_level: bool = True

    def _char_col(self, lineno: int, byte_col: int) -> int:
        if 1 <= lineno <= len(self.lines):
            return _byte_col_to_char_col(self.lines[lineno - 1], byte_col)
        return byte_col

    def _can_edit_top_decl(self, was_top: bool) -> bool:
        return was_top and self.include_declarations

    def _is_alias_target_attr(self, node: ast.Attribute) -> bool:
        if node.attr != self.old_name or self._shadow_depth != 0:
            return False
        return isinstance(node.value, ast.Name) and node.value.id in self.module_aliases

    def _record_attr_tail(self, node: ast.Attribute) -> None:
        end_line = node.end_lineno or node.lineno
        end_col = node.end_col_offset or 0
        if end_col > 0 and end_line == node.lineno:
            attr_byte_col = end_col - len(self.old_name.encode("utf-8"))
            col = self._char_col(end_line, attr_byte_col)
            self.pos_edits[(end_line, col, self.old_name)] = self.new_name
        else:
            self.line_edits[(end_line, self.old_name)] = self.new_name

    def visit_Name(self, node: ast.Name) -> None:
        is_top_store = isinstance(node.ctx, ast.Store) and self._top_level
        if is_top_store and not self.include_declarations:
            return
        if node.id == self.old_name and self._shadow_depth == 0:
            col = self._char_col(node.lineno, node.col_offset)
            self.pos_edits[(node.lineno, col, self.old_name)] = self.new_name

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        if self._is_alias_target_attr(node):
            self._record_attr_tail(node)

    def _import_module_matches(self, node: ast.ImportFrom) -> bool:
        if not self.restrict_import_modules:
            return True
        raw_mod = node.module or ""
        abs_mod = (
            _resolve_relative_import(self.current_module, self.is_package_init, node.level, raw_mod)
            if node.level > 0 and self.current_module
            else raw_mod
        )
        return abs_mod in self.allowed_import_modules

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod_matches = self._import_module_matches(node)
        for alias in node.names:
            if alias.name == self.old_name and mod_matches:
                col = self._char_col(alias.lineno, alias.col_offset)
                self.pos_edits[(alias.lineno, col, self.old_name)] = self.new_name
                if alias.asname == self.old_name:
                    self._shadow_depth += 1
            elif not mod_matches and (alias.asname or alias.name) == self.old_name:
                if self._top_level:
                    self._shadow_depth += 1

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        was_top = self._top_level
        for expr in (*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)):
            self.visit(expr)
        if self._can_edit_top_decl(was_top) and node.name == self.old_name:
            self.line_edits[(node.lineno, self.old_name)] = self.new_name
        self._top_level = False
        for stmt in node.body:
            self.visit(stmt)
        self._top_level = was_top

    def _visit_function_like(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        was_top = self._top_level
        edit_decl = self._can_edit_top_decl(was_top)
        for dec in node.decorator_list:
            self.visit(dec)
            if edit_decl:
                for dec_arg in _register_decorator_args(dec)[:2]:
                    _record_constant_rename(
                        self.lines, dec_arg, self.old_name, self.new_name, self.pos_edits
                    )
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d)):
            self.visit(default)
        fn_args = _argument_nodes(node.args)
        for fn_arg in fn_args:
            if fn_arg.annotation:
                self.visit(fn_arg.annotation)
        if node.returns:
            self.visit(node.returns)
        if edit_decl and node.name == self.old_name:
            self.line_edits[(node.lineno, self.old_name)] = self.new_name
        shadows = _scope_shadows_symbol((a.arg for a in fn_args), node.body, self.old_name)
        if shadows:
            self._shadow_depth += 1
        self._top_level = False
        for stmt in node.body:
            self.visit(stmt)
        self._top_level = was_top
        if shadows:
            self._shadow_depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_like(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_like(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d)):
            self.visit(default)
        fn_args = _argument_nodes(node.args)
        shadows = _scope_shadows_symbol((a.arg for a in fn_args), (node.body,), self.old_name)
        if shadows:
            self._shadow_depth += 1
        self.visit(node.body)
        if shadows:
            self._shadow_depth -= 1

    def _visit_comprehension(
        self,
        generators: Sequence[ast.comprehension],
        *exprs: ast.AST,
    ) -> None:
        if not generators:
            return
        self.visit(generators[0].iter)
        comp_bound = {
            child.id
            for gen in generators
            for child in ast.walk(gen.target)
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
        }
        shadows = self.old_name in comp_bound
        if shadows:
            self._shadow_depth += 1
        for idx, gen in enumerate(generators):
            if idx > 0:
                self.visit(gen.iter)
            self.visit(gen.target)
            for cond in gen.ifs:
                self.visit(cond)
        for expr in exprs:
            self.visit(expr)
        if shadows:
            self._shadow_depth -= 1

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, node.elt)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, node.key, node.value)

    def _record_str_seq(self, nodes: Iterable[ast.AST]) -> None:
        for item in nodes:
            _record_constant_rename(self.lines, item, self.old_name, self.new_name, self.pos_edits)

    def _scan_dynamic_factory_strings(self, call: ast.Call) -> None:
        callee = _short_callee_name(call.func)
        if callee in _SINGLE_CLASS_CALLEES:
            self._record_str_seq(call.args[:2])
        elif callee in _BATCH_DICT_CALLEES:
            for arg in call.args[1:3]:
                if isinstance(arg, ast.Dict):
                    self._record_str_seq(k for k in arg.keys if k)
        elif callee in _BATCH_SEQ_CALLEES:
            for arg in call.args[1:3]:
                if isinstance(arg, (ast.Tuple, ast.List)):
                    self._record_str_seq(arg.elts)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._can_edit_top_decl(self._top_level):
            if _targets_include_dunder_all(node.targets) and isinstance(
                node.value, (ast.List, ast.Tuple)
            ):
                self._record_str_seq(node.value.elts)
            if isinstance(node.value, ast.Call):
                self._scan_dynamic_factory_strings(node.value)
        for tgt in node.targets:
            self.visit(tgt)
        self.visit(node.value)


def _targets_include_dunder_all(targets: Sequence[ast.expr]) -> bool:
    return any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets)


def _valid_rename_pair(old_val: str, new_val: str) -> bool:
    if not old_val or not new_val:
        return False
    return old_val != new_val


def rename_module_symbol(
    source: str,
    old_name: str,
    new_name: str,
    *,
    module_aliases: Iterable[str] = (),
    include_declarations: bool = True,
    rewrite_import_from_modules: Iterable[str] = (),
    current_module: str = "",
    is_package_init: bool = False,
    validate_syntax: bool = True,
) -> str:
    """Rename a module-level symbol across declarations, imports, and non-shadowed scopes."""
    if not _valid_rename_pair(old_name, new_name):
        return source
    tree = ast.parse(source)
    lines = source.splitlines()
    allowed = frozenset(rewrite_import_from_modules)
    planner = _ModuleSymbolRenamePlanner(
        lines,
        old_name,
        new_name,
        module_aliases=frozenset(module_aliases),
        include_declarations=include_declarations,
        allowed_import_modules=allowed,
        restrict_import_modules=bool(allowed),
        current_module=current_module,
        is_package_init=is_package_init,
    )
    planner.visit(tree)
    return _apply_exact_token_replacements(
        source,
        planner.pos_edits,
        fallback_line_renames=planner.line_edits,
        validate_syntax=validate_syntax,
    )


class _MemberRenamePlanner(ast.NodeVisitor):
    """Plan AST-guided renames of class members, attribute accesses, and keyword arguments."""

    def __init__(
        self,
        source_lines: Sequence[str],
        old_member: str,
        new_member: str,
        *,
        owner_classes: frozenset[str],
        target_attr_lines: frozenset[int],
        restrict_attr_lines: bool,
        keyword_callees: frozenset[str],
    ) -> None:
        self.lines = source_lines
        self.old_member = old_member
        self.new_member = new_member
        self.owner_classes = owner_classes
        self.target_attr_lines = target_attr_lines
        self.restrict_attr_lines = restrict_attr_lines
        self.keyword_callees = keyword_callees
        self.pos_edits: dict[tuple[int, int, str], str] = {}
        self.line_edits: dict[tuple[int, str], str] = {}
        self._in_owner_class: bool = False

    def _char_col(self, lineno: int, byte_col: int) -> int:
        if 1 <= lineno <= len(self.lines):
            return _byte_col_to_char_col(self.lines[lineno - 1], byte_col)
        return byte_col

    def _record_member_str(self, node: ast.AST) -> None:
        _record_constant_rename(self.lines, node, self.old_member, self.new_member, self.pos_edits)

    def _scan_factory_member_specs(self, expr: ast.AST) -> None:
        for sub in ast.walk(expr):
            if isinstance(sub, (ast.Tuple, ast.List)) and sub.elts:
                self._record_member_str(sub.elts[0])
            elif isinstance(sub, ast.Dict):
                for k_node in sub.keys:
                    if k_node:
                        self._record_member_str(k_node)
            elif isinstance(sub, ast.keyword) and sub.arg == self.old_member:
                col = self._char_col(sub.lineno, sub.col_offset)
                self.pos_edits[(sub.lineno, col, self.old_member)] = self.new_member

    def _inspect_owner_body_stmt(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name == self.old_member:
                self.line_edits[(stmt.lineno, self.old_member)] = self.new_member
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            self._record_class_target_or_slots(stmt.target, stmt.value)
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    self._record_class_target_or_slots(tgt, stmt.value)

    def _record_class_target_or_slots(
        self,
        target: ast.Name,
        value: ast.expr | None,
    ) -> None:
        if target.id == self.old_member:
            col = self._char_col(target.lineno, target.col_offset)
            self.pos_edits[(target.lineno, col, self.old_member)] = self.new_member
        elif target.id == "__slots__" and value:
            for sub in ast.walk(value):
                self._record_member_str(sub)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        prev_owner = self._in_owner_class
        self._in_owner_class = node.name in self.owner_classes
        for expr in (*node.decorator_list, *node.bases):
            self.visit(expr)
        for stmt in node.body:
            if self._in_owner_class:
                self._inspect_owner_body_stmt(stmt)
            was_owner = self._in_owner_class
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._in_owner_class = False
            self.visit(stmt)
            self._in_owner_class = was_owner
        self._in_owner_class = prev_owner

    def _scan_batch_dict_owners(self, call: ast.Call) -> None:
        for arg in call.args[1:3]:
            if isinstance(arg, ast.Dict):
                for k_node, v_node in zip(arg.keys, arg.values):
                    if k_node and _string_const_info(k_node)[0] in self.owner_classes:
                        self._scan_factory_member_specs(v_node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            callee = _short_callee_name(node.value.func)
            target_names = {
                child.id
                for tgt in node.targets
                for child in ast.walk(tgt)
                if isinstance(child, ast.Name)
            }
            if callee in _SINGLE_CLASS_CALLEES and (target_names & self.owner_classes):
                self._scan_factory_member_specs(node.value)
            elif callee in _BATCH_DICT_CALLEES:
                self._scan_batch_dict_owners(node.value)
        self.generic_visit(node)

    def _decorator_targets_owner(self, fn_name: str, dec_args: Sequence[ast.expr]) -> bool:
        if fn_name in self.owner_classes:
            return True
        return any(_string_const_info(a)[0] in self.owner_classes for a in dec_args[:2])

    def _visit_registered_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            dec_args = _register_decorator_args(dec)
            if dec_args and self._decorator_targets_owner(node.name, dec_args):
                self._scan_factory_member_specs(dec)
                if len(dec_args) >= 3:
                    self._record_member_str(dec_args[2])
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_registered_fn(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_registered_fn(node)

    def _line_is_eligible(self, lineno: int) -> bool:
        if not self.restrict_attr_lines:
            return True
        return lineno in self.target_attr_lines

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        if node.attr == self.old_member and self._line_is_eligible(node.lineno):
            end_line = node.end_lineno or node.lineno
            end_col = node.end_col_offset or 0
            if end_col > 0 and end_line == node.lineno:
                attr_byte_col = end_col - len(self.old_member.encode("utf-8"))
                col = self._char_col(end_line, attr_byte_col)
                self.pos_edits[(end_line, col, self.old_member)] = self.new_member
            else:
                self.line_edits[(end_line, self.old_member)] = self.new_member

    def visit_Call(self, node: ast.Call) -> None:
        callee_names = {_short_callee_name(node.func), ast.unparse(node.func)}
        if callee_names & self.keyword_callees:
            for kw in node.keywords:
                if kw.arg == self.old_member:
                    col = self._char_col(kw.lineno, kw.col_offset)
                    self.pos_edits[(kw.lineno, col, self.old_member)] = self.new_member
        self.generic_visit(node)


def rename_member_references(
    source: str,
    old_member: str,
    new_member: str,
    *,
    owner_classes: Iterable[str] = (),
    target_attr_lines: Iterable[int] = (),
    keyword_callees: Iterable[str] = (),
    validate_syntax: bool = True,
) -> str:
    """Rename a class method, field, or attribute across owners, attribute sites,
    and keyword calls."""
    if not _valid_rename_pair(old_member, new_member):
        return source
    tree = ast.parse(source)
    lines = source.splitlines()
    line_filter = frozenset(target_attr_lines)
    planner = _MemberRenamePlanner(
        lines,
        old_member,
        new_member,
        owner_classes=frozenset(owner_classes),
        target_attr_lines=line_filter,
        restrict_attr_lines=bool(line_filter),
        keyword_callees=frozenset(keyword_callees),
    )
    planner.visit(tree)
    return _apply_exact_token_replacements(
        source,
        planner.pos_edits,
        fallback_line_renames=planner.line_edits,
        validate_syntax=validate_syntax,
    )


def _is_empty_placeholder_body(body: Sequence[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if stmt.value.value is Ellipsis:
                continue
        return False
    return True


def _filter_batch_dict_arg(
    args: list[ast.expr],
    removed: frozenset[str],
) -> bool:
    dict_idx = 1 if len(args) == 2 else (2 if len(args) >= 3 else -1)
    if dict_idx < 0 or not isinstance(args[dict_idx], ast.Dict):
        return False
    old_dict = args[dict_idx]
    assert isinstance(old_dict, ast.Dict)
    new_keys: list[ast.expr | None] = []
    new_vals: list[ast.expr] = []
    for k_node, v_node in zip(old_dict.keys, old_dict.values):
        if k_node and _string_const_info(k_node)[0] in removed:
            continue
        new_keys.append(k_node)
        new_vals.append(v_node)
    args[dict_idx] = ast.Dict(keys=new_keys, values=new_vals)
    return True


def _filter_batch_seq_arg(
    callee: str,
    args: list[ast.expr],
    removed: frozenset[str],
) -> bool:
    seq_idx = 2 if callee == "declare_empty_members" else 1
    if seq_idx >= len(args) or not isinstance(args[seq_idx], (ast.Tuple, ast.List)):
        return False
    old_seq = args[seq_idx]
    assert isinstance(old_seq, (ast.Tuple, ast.List))
    kept_elts = [elt for elt in old_seq.elts if _string_const_info(elt)[0] not in removed]
    args[seq_idx] = ast.Tuple(elts=kept_elts, ctx=ast.Load())
    return True


def _rewrite_partial_batch_assign(
    stmt: ast.Assign,
    removed: frozenset[str],
    edits: list[LineSpanEdit],
) -> bool:
    if len(stmt.targets) != 1 or not isinstance(stmt.value, ast.Call):
        return False
    lhs = stmt.targets[0]
    if not isinstance(lhs, (ast.Tuple, ast.List)):
        return False
    lhs_names = [elt.id if isinstance(elt, ast.Name) else "" for elt in lhs.elts]
    if not any(name in removed for name in lhs_names):
        return False
    kept_names = [name for name in lhs_names if name and name not in removed]
    start = _stmt_start_lineno(stmt)
    end = _stmt_end_lineno(stmt)
    if not kept_names:
        edits.append(LineSpanEdit(start, end, ""))
        return True

    call = stmt.value
    callee = _short_callee_name(call.func)
    new_args = list(call.args)
    rewrote_arg = False
    if callee in _BATCH_DICT_CALLEES:
        rewrote_arg = _filter_batch_dict_arg(new_args, removed)
    elif callee in _BATCH_SEQ_CALLEES:
        rewrote_arg = _filter_batch_seq_arg(callee, new_args, removed)
    if not rewrote_arg:
        return False

    new_lhs = ast.Tuple(
        elts=[ast.Name(id=name, ctx=ast.Store()) for name in kept_names],
        ctx=ast.Store(),
    )
    new_call = ast.Call(func=call.func, args=new_args, keywords=call.keywords)
    new_assign = ast.fix_missing_locations(ast.Assign(targets=[new_lhs], value=new_call))
    indent = " " * stmt.col_offset
    rendered = "\n".join(f"{indent}{line}" for line in ast.unparse(new_assign).splitlines())
    edits.append(LineSpanEdit(start, end, rendered))
    return True


def _is_removed_registered_function(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    removed: frozenset[str],
) -> bool:
    for dec in stmt.decorator_list:
        dec_args = _register_decorator_args(dec)
        if not dec_args:
            continue
        if stmt.name in removed:
            return True
        if any(_string_const_info(a)[0] in removed for a in dec_args[:2]):
            return True
    return False


def _is_single_factory_call(expr: ast.expr | None) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    return _short_callee_name(expr.func) in _SINGLE_CLASS_CALLEES


def _is_removed_single_assign(stmt: ast.Assign, removed: frozenset[str]) -> bool:
    if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
        return False
    return stmt.targets[0].id in removed and _is_single_factory_call(stmt.value)


def _is_removed_single_ann_assign(stmt: ast.AnnAssign, removed: frozenset[str]) -> bool:
    if not isinstance(stmt.target, ast.Name):
        return False
    return stmt.target.id in removed and _is_single_factory_call(stmt.value)


def _is_empty_type_checking_if(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, ast.If) or stmt.orelse:
        return False
    if ast.unparse(stmt.test).rsplit(".", 1)[-1] != "TYPE_CHECKING":
        return False
    return _is_empty_placeholder_body(stmt.body)


def remove_nominal_classes(
    source: str,
    class_names: Iterable[str],
    *,
    prune_empty_type_checking: bool = True,
    validate_syntax: bool = True,
) -> str:
    """Remove explicit, decorator-registered, single-factory, or batch-factory nominal classes."""
    removed = frozenset(name for name in class_names if name)
    if not removed:
        return source
    tree = ast.parse(source)
    edits: list[LineSpanEdit] = []
    for stmt in tree.body:
        start = _stmt_start_lineno(stmt)
        end = _stmt_end_lineno(stmt)
        if isinstance(stmt, ast.ClassDef) and stmt.name in removed:
            edits.append(LineSpanEdit(start, end, ""))
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_removed_registered_function(stmt, removed):
                edits.append(LineSpanEdit(start, end, ""))
        elif isinstance(stmt, ast.Assign):
            if _targets_include_dunder_all(stmt.targets) and isinstance(
                stmt.value, (ast.List, ast.Tuple)
            ):
                kept_all = [
                    elt for elt in stmt.value.elts if _string_const_info(elt)[0] not in removed
                ]
                if len(kept_all) != len(stmt.value.elts):
                    new_seq: ast.expr = (
                        ast.List(elts=kept_all, ctx=ast.Load())
                        if isinstance(stmt.value, ast.List)
                        else ast.Tuple(elts=kept_all, ctx=ast.Load())
                    )
                    new_all = ast.fix_missing_locations(
                        ast.Assign(targets=stmt.targets, value=new_seq)
                    )
                    edits.append(LineSpanEdit(start, end, ast.unparse(new_all)))
                continue
            if _rewrite_partial_batch_assign(stmt, removed, edits):
                continue
            if _is_removed_single_assign(stmt, removed):
                edits.append(LineSpanEdit(start, end, ""))
        elif isinstance(stmt, ast.AnnAssign) and _is_removed_single_ann_assign(stmt, removed):
            edits.append(LineSpanEdit(start, end, ""))
        elif prune_empty_type_checking and _is_empty_type_checking_if(stmt):
            edits.append(LineSpanEdit(start, end, ""))
    if not edits:
        return source
    return apply_line_span_edits(source, edits, validate_syntax=validate_syntax)


@dataclass(frozen=True)
class DeclarationSlice:
    """Intra-module declaration SCC closure and source surgery plan for
    ``move-symbol`` / ``slice``."""

    moved_symbols: tuple[str, ...]
    extracted_blocks: tuple[str, ...]
    required_import_lines: tuple[str, ...]
    remaining_needs_from_moved: tuple[str, ...]
    moved_needs_from_remaining: tuple[str, ...]
    sccs: tuple[tuple[str, ...], ...]
    remaining_source: str


def _collect_loaded_names(stmt: ast.AST, excluded: frozenset[str]) -> set[str]:
    loaded: set[str] = set()
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in excluded:
                loaded.add(node.id)
        else:
            s_val = _string_const_info(node)[0].strip()
            if s_val.isidentifier() and s_val not in excluded:
                loaded.add(s_val)
    return loaded


def _defined_top_symbols(stmt: ast.stmt) -> tuple[str, ...]:
    if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        names = [stmt.name]
        for dec in stmt.decorator_list:
            for arg in _register_decorator_args(dec)[:2]:
                s_val = _string_const_info(arg)[0]
                if s_val and s_val not in names:
                    names.append(s_val)
        return tuple(names)
    if isinstance(stmt, ast.Assign):
        out: list[str] = []
        for tgt in stmt.targets:
            for child in ast.walk(tgt):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    if child.id != "__all__" and child.id not in out:
                        out.append(child.id)
        return tuple(out)
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return (stmt.target.id,) if stmt.target.id != "__all__" else ()
    return ()


def _tarjan_sccs(graph: Mapping[str, frozenset[str]]) -> tuple[tuple[str, ...], ...]:
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    result: list[tuple[str, ...]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)
        for succ in sorted(graph.get(node, frozenset())):
            if succ not in graph:
                continue
            if succ not in indices:
                strongconnect(succ)
                lowlink[node] = min(lowlink[node], lowlink[succ])
            elif succ in on_stack:
                lowlink[node] = min(lowlink[node], indices[succ])
        if lowlink[node] == indices[node]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == node:
                    break
            result.append(tuple(sorted(comp)))

    for v in sorted(graph):
        if v not in indices:
            strongconnect(v)
    return tuple(result)


def slice_top_level_declarations(
    source: str,
    seed_symbols: Sequence[str],
    *,
    include_private_closure: bool = True,
    validate_syntax: bool = True,
) -> DeclarationSlice:
    """Carve ``seed_symbols`` (plus exclusive private helpers) out of ``source``
    with SCC tracking."""
    tree = ast.parse(source)
    lines = source.splitlines()
    import_line_by_bound: dict[str, str] = {}
    stmt_records: list[tuple[int, int, tuple[str, ...], set[str], ast.stmt]] = []

    for stmt in tree.body:
        start = _stmt_start_lineno(stmt)
        end = _stmt_end_lineno(stmt)
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                clause = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                import_line_by_bound[bound] = f"import {clause}"
            continue
        if isinstance(stmt, ast.ImportFrom):
            mod = stmt.module or ""
            dots = "." * stmt.level
            if mod != "__future__":
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    clause = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                    import_line_by_bound[bound] = f"from {dots}{mod} import {clause}"
            continue
        defs = _defined_top_symbols(stmt)
        refs = _collect_loaded_names(stmt, frozenset(defs))
        stmt_records.append((start, end, defs, refs, stmt))

    all_defined = {sym for _, _, defs, _, _ in stmt_records for sym in defs}
    dep_graph: dict[str, set[str]] = {sym: set() for sym in all_defined}
    stmt_by_sym: dict[str, int] = {}
    for idx, (_, _, defs, refs, _) in enumerate(stmt_records):
        for sym in defs:
            stmt_by_sym[sym] = idx
            dep_graph[sym].update(refs & all_defined)

    sccs = _tarjan_sccs({k: frozenset(v) for k, v in dep_graph.items()})
    moved_stmt_indices: set[int] = {stmt_by_sym[s] for s in seed_symbols if s in stmt_by_sym}

    if include_private_closure and moved_stmt_indices:
        changed = True
        while changed:
            changed = False
            moved_syms = {sym for idx in moved_stmt_indices for sym in stmt_records[idx][2]}
            moved_refs = {ref for idx in moved_stmt_indices for ref in stmt_records[idx][3]}
            non_moved_refs = {
                ref
                for idx, (_, _, _, refs, _) in enumerate(stmt_records)
                if idx not in moved_stmt_indices
                for ref in refs
            }
            for cand in sorted(moved_refs & all_defined):
                if cand in moved_syms or cand in non_moved_refs:
                    continue
                is_private = cand.startswith("_") and not cand.startswith("__")
                if is_private:
                    cand_idx = stmt_by_sym[cand]
                    cand_defs = set(stmt_records[cand_idx][2])
                    if not (cand_defs & non_moved_refs):
                        moved_stmt_indices.add(cand_idx)
                        changed = True

    ordered_moved_indices = sorted(moved_stmt_indices)
    moved_symbols = tuple(sym for idx in ordered_moved_indices for sym in stmt_records[idx][2])
    moved_set = set(moved_symbols)
    remaining_set = all_defined - moved_set

    extracted_blocks = tuple(
        "\n".join(lines[stmt_records[idx][0] - 1 : stmt_records[idx][1]])
        for idx in ordered_moved_indices
    )
    moved_all_refs = {ref for idx in ordered_moved_indices for ref in stmt_records[idx][3]}
    remaining_all_refs = {
        ref
        for idx, (_, _, _, refs, _) in enumerate(stmt_records)
        if idx not in moved_stmt_indices
        for ref in refs
    }

    required_imports = tuple(
        dict.fromkeys(
            import_line_by_bound[ref]
            for ref in sorted(moved_all_refs)
            if ref in import_line_by_bound
        )
    )
    remaining_needs = tuple(sorted(moved_set & remaining_all_refs))
    moved_needs = tuple(sorted(remaining_set & moved_all_refs))

    removal_edits = [
        LineSpanEdit(stmt_records[idx][0], stmt_records[idx][1], "")
        for idx in ordered_moved_indices
    ]
    remaining_src = (
        apply_line_span_edits(source, removal_edits, validate_syntax=validate_syntax)
        if removal_edits
        else source
    )
    remaining_src = remove_nominal_classes(
        remaining_src,
        moved_symbols,
        prune_empty_type_checking=False,
        validate_syntax=validate_syntax,
    )
    return DeclarationSlice(
        moved_symbols=moved_symbols,
        extracted_blocks=extracted_blocks,
        required_import_lines=required_imports,
        remaining_needs_from_moved=remaining_needs,
        moved_needs_from_remaining=moved_needs,
        sccs=sccs,
        remaining_source=remaining_src,
    )

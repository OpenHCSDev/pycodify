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
                return f"{new_mod}.{dotted[len(prefix):]}"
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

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


def _short_callee_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _byte_col_to_char_col(line_text: str, byte_col: int) -> int:
    if byte_col <= 0:
        return 0
    raw = line_text.encode("utf-8")
    if byte_col >= len(raw):
        return len(line_text)
    return len(raw[:byte_col].decode("utf-8", errors="ignore"))


def _apply_exact_token_replacements(
    source: str,
    replacements_by_pos: Mapping[tuple[int, int, str], str],
    *,
    fallback_line_renames: Mapping[tuple[int, str], str] | None = None,
    validate_syntax: bool = True,
) -> str:
    if not replacements_by_pos and not fallback_line_renames:
        return source
    tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    rewritten: list[tokenize.TokenInfo] = []
    changed = False
    line_map = fallback_line_renames or {}
    for tok in tokens:
        if tok.type in (tokenize.NAME, tokenize.STRING):
            pos_key = (tok.start[0], tok.start[1], tok.string)
            line_key = (tok.start[0], tok.string)
            if pos_key in replacements_by_pos:
                tok = tok._replace(string=replacements_by_pos[pos_key])
                changed = True
            elif tok.type == tokenize.NAME and line_key in line_map:
                tok = tok._replace(string=line_map[line_key])
                changed = True
        rewritten.append(tok)
    if not changed:
        return source
    rendered = tokenize.untokenize(rewritten)
    if validate_syntax:
        ast.parse(rendered)
    return rendered


class _LocalBindingCollector(ast.NodeVisitor):
    """Collect local variable bindings and ``global`` declarations inside one
    function/comprehension scope."""

    def __init__(self) -> None:
        self.bound: set[str] = set()
        self.globals_declared: set[str] = set()

    def _record_target(self, target: ast.AST) -> None:
        for child in ast.walk(target):
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                self.bound.add(child.id)

    def visit_Global(self, node: ast.Global) -> None:
        self.globals_declared.update(node.names)

    def visit_Assign(self, node: ast.Assign) -> None:
        for tgt in node.targets:
            self._record_target(tgt)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._record_target(node.target)
        if node.value is not None:
            self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._record_target(node.target)
        self.visit(node.value)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._record_target(node.target)
        self.visit(node.value)

    def visit_For(self, node: ast.For) -> None:
        self._record_target(node.target)
        self.visit(node.iter)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._record_target(node.target)
        self.visit(node.iter)
        for stmt in node.body:
            self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._record_target(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._record_target(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bound.add(node.name)
        if node.type is not None:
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

    def _bind_named_def(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        self.bound.add(node.name)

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
    args: ast.arguments | None,
    body: Sequence[ast.AST],
    symbol: str,
) -> bool:
    collector = _LocalBindingCollector()
    if args is not None:
        all_args = [
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            *([args.vararg] if args.vararg else []),
            *([args.kwarg] if args.kwarg else []),
        ]
        for arg in all_args:
            collector.bound.add(arg.arg)
    for item in body:
        collector.visit(item)
    if symbol in collector.globals_declared:
        return False
    return symbol in collector.bound


def _quote_matching(raw_token: str, new_value: str) -> str:
    quote = "'"
    if raw_token.startswith('"""'):
        quote = '"""'
    elif raw_token.startswith(chr(39) * 3):
        quote = chr(39) * 3
    elif raw_token.startswith('"'):
        quote = '"'
    return f"{quote}{new_value}{quote}"


class _ModuleSymbolRenamePlanner(ast.NodeVisitor):
    """Plan lexical-scope-aware identifier and dynamic factory string renames for a
    module symbol."""

    def __init__(
        self,
        source_lines: Sequence[str],
        old_name: str,
        new_name: str,
        *,
        module_aliases: frozenset[str],
        include_declarations: bool,
        allowed_import_modules: frozenset[str] | None,
        current_module: str,
        is_package_init: bool,
    ) -> None:
        self.lines = source_lines
        self.old_name = old_name
        self.new_name = new_name
        self.module_aliases = module_aliases
        self.include_declarations = include_declarations
        self.allowed_import_modules = allowed_import_modules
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

    def _record_name_node(self, node: ast.Name) -> None:
        if node.id == self.old_name and self._shadow_depth == 0:
            col = self._char_col(node.lineno, node.col_offset)
            self.pos_edits[(node.lineno, col, self.old_name)] = self.new_name

    def _record_string_literal(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and node.value == self.old_name:
            col = self._char_col(node.lineno, node.col_offset)
            line_txt = self.lines[node.lineno - 1] if 1 <= node.lineno <= len(self.lines) else ""
            for quote in ('"', "'"):
                raw_tok = f"{quote}{self.old_name}{quote}"
                if line_txt[col : col + len(raw_tok)] == raw_tok:
                    self.pos_edits[(node.lineno, col, raw_tok)] = _quote_matching(
                        raw_tok, self.new_name
                    )

    def _record_header_def(self, lineno: int) -> None:
        self.line_edits[(lineno, self.old_name)] = self.new_name

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Store) and self._top_level and not self.include_declarations:
            return
        self._record_name_node(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        if (
            node.attr == self.old_name
            and isinstance(node.value, ast.Name)
            and node.value.id in self.module_aliases
            and self._shadow_depth == 0
        ):
            end_line = node.end_lineno or node.lineno
            if node.end_col_offset is not None and end_line == node.lineno:
                attr_byte_col = node.end_col_offset - len(self.old_name.encode("utf-8"))
                col = self._char_col(end_line, attr_byte_col)
                self.pos_edits[(end_line, col, self.old_name)] = self.new_name
            else:
                self.line_edits[(end_line, self.old_name)] = self.new_name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        raw_mod = node.module or ""
        abs_mod = (
            _resolve_relative_import(self.current_module, self.is_package_init, node.level, raw_mod)
            if node.level > 0 and self.current_module
            else raw_mod
        )
        mod_matches = self.allowed_import_modules is None or abs_mod in self.allowed_import_modules
        for alias in node.names:
            if alias.name == self.old_name and mod_matches:
                col = self._char_col(alias.lineno, alias.col_offset)
                self.pos_edits[(alias.lineno, col, self.old_name)] = self.new_name
                if alias.asname and alias.asname == self.old_name:
                    self._shadow_depth += 1
            elif (alias.asname or alias.name) == self.old_name and not mod_matches:
                if self._top_level:
                    self._shadow_depth += 1

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        was_top = self._top_level
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        if node.name == self.old_name and was_top and self.include_declarations:
            self._record_header_def(node.lineno)
        self._top_level = False
        for stmt in node.body:
            self.visit(stmt)
        self._top_level = was_top

    def _visit_function_like(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        was_top = self._top_level
        for dec in node.decorator_list:
            self.visit(dec)
            if (
                was_top
                and self.include_declarations
                and isinstance(dec, ast.Call)
                and _short_callee_name(dec.func) in _REGISTER_DECORATOR_CALLEES
            ):
                for arg in dec.args[:2]:
                    if isinstance(arg, ast.Constant):
                        self._record_string_literal(arg)
        for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
            self.visit(default)
        for fn_arg in [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            *([node.args.vararg] if node.args.vararg else []),
            *([node.args.kwarg] if node.args.kwarg else []),
        ]:
            if fn_arg.annotation is not None:
                self.visit(fn_arg.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        if node.name == self.old_name and was_top and self.include_declarations:
            self._record_header_def(node.lineno)
        shadows = _scope_shadows_symbol(node.args, node.body, self.old_name)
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
        for default in [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]:
            self.visit(default)
        shadows = _scope_shadows_symbol(node.args, [node.body], self.old_name)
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
        comp_bound: set[str] = set()
        for gen in generators:
            for child in ast.walk(gen.target):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    comp_bound.add(child.id)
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

    def _scan_dynamic_factory_strings(self, call: ast.Call) -> None:
        callee = _short_callee_name(call.func)
        if callee in _SINGLE_CLASS_CALLEES:
            for arg in call.args[:2]:
                if isinstance(arg, ast.Constant):
                    self._record_string_literal(arg)
        elif callee in _BATCH_DICT_CALLEES:
            for arg in call.args[1:3]:
                if isinstance(arg, ast.Dict):
                    for k_node in arg.keys:
                        if isinstance(k_node, ast.Constant):
                            self._record_string_literal(k_node)
        elif callee in _BATCH_SEQ_CALLEES:
            for arg in call.args[1:3]:
                if isinstance(arg, (ast.Tuple, ast.List)):
                    for elt in arg.elts:
                        if isinstance(elt, ast.Constant):
                            self._record_string_literal(elt)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._top_level and self.include_declarations:
            is_dunder_all = any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
            if is_dunder_all and isinstance(node.value, (ast.List, ast.Tuple)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant):
                        self._record_string_literal(elt)
            if isinstance(node.value, ast.Call):
                self._scan_dynamic_factory_strings(node.value)
        for tgt in node.targets:
            self.visit(tgt)
        self.visit(node.value)


def rename_module_symbol(
    source: str,
    old_name: str,
    new_name: str,
    *,
    module_aliases: Iterable[str] = (),
    include_declarations: bool = True,
    rewrite_import_from_modules: Iterable[str] | None = None,
    current_module: str = "",
    is_package_init: bool = False,
    validate_syntax: bool = True,
) -> str:
    """Rename a module-level class, function, or variable across declarations,
    imports, and non-shadowed scopes."""
    if not old_name or not new_name or old_name == new_name:
        return source
    tree = ast.parse(source)
    lines = source.splitlines()
    allowed = (
        frozenset(rewrite_import_from_modules) if rewrite_import_from_modules is not None else None
    )
    planner = _ModuleSymbolRenamePlanner(
        lines,
        old_name,
        new_name,
        module_aliases=frozenset(module_aliases),
        include_declarations=include_declarations,
        allowed_import_modules=allowed,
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
    """Plan AST-guided renames of class member definitions, attribute reads/writes,
    and keyword calls."""

    def __init__(
        self,
        source_lines: Sequence[str],
        old_member: str,
        new_member: str,
        *,
        owner_classes: frozenset[str],
        target_attr_lines: frozenset[int] | None,
        keyword_callees: frozenset[str],
    ) -> None:
        self.lines = source_lines
        self.old_member = old_member
        self.new_member = new_member
        self.owner_classes = owner_classes
        self.target_attr_lines = target_attr_lines
        self.keyword_callees = keyword_callees
        self.pos_edits: dict[tuple[int, int, str], str] = {}
        self.line_edits: dict[tuple[int, str], str] = {}
        self._in_owner_class: bool = False

    def _char_col(self, lineno: int, byte_col: int) -> int:
        if 1 <= lineno <= len(self.lines):
            return _byte_col_to_char_col(self.lines[lineno - 1], byte_col)
        return byte_col

    def _record_str_const(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and node.value == self.old_member:
            col = self._char_col(node.lineno, node.col_offset)
            line_txt = self.lines[node.lineno - 1] if 1 <= node.lineno <= len(self.lines) else ""
            for quote in ('"', "'"):
                raw_tok = f"{quote}{self.old_member}{quote}"
                if line_txt[col : col + len(raw_tok)] == raw_tok:
                    self.pos_edits[(node.lineno, col, raw_tok)] = _quote_matching(
                        raw_tok, self.new_member
                    )

    def _scan_factory_member_specs(self, expr: ast.AST) -> None:
        for sub in ast.walk(expr):
            if isinstance(sub, (ast.Tuple, ast.List)) and sub.elts:
                first = sub.elts[0]
                if isinstance(first, ast.Constant):
                    self._record_str_const(first)
            elif isinstance(sub, ast.Dict):
                for k_node in sub.keys:
                    if isinstance(k_node, ast.Constant):
                        self._record_str_const(k_node)
            elif isinstance(sub, ast.keyword) and sub.arg == self.old_member:
                col = self._char_col(sub.lineno, sub.col_offset)
                self.pos_edits[(sub.lineno, col, self.old_member)] = self.new_member

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        prev_owner = self._in_owner_class
        self._in_owner_class = node.name in self.owner_classes
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for stmt in node.body:
            if self._in_owner_class:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if stmt.name == self.old_member:
                        self.line_edits[(stmt.lineno, self.old_member)] = self.new_member
                elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    if stmt.target.id == self.old_member:
                        col = self._char_col(stmt.target.lineno, stmt.target.col_offset)
                        self.pos_edits[(stmt.target.lineno, col, self.old_member)] = self.new_member
                    elif stmt.target.id == "__slots__" and stmt.value is not None:
                        for sub in ast.walk(stmt.value):
                            if isinstance(sub, ast.Constant):
                                self._record_str_const(sub)
                elif isinstance(stmt, ast.Assign):
                    for tgt in stmt.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == self.old_member:
                            col = self._char_col(tgt.lineno, tgt.col_offset)
                            self.pos_edits[(tgt.lineno, col, self.old_member)] = self.new_member
                        elif isinstance(tgt, ast.Name) and tgt.id == "__slots__":
                            for sub in ast.walk(stmt.value):
                                if isinstance(sub, ast.Constant):
                                    self._record_str_const(sub)
            was_owner = self._in_owner_class
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self._in_owner_class = False
            self.visit(stmt)
            self._in_owner_class = was_owner
        self._in_owner_class = prev_owner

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
                for arg in node.value.args[1:3]:
                    if isinstance(arg, ast.Dict):
                        for k_node, v_node in zip(arg.keys, arg.values):
                            if (
                                isinstance(k_node, ast.Constant)
                                and isinstance(k_node.value, str)
                                and k_node.value in self.owner_classes
                                and v_node is not None
                            ):
                                self._scan_factory_member_specs(v_node)
        self.generic_visit(node)

    def _visit_registered_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and _short_callee_name(dec.func) in _REGISTER_DECORATOR_CALLEES
            ):
                if node.name in self.owner_classes or any(
                    isinstance(a, ast.Constant) and a.value in self.owner_classes
                    for a in dec.args[:2]
                ):
                    self._scan_factory_member_specs(dec)
                    if len(dec.args) >= 3 and isinstance(dec.args[2], ast.Constant):
                        self._record_str_const(dec.args[2])
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_registered_fn(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_registered_fn(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.visit(node.value)
        if node.attr == self.old_member:
            if self.target_attr_lines is None or node.lineno in self.target_attr_lines:
                end_line = node.end_lineno or node.lineno
                if node.end_col_offset is not None and end_line == node.lineno:
                    attr_byte_col = node.end_col_offset - len(self.old_member.encode("utf-8"))
                    col = self._char_col(end_line, attr_byte_col)
                    self.pos_edits[(end_line, col, self.old_member)] = self.new_member
                else:
                    self.line_edits[(end_line, self.old_member)] = self.new_member

    def visit_Call(self, node: ast.Call) -> None:
        callee_short = _short_callee_name(node.func)
        callee_full = ast.unparse(node.func)
        matches_callee = bool({callee_short, callee_full} & self.keyword_callees)
        if matches_callee:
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
    target_attr_lines: frozenset[int] | None = None,
    keyword_callees: Iterable[str] = (),
    validate_syntax: bool = True,
) -> str:
    """Rename a class method, field, or attribute across explicit/dynamic owners,
    attribute sites, and keyword calls."""
    if not old_member or not new_member or old_member == new_member:
        return source
    tree = ast.parse(source)
    lines = source.splitlines()
    planner = _MemberRenamePlanner(
        lines,
        old_member,
        new_member,
        owner_classes=frozenset(owner_classes),
        target_attr_lines=target_attr_lines,
        keyword_callees=frozenset(keyword_callees),
    )
    planner.visit(tree)
    return _apply_exact_token_replacements(
        source,
        planner.pos_edits,
        fallback_line_renames=planner.line_edits,
        validate_syntax=validate_syntax,
    )


def _stmt_start_lineno(stmt: ast.stmt) -> int:
    if (
        isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and stmt.decorator_list
    ):
        return min(stmt.lineno, *(d.lineno for d in stmt.decorator_list))
    return stmt.lineno


def _stmt_end_lineno(stmt: ast.stmt) -> int:
    return stmt.end_lineno or stmt.lineno


def _is_empty_placeholder_body(body: Sequence[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if stmt.value.value is Ellipsis:
                continue
        return False
    return True


def _rewrite_partial_batch_assign(
    stmt: ast.Assign,
    removed: frozenset[str],
) -> LineSpanEdit | None:
    if len(stmt.targets) != 1 or not isinstance(stmt.value, ast.Call):
        return None
    lhs = stmt.targets[0]
    if not isinstance(lhs, (ast.Tuple, ast.List)):
        return None
    lhs_names = [elt.id if isinstance(elt, ast.Name) else "" for elt in lhs.elts]
    if not any(name in removed for name in lhs_names):
        return None
    kept_names = [name for name in lhs_names if name and name not in removed]
    start = _stmt_start_lineno(stmt)
    end = _stmt_end_lineno(stmt)
    if not kept_names:
        return LineSpanEdit(start, end, "")

    call = stmt.value
    callee = _short_callee_name(call.func)
    new_args = list(call.args)
    if callee in _BATCH_DICT_CALLEES:
        dict_idx = 1 if len(new_args) == 2 else (2 if len(new_args) >= 3 else -1)
        if dict_idx < 0 or not isinstance(new_args[dict_idx], ast.Dict):
            return None
        old_dict = new_args[dict_idx]
        assert isinstance(old_dict, ast.Dict)
        new_keys: list[ast.expr | None] = []
        new_vals: list[ast.expr] = []
        for k_node, v_node in zip(old_dict.keys, old_dict.values):
            if (
                isinstance(k_node, ast.Constant)
                and isinstance(k_node.value, str)
                and k_node.value in removed
            ):
                continue
            new_keys.append(k_node)
            new_vals.append(v_node)
        new_args[dict_idx] = ast.Dict(keys=new_keys, values=new_vals)
    elif callee in _BATCH_SEQ_CALLEES:
        seq_idx = 2 if callee == "declare_empty_members" else 1
        if seq_idx >= len(new_args) or not isinstance(new_args[seq_idx], (ast.Tuple, ast.List)):
            return None
        old_seq = new_args[seq_idx]
        assert isinstance(old_seq, (ast.Tuple, ast.List))
        kept_elts = [
            elt
            for elt in old_seq.elts
            if not (
                isinstance(elt, ast.Constant)
                and isinstance(elt.value, str)
                and elt.value in removed
            )
        ]
        new_args[seq_idx] = ast.Tuple(elts=kept_elts, ctx=ast.Load())
    else:
        return None

    new_lhs = ast.Tuple(
        elts=[ast.Name(id=name, ctx=ast.Store()) for name in kept_names],
        ctx=ast.Store(),
    )
    new_call = ast.Call(func=call.func, args=new_args, keywords=call.keywords)
    new_assign = ast.fix_missing_locations(ast.Assign(targets=[new_lhs], value=new_call))
    indent = " " * stmt.col_offset
    rendered = "\n".join(f"{indent}{line}" for line in ast.unparse(new_assign).splitlines())
    return LineSpanEdit(start, end, rendered)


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
            is_reg = any(
                isinstance(d, ast.Call)
                and _short_callee_name(d.func) in _REGISTER_DECORATOR_CALLEES
                and (
                    stmt.name in removed
                    or any(isinstance(a, ast.Constant) and a.value in removed for a in d.args[:2])
                )
                for d in stmt.decorator_list
            )
            if is_reg:
                edits.append(LineSpanEdit(start, end, ""))
        elif isinstance(stmt, ast.Assign):
            is_dunder_all = any(isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets)
            if is_dunder_all and isinstance(stmt.value, (ast.List, ast.Tuple)):
                kept_all = [
                    elt
                    for elt in stmt.value.elts
                    if not (
                        isinstance(elt, ast.Constant)
                        and isinstance(elt.value, str)
                        and elt.value in removed
                    )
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
            partial = _rewrite_partial_batch_assign(stmt, removed)
            if partial is not None:
                edits.append(partial)
                continue
            if (
                len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id in removed
                and isinstance(stmt.value, ast.Call)
                and _short_callee_name(stmt.value.func) in _SINGLE_CLASS_CALLEES
            ):
                edits.append(LineSpanEdit(start, end, ""))
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id in removed
            and isinstance(stmt.value, ast.Call)
            and _short_callee_name(stmt.value.func) in _SINGLE_CLASS_CALLEES
        ):
            edits.append(LineSpanEdit(start, end, ""))
        elif (
            prune_empty_type_checking
            and isinstance(stmt, ast.If)
            and ast.unparse(stmt.test).rsplit(".", 1)[-1] == "TYPE_CHECKING"
            and not stmt.orelse
            and _is_empty_placeholder_body(stmt.body)
        ):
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
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if val and val.isidentifier() and val not in excluded:
                loaded.add(val)
    return loaded


def _defined_top_symbols(stmt: ast.stmt) -> tuple[str, ...]:
    if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        names = [stmt.name]
        for dec in stmt.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and _short_callee_name(dec.func) in _REGISTER_DECORATOR_CALLEES
            ):
                for arg in dec.args[:2]:
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and arg.value not in names
                    ):
                        names.append(arg.value)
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
    """Carve ``seed_symbols`` (plus exclusive private helpers) out of ``source`` with
    SCC & import tracking."""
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
                if cand in moved_syms:
                    continue
                is_private = cand.startswith("_") and not cand.startswith("__")
                if is_private and cand not in non_moved_refs:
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

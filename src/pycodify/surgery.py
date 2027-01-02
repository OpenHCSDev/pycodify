"""AST-validated Python module line-span, import, and token-rename surgery."""

from __future__ import annotations

import ast
import io
import re
import textwrap
import tokenize
from collections.abc import Callable, Iterable, Mapping, Sequence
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


def replace_ast_expr_spans(
    source: str,
    replacements: Sequence[tuple[int, int, int, int, str]],
    *,
    validate_syntax: bool = True,
) -> str:
    """Apply non-overlapping ``(start_ln, start_byte_col, end_ln, end_byte_col, text)`` edits."""
    if not replacements:
        return source
    lines = source.splitlines(keepends=True)
    line_starts = [0]
    for line in lines:
        line_starts.append(line_starts[-1] + len(line))
    spans: list[tuple[int, int, str]] = []
    for s_ln, s_col, e_ln, e_col, rep_txt in replacements:
        s_line_bytes = lines[s_ln - 1].encode("utf-8")
        e_line_bytes = lines[e_ln - 1].encode("utf-8")
        s_idx = line_starts[s_ln - 1] + len(s_line_bytes[:s_col].decode("utf-8"))
        e_idx = line_starts[e_ln - 1] + len(e_line_bytes[:e_col].decode("utf-8"))
        spans.append((s_idx, e_idx, rep_txt))
    spans.sort(key=lambda item: (-item[0], -item[1]))
    out = source
    last_start = len(out) + 1
    for s_idx, e_idx, rep_txt in spans:
        if e_idx <= last_start:
            out = out[:s_idx] + rep_txt + out[e_idx:]
            last_start = s_idx
    if validate_syntax:
        ast.parse(out)
    return out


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


def _compute_top_level_insertion_line(
    tree: ast.Module,
    after_imports_line: int,
    *,
    before_symbols: frozenset[str],
    after_module_constants: bool,
) -> int:
    if not before_symbols and not after_module_constants:
        return after_imports_line
    extractor = _TopDefinedSymbolsExtractor({})
    const_checker = _TopModuleConstantChecker()
    insert_at = after_imports_line
    past_constants = False
    for stmt in tree.body:
        end_ln = _stmt_end_lineno(stmt)
        if end_ln <= after_imports_line:
            continue
        is_imp, defined = extractor.inspect(stmt)
        if is_imp:
            if not past_constants:
                insert_at = end_ln
            continue
        start_ln = _stmt_start_lineno(stmt)
        if before_symbols and (before_symbols & set(defined)):
            return max(after_imports_line, start_ln - 1)
        if after_module_constants and not past_constants:
            if const_checker.is_constant_stmt(stmt):
                insert_at = end_ln
            else:
                past_constants = True
                if not before_symbols:
                    return max(after_imports_line, start_ln - 1)
    return insert_at


def insert_top_level_declarations(
    source: str,
    declarations: Sequence[str],
    *,
    before_symbols: Iterable[str] = (),
    after_module_constants: bool = False,
    validate_syntax: bool = True,
) -> str:
    """Insert formatted top-level declaration blocks after imports or before target symbols."""
    clean_decls = [decl.rstrip() for decl in declarations if decl.strip()]
    if not clean_decls:
        return source
    tree = ast.parse(source)
    scanner = _HeaderScanner()
    scanner.scan(tree)
    lines = source.splitlines()
    insert_at = _compute_top_level_insertion_line(
        tree,
        scanner.after_imports_line,
        before_symbols=frozenset(s for s in before_symbols if s),
        after_module_constants=after_module_constants,
    )
    block = "\n\n\n".join(clean_decls)
    prefix_blank = (
        ["", ""]
        if insert_at > 0 and lines[insert_at - 1].strip()
        else ([""] if insert_at > 0 and (insert_at < 2 or lines[insert_at - 2].strip()) else [])
    )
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


class _FunctionDefPairMixin(ast.NodeVisitor):
    """Route ``visit_FunctionDef`` and ``visit_AsyncFunctionDef`` to ``_visit_fn``."""

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        del node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_fn(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_fn(node)


class _SingleNodeExtractor(ast.NodeVisitor):
    """Base single-node AST visitor using nominal ``visit_*`` dispatch."""

    def generic_visit(self, node: ast.AST) -> None:
        del node


class _CtxFlagExtractor(_SingleNodeExtractor):
    """Classify ``ast.expr_context`` into ``is_store`` and ``is_load``."""

    def __init__(self) -> None:
        self.is_store: bool = False
        self.is_load: bool = False

    def visit_Store(self, node: ast.Store) -> None:
        del node
        self.is_store = True

    def visit_Load(self, node: ast.Load) -> None:
        del node
        self.is_load = True


@dataclass(frozen=True)
class _NameNodeInfo:
    """Extracted identifier and context facts from an AST node."""

    is_name: bool = False
    ident: str = ""
    lineno: int = 0
    col_offset: int = 0
    is_store: bool = False
    is_load: bool = False


class _NameNodeExtractor(_SingleNodeExtractor):
    """Extract ``_NameNodeInfo`` when an AST node is an ``ast.Name``."""

    def __init__(self) -> None:
        self.info: _NameNodeInfo = _NameNodeInfo()

    def of(self, node: ast.AST) -> _NameNodeInfo:
        self.info = _NameNodeInfo()
        self.visit(node)
        return self.info

    def visit_Name(self, node: ast.Name) -> None:
        ctx = _CtxFlagExtractor()
        ctx.visit(node.ctx)
        self.info = _NameNodeInfo(
            is_name=True,
            ident=node.id,
            lineno=node.lineno,
            col_offset=node.col_offset,
            is_store=ctx.is_store,
            is_load=ctx.is_load,
        )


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
        self.found: tuple[str, int, int] = ("", 0, 0)

    def of(self, node: ast.AST) -> tuple[str, int, int]:
        self.found = ("", 0, 0)
        self.visit(node)
        return self.found

    def visit_Constant(self, node: ast.Constant) -> None:
        rendered = ast.unparse(node)
        if rendered[:1] in _SIMPLE_QUOTES:
            self.found = (str(node.value), node.lineno, node.col_offset)


class _CallNodeExtractor(_SingleNodeExtractor):
    """Unwrap an ``ast.Call`` into a 0-or-1-element list."""

    def __init__(self) -> None:
        self.calls: list[ast.Call] = []

    def of(self, node: ast.AST) -> list[ast.Call]:
        self.calls = []
        self.visit(node)
        return self.calls

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(node)


class _DictNodeExtractor(_SingleNodeExtractor):
    """Unwrap an ``ast.Dict`` into a 0-or-1-element list."""

    def __init__(self) -> None:
        self.dicts: list[ast.Dict] = []

    def of(self, node: ast.AST) -> list[ast.Dict]:
        self.dicts = []
        self.visit(node)
        return self.dicts

    def visit_Dict(self, node: ast.Dict) -> None:
        self.dicts.append(node)


@dataclass(frozen=True)
class _SeqNodeInfo:
    """Extracted sequence container facts from ``ast.Tuple`` or ``ast.List``."""

    is_seq: bool = False
    is_list: bool = False
    elts: tuple[ast.expr, ...] = ()


class _SeqNodeExtractor(_SingleNodeExtractor):
    """Extract ``_SeqNodeInfo`` from ``ast.Tuple`` or ``ast.List``."""

    def __init__(self) -> None:
        self.info: _SeqNodeInfo = _SeqNodeInfo()

    def of(self, node: ast.AST) -> _SeqNodeInfo:
        self.info = _SeqNodeInfo()
        self.visit(node)
        return self.info

    def visit_Tuple(self, node: ast.Tuple) -> None:
        self.info = _SeqNodeInfo(is_seq=True, is_list=False, elts=tuple(node.elts))

    def visit_List(self, node: ast.List) -> None:
        self.info = _SeqNodeInfo(is_seq=True, is_list=True, elts=tuple(node.elts))


class _KeywordNodeExtractor(_SingleNodeExtractor):
    """Unwrap an ``ast.keyword`` into a 0-or-1-element list."""

    def __init__(self) -> None:
        self.keywords: list[ast.keyword] = []

    def of(self, node: ast.AST) -> list[ast.keyword]:
        self.keywords = []
        self.visit(node)
        return self.keywords

    def visit_keyword(self, node: ast.keyword) -> None:
        self.keywords.append(node)


class _PlaceholderStmtChecker(_SingleNodeExtractor):
    """Recognize ``pass`` and ``...`` placeholder statements."""

    def __init__(self) -> None:
        self.is_placeholder: bool = False

    def of(self, stmt: ast.stmt) -> bool:
        self.is_placeholder = False
        self.visit(stmt)
        return self.is_placeholder

    def visit_Pass(self, node: ast.Pass) -> None:
        del node
        self.is_placeholder = True

    def visit_Expr(self, node: ast.Expr) -> None:
        if ast.unparse(node.value).strip() == "...":
            self.is_placeholder = True


def _name_info(node: ast.AST) -> _NameNodeInfo:
    return _NameNodeExtractor().of(node)


def _short_callee_name(expr: ast.AST) -> str:
    return _CalleeNameExtractor().of(expr)


def _stmt_start_lineno(stmt: ast.stmt) -> int:
    return _StmtStartExtractor().of(stmt)


def _stmt_end_lineno(stmt: ast.stmt) -> int:
    return stmt.end_lineno or stmt.lineno


def _string_const_info(node: ast.AST) -> tuple[str, int, int]:
    return _StringLiteralExtractor().of(node)


def _as_calls(node: ast.AST) -> list[ast.Call]:
    return _CallNodeExtractor().of(node)


def _as_dicts(node: ast.AST) -> list[ast.Dict]:
    return _DictNodeExtractor().of(node)


def _seq_info(node: ast.AST) -> _SeqNodeInfo:
    return _SeqNodeExtractor().of(node)


def _register_decorator_args(dec: ast.expr) -> tuple[ast.expr, ...]:
    for call in _as_calls(dec):
        if _short_callee_name(call.func) in _REGISTER_DECORATOR_CALLEES:
            return tuple(call.args)
    return ()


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


def _stored_target_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    for child in ast.walk(target):
        info = _name_info(child)
        if info.is_store and info.ident not in names:
            names.append(info.ident)
    return names


def _never_ignore_import_alias(node: ast.ImportFrom, alias: ast.alias) -> bool:
    del node, alias
    return False


class _LocalBindingCollector(ast.NodeVisitor):
    """Collect local bindings and ``global`` declarations inside one lexical scope."""

    def __init__(
        self,
        ignored_import_alias: Callable[
            [ast.ImportFrom, ast.alias], bool
        ] = _never_ignore_import_alias,
    ) -> None:
        self.bound: set[str] = set()
        self.globals_declared: set[str] = set()
        self._ignored_import_alias = ignored_import_alias

    def _record_target(self, target: ast.AST) -> None:
        self.bound.update(_stored_target_names(target))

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
            if alias.name != "*" and not self._ignored_import_alias(node, alias):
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
    ignored_import_alias: Callable[[ast.ImportFrom, ast.alias], bool] = _never_ignore_import_alias,
) -> bool:
    collector = _LocalBindingCollector(ignored_import_alias)
    collector.bound.update(arg_names)
    for item in body:
        collector.visit(item)
    if symbol in collector.globals_declared:
        return False
    return symbol in collector.bound


class _CharColumnRenamePlanner(ast.NodeVisitor):
    """Shared token-position and UTF-8 column index state for AST rename planners."""

    def __init__(self, source_lines: Sequence[str]) -> None:
        self.lines = source_lines
        self.pos_edits: dict[tuple[int, int, str], str] = {}
        self.line_edits: dict[tuple[int, str], str] = {}

    def _char_col(self, lineno: int, byte_col: int) -> int:
        if 1 <= lineno <= len(self.lines):
            return _byte_col_to_char_col(self.lines[lineno - 1], byte_col)
        return byte_col


class _ModuleSymbolRenamePlanner(_CharColumnRenamePlanner):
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
        super().__init__(source_lines)
        self.old_name = old_name
        self.new_name = new_name
        self.module_aliases = module_aliases
        self.include_declarations = include_declarations
        self.allowed_import_modules = allowed_import_modules
        self.restrict_import_modules = restrict_import_modules
        self.current_module = current_module
        self.is_package_init = is_package_init
        self._word_pat = re.compile(rf"\b{re.escape(old_name)}\b")
        self._shadow_depth: int = 0
        self._top_level: bool = True

    def _is_renamed_direct_import_alias(self, node: ast.ImportFrom, alias: ast.alias) -> bool:
        if alias.name != self.old_name or bool(alias.asname):
            return False
        return self._import_module_matches(node)

    def _record_annotation_strings(self, expr: ast.expr) -> None:
        if self._shadow_depth != 0:
            return
        for sub in ast.walk(expr):
            s_val, lineno, byte_col = _string_const_info(sub)
            if not s_val or not self._word_pat.search(s_val):
                continue
            if not (1 <= lineno <= len(self.lines)):
                continue
            line_txt = self.lines[lineno - 1]
            col = _byte_col_to_char_col(line_txt, byte_col)
            replaced = self._word_pat.sub(self.new_name, s_val)
            for quote in _SIMPLE_QUOTES:
                raw_tok = f"{quote}{s_val}{quote}"
                if line_txt[col : col + len(raw_tok)] == raw_tok:
                    self.pos_edits[(lineno, col, raw_tok)] = _quote_matching(raw_tok, replaced)

    def _can_edit_top_decl(self, was_top: bool) -> bool:
        return was_top and self.include_declarations

    def _is_alias_target_attr(self, node: ast.Attribute) -> bool:
        if node.attr != self.old_name or self._shadow_depth != 0:
            return False
        base_info = _name_info(node.value)
        return base_info.is_name and base_info.ident in self.module_aliases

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
        ctx_flags = _CtxFlagExtractor()
        ctx_flags.visit(node.ctx)
        is_top_store = ctx_flags.is_store and self._top_level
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
                if alias.asname == self.old_name and self._top_level:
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
                self._record_annotation_strings(fn_arg.annotation)
                self.visit(fn_arg.annotation)
        if node.returns:
            self._record_annotation_strings(node.returns)
            self.visit(node.returns)
        if edit_decl and node.name == self.old_name:
            self.line_edits[(node.lineno, self.old_name)] = self.new_name
        shadows = _scope_shadows_symbol(
            (a.arg for a in fn_args),
            node.body,
            self.old_name,
            self._is_renamed_direct_import_alias,
        )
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
        comp_bound = {ident for gen in generators for ident in _stored_target_names(gen.target)}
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
        tail_args = call.args[1:3]
        if callee in _SINGLE_CLASS_CALLEES:
            self._record_str_seq(call.args[:2])
        elif callee in _BATCH_DICT_CALLEES:
            for arg in tail_args:
                for dict_node in _as_dicts(arg):
                    self._record_str_seq(k for k in dict_node.keys if k)
        elif callee in _BATCH_SEQ_CALLEES:
            for arg in tail_args:
                seq = _seq_info(arg)
                if seq.is_seq:
                    self._record_str_seq(seq.elts)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._can_edit_top_decl(self._top_level):
            val_seq = _seq_info(node.value)
            if _targets_include_dunder_all(node.targets) and val_seq.is_seq:
                self._record_str_seq(val_seq.elts)
            for call in _as_calls(node.value):
                self._scan_dynamic_factory_strings(call)
        for tgt in node.targets:
            self.visit(tgt)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.target)
        self._record_annotation_strings(node.annotation)
        self.visit(node.annotation)
        if node.value:
            self.visit(node.value)


def _targets_include_dunder_all(targets: Sequence[ast.expr]) -> bool:
    return any(_name_info(t).ident == "__all__" for t in targets)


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


class _OwnerBodyStmtInspector(_SingleNodeExtractor):
    """Inspect one direct statement inside an owner ``ClassDef`` body."""

    def __init__(self, planner: _MemberRenamePlanner) -> None:
        self.planner = planner
        self.opens_nested_scope: bool = False

    def inspect(self, stmt: ast.stmt, *, in_owner: bool) -> bool:
        self.opens_nested_scope = False
        self._active_owner = in_owner
        self.visit(stmt)
        return self.opens_nested_scope

    def _visit_method(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.opens_nested_scope = True
        if self._active_owner and node.name == self.planner.old_member:
            self.planner.line_edits[(node.lineno, self.planner.old_member)] = (
                self.planner.new_member
            )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_method(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_method(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        del node
        self.opens_nested_scope = True

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self._active_owner:
            info = _name_info(node.target)
            if info.is_name:
                self.planner.record_class_target_or_slots(info, node.value)

    def visit_Assign(self, node: ast.Assign) -> None:
        if self._active_owner:
            for tgt in node.targets:
                info = _name_info(tgt)
                if info.is_name:
                    self.planner.record_class_target_or_slots(info, node.value)


class _MemberRenamePlanner(_CharColumnRenamePlanner):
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
        super().__init__(source_lines)
        self.old_member = old_member
        self.new_member = new_member
        self.owner_classes = owner_classes
        self.target_attr_lines = target_attr_lines
        self.restrict_attr_lines = restrict_attr_lines
        self.keyword_callees = keyword_callees
        self._in_owner_class: bool = False

    def _record_member_str(self, node: ast.AST) -> None:
        _record_constant_rename(self.lines, node, self.old_member, self.new_member, self.pos_edits)

    def _scan_factory_member_specs(self, expr: ast.AST) -> None:
        kw_extractor = _KeywordNodeExtractor()
        for sub in ast.walk(expr):
            seq = _seq_info(sub)
            if seq.elts:
                self._record_member_str(seq.elts[0])
                continue
            for dict_node in _as_dicts(sub):
                for k_node in dict_node.keys:
                    if k_node:
                        self._record_member_str(k_node)
            for kw_node in kw_extractor.of(sub):
                if kw_node.arg == self.old_member:
                    col = self._char_col(kw_node.lineno, kw_node.col_offset)
                    self.pos_edits[(kw_node.lineno, col, self.old_member)] = self.new_member

    def record_class_target_or_slots(
        self,
        target: _NameNodeInfo,
        value: ast.expr | None,
    ) -> None:
        if target.ident == self.old_member:
            col = self._char_col(target.lineno, target.col_offset)
            self.pos_edits[(target.lineno, col, self.old_member)] = self.new_member
        elif target.ident == "__slots__" and value:
            for sub in ast.walk(value):
                self._record_member_str(sub)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        prev_owner = self._in_owner_class
        self._in_owner_class = node.name in self.owner_classes
        for expr in (*node.decorator_list, *node.bases):
            self.visit(expr)
        inspector = _OwnerBodyStmtInspector(self)
        for stmt in node.body:
            opens_scope = inspector.inspect(stmt, in_owner=self._in_owner_class)
            was_owner = self._in_owner_class
            if opens_scope:
                self._in_owner_class = False
            self.visit(stmt)
            self._in_owner_class = was_owner
        self._in_owner_class = prev_owner

    def _scan_batch_dict_owners(self, call: ast.Call) -> None:
        for arg in call.args[1:3]:
            for dict_node in _as_dicts(arg):
                for k_node, v_node in zip(dict_node.keys, dict_node.values):
                    if k_node and _string_const_info(k_node)[0] in self.owner_classes:
                        self._scan_factory_member_specs(v_node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for call in _as_calls(node.value):
            callee = _short_callee_name(call.func)
            target_names = {ident for tgt in node.targets for ident in _stored_target_names(tgt)}
            if callee in _SINGLE_CLASS_CALLEES and (target_names & self.owner_classes):
                self._scan_factory_member_specs(call)
            elif callee in _BATCH_DICT_CALLEES:
                self._scan_batch_dict_owners(call)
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
    """Rename a class member across owners, attribute sites, and keyword calls."""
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
    checker = _PlaceholderStmtChecker()
    return all(checker.of(stmt) for stmt in body)


def _filter_batch_dict_arg(
    args: list[ast.expr],
    removed: frozenset[str],
) -> bool:
    dict_idx = 1 if len(args) == 2 else (2 if len(args) >= 3 else -1)
    if dict_idx < 0:
        return False
    dicts = _as_dicts(args[dict_idx])
    if not dicts:
        return False
    old_dict = dicts[0]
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
    if seq_idx >= len(args):
        return False
    old_seq = _seq_info(args[seq_idx])
    if not old_seq.is_seq:
        return False
    kept_elts = [elt for elt in old_seq.elts if _string_const_info(elt)[0] not in removed]
    args[seq_idx] = ast.Tuple(elts=kept_elts, ctx=ast.Load())
    return True


def _rewrite_partial_batch_assign(
    stmt: ast.Assign,
    removed: frozenset[str],
    edits: list[LineSpanEdit],
) -> bool:
    calls = _as_calls(stmt.value)
    if len(stmt.targets) != 1 or not calls:
        return False
    lhs_seq = _seq_info(stmt.targets[0])
    if not lhs_seq.is_seq:
        return False
    lhs_names = [_name_info(elt).ident for elt in lhs_seq.elts]
    if not any(name in removed for name in lhs_names):
        return False
    kept_names = [name for name in lhs_names if name and name not in removed]
    start = _stmt_start_lineno(stmt)
    end = _stmt_end_lineno(stmt)
    if not kept_names:
        edits.append(LineSpanEdit(start, end, ""))
        return True

    call = calls[0]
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
    if not expr:
        return False
    return any(_short_callee_name(c.func) in _SINGLE_CLASS_CALLEES for c in _as_calls(expr))


class _TopClassRemovalStmtVisitor(_FunctionDefPairMixin, _SingleNodeExtractor):
    """Collect ``LineSpanEdit`` deletions for removed explicit or dynamic nominal classes."""

    def __init__(
        self,
        removed: frozenset[str],
        *,
        prune_empty_type_checking: bool,
    ) -> None:
        self.removed = removed
        self.prune_empty_type_checking = prune_empty_type_checking
        self.edits: list[LineSpanEdit] = []

    def _span(self, stmt: ast.stmt) -> tuple[int, int]:
        return (_stmt_start_lineno(stmt), _stmt_end_lineno(stmt))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name in self.removed:
            start, end = self._span(node)
            self.edits.append(LineSpanEdit(start, end, ""))

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if _is_removed_registered_function(node, self.removed):
            start, end = self._span(node)
            self.edits.append(LineSpanEdit(start, end, ""))

    def visit_Assign(self, node: ast.Assign) -> None:
        start, end = self._span(node)
        val_seq = _seq_info(node.value)
        if _targets_include_dunder_all(node.targets) and val_seq.is_seq:
            kept_all = [
                elt for elt in val_seq.elts if _string_const_info(elt)[0] not in self.removed
            ]
            if len(kept_all) != len(val_seq.elts):
                new_seq: ast.expr = (
                    ast.List(elts=kept_all, ctx=ast.Load())
                    if val_seq.is_list
                    else ast.Tuple(elts=kept_all, ctx=ast.Load())
                )
                new_all = ast.fix_missing_locations(ast.Assign(targets=node.targets, value=new_seq))
                self.edits.append(LineSpanEdit(start, end, ast.unparse(new_all)))
            return
        if _rewrite_partial_batch_assign(node, self.removed, self.edits):
            return
        if len(node.targets) == 1:
            lhs_name = _name_info(node.targets[0]).ident
            if lhs_name in self.removed and _is_single_factory_call(node.value):
                self.edits.append(LineSpanEdit(start, end, ""))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        lhs_name = _name_info(node.target).ident
        if lhs_name in self.removed and _is_single_factory_call(node.value):
            start, end = self._span(node)
            self.edits.append(LineSpanEdit(start, end, ""))

    def visit_If(self, node: ast.If) -> None:
        if not self.prune_empty_type_checking or node.orelse:
            return
        is_tc = ast.unparse(node.test).rsplit(".", 1)[-1] == "TYPE_CHECKING"
        if is_tc and _is_empty_placeholder_body(node.body):
            start, end = self._span(node)
            self.edits.append(LineSpanEdit(start, end, ""))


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
    visitor = _TopClassRemovalStmtVisitor(
        removed,
        prune_empty_type_checking=prune_empty_type_checking,
    )
    for stmt in tree.body:
        visitor.visit(stmt)
    if not visitor.edits:
        return source
    after = apply_line_span_edits(source, visitor.edits, validate_syntax=validate_syntax)
    if prune_empty_type_checking:
        remaining_loads = _collect_loaded_names(ast.parse(after), frozenset())
        if "TYPE_CHECKING" not in remaining_loads:
            return prune_imported_symbols(
                after,
                (("typing", "TYPE_CHECKING"), ("typing_extensions", "TYPE_CHECKING")),
                prune_empty_type_checking=False,
                validate_syntax=validate_syntax,
            )
    return after


class _TopModuleConstantChecker(_SingleNodeExtractor):
    """Identify module-level non-class-factory constant/type-alias statements."""

    def __init__(self) -> None:
        self.is_const: bool = False

    def is_constant_stmt(self, stmt: ast.stmt) -> bool:
        self.is_const = False
        self.visit(stmt)
        return self.is_const

    def visit_Assign(self, node: ast.Assign) -> None:
        if _is_single_factory_call(node.value):
            return
        for call in _as_calls(node.value):
            if _short_callee_name(call.func) in (_BATCH_DICT_CALLEES | _BATCH_SEQ_CALLEES):
                return
        self.is_const = True

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not _is_single_factory_call(node.value):
            self.is_const = True


class _EmptyTypeCheckingPruner(_SingleNodeExtractor):
    """Collect deletions for empty top-level ``if TYPE_CHECKING:`` blocks."""

    def __init__(self) -> None:
        self.edits: list[LineSpanEdit] = []

    def visit_If(self, node: ast.If) -> None:
        if node.orelse:
            return
        is_tc = ast.unparse(node.test).rsplit(".", 1)[-1] == "TYPE_CHECKING"
        if is_tc and _is_empty_placeholder_body(node.body):
            self.edits.append(LineSpanEdit(_stmt_start_lineno(node), _stmt_end_lineno(node), ""))


def _prune_empty_type_checking_blocks(source: str, *, validate_syntax: bool = True) -> str:
    tree = ast.parse(source)
    pruner = _EmptyTypeCheckingPruner()
    for stmt in tree.body:
        pruner.visit(stmt)
    if not pruner.edits:
        return source
    after = apply_line_span_edits(source, pruner.edits, validate_syntax=validate_syntax)
    remaining_loads = _collect_loaded_names(ast.parse(after), frozenset())
    if "TYPE_CHECKING" not in remaining_loads:
        return prune_imported_symbols(
            after,
            (("typing", "TYPE_CHECKING"), ("typing_extensions", "TYPE_CHECKING")),
            prune_empty_type_checking=False,
            validate_syntax=validate_syntax,
        )
    return after


class _ImportFromSymbolPruner(ast.NodeVisitor):
    """Prune ``(resolved_module, symbol)`` aliases from ``from ... import ...`` statements."""

    def __init__(
        self,
        pruned_pairs: frozenset[tuple[str, str]],
        *,
        current_module: str,
        is_package_init: bool,
    ) -> None:
        self.pruned_pairs = pruned_pairs
        self.current_module = current_module
        self.is_package_init = is_package_init
        self.edits: dict[tuple[int, int], LineSpanEdit] = {}
        self._suite_len: int = 0

    def _visit_suite(self, stmts: Sequence[ast.stmt]) -> None:
        prev_len = self._suite_len
        self._suite_len = len(stmts)
        for stmt in stmts:
            self.visit(stmt)
        self._suite_len = prev_len

    def visit_Module(self, node: ast.Module) -> None:
        prev_len = self._suite_len
        self._suite_len = 0
        for stmt in node.body:
            self.visit(stmt)
        self._suite_len = prev_len

    def visit_If(self, node: ast.If) -> None:
        self._visit_suite(node.body)
        self._visit_suite(node.orelse)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_suite(node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_suite(node.body)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_suite(node.body)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_suite(node.body)
        for handler in node.handlers:
            self._visit_suite(handler.body)
        self._visit_suite(node.orelse)
        self._visit_suite(node.finalbody)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        raw_mod = node.module or ""
        abs_mod = (
            _resolve_relative_import(self.current_module, self.is_package_init, node.level, raw_mod)
            if node.level > 0 and self.current_module
            else raw_mod
        )
        kept = [a for a in node.names if (abs_mod, a.name) not in self.pruned_pairs]
        if len(kept) == len(node.names):
            return
        start = node.lineno
        end = _stmt_end_lineno(node)
        indent = " " * node.col_offset
        if not kept:
            rep = f"{indent}pass" if self._suite_len == 1 else ""
            self.edits[(start, end)] = LineSpanEdit(start, end, rep)
            return
        rebuilt = ast.fix_missing_locations(
            ast.ImportFrom(module=node.module, names=kept, level=node.level)
        )
        self.edits[(start, end)] = LineSpanEdit(start, end, f"{indent}{ast.unparse(rebuilt)}")


def prune_imported_symbols(
    source: str,
    pruned_pairs: Iterable[tuple[str, str]],
    *,
    current_module: str = "",
    is_package_init: bool = False,
    prune_empty_type_checking: bool = True,
    validate_syntax: bool = True,
) -> str:
    """Remove ``(source_module, symbol_name)`` bindings from ``from ... import ...`` statements."""
    active_pairs = frozenset(pruned_pairs)
    if not active_pairs:
        return source
    tree = ast.parse(source)
    pruner = _ImportFromSymbolPruner(
        active_pairs,
        current_module=current_module,
        is_package_init=is_package_init,
    )
    pruner.visit(tree)
    if not pruner.edits:
        return source
    after = apply_line_span_edits(
        source,
        list(pruner.edits.values()),
        validate_syntax=validate_syntax,
    )
    if prune_empty_type_checking:
        return _prune_empty_type_checking_blocks(after, validate_syntax=validate_syntax)
    return after


class _ClassDefLookup(ast.NodeVisitor):
    """Locate an ``ast.ClassDef`` by name and optional 1-indexed ``lineno``."""

    def __init__(self, class_name: str, lineno: int) -> None:
        self.class_name = class_name
        self.lineno = lineno
        self.exact: list[ast.ClassDef] = []
        self.first: list[ast.ClassDef] = []
        self._top_probe: bool = False

    def matches(self, tree: ast.Module) -> list[ast.ClassDef]:
        for stmt in tree.body:
            self._check_top(stmt)
            if self.exact:
                return self.exact[:1]
        if self.first and self.lineno <= 0:
            return self.first[:1]
        self.visit(tree)
        return self.exact[:1] if self.exact else self.first[:1]

    def _check_top(self, stmt: ast.stmt) -> None:
        self._top_probe = True
        self.visit(stmt)
        self._top_probe = False

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == self.class_name:
            if not self.first:
                self.first.append(node)
            if self.lineno <= 0 or node.lineno == self.lineno:
                if not self.exact:
                    self.exact.append(node)
        if not self._top_probe:
            for child in node.body:
                self.visit(child)


def find_class_def(
    tree: ast.Module,
    class_name: str,
    *,
    lineno: int = 0,
) -> ast.ClassDef | None:
    """Locate ``class_name`` inside ``tree`` (preferring ``lineno`` when > 0)."""
    found = _ClassDefLookup(class_name, lineno).matches(tree)
    return found[0] if found else None


def first_class_body_lineno(cls_node: ast.ClassDef) -> int:
    """Return the decorator-inclusive 1-indexed start line of ``cls_node``'s first statement."""
    return _stmt_start_lineno(cls_node.body[0])


def _extract_trailing_line_comment(line_text: str) -> str:
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line_text).readline):
            if tok.type == tokenize.COMMENT:
                return f"  {tok.string}"
    except tokenize.TokenError:
        return ""
    return ""


def _class_keyword_clauses(cls_node: ast.ClassDef) -> list[str]:
    return [
        f"{kw.arg}={ast.unparse(kw.value)}" if kw.arg else f"**{ast.unparse(kw.value)}"
        for kw in cls_node.keywords
    ]


def format_class_header_edit(
    source_lines: Sequence[str],
    cls_node: ast.ClassDef,
    new_bases: Sequence[str],
    *,
    keywords: Sequence[str] | None = None,
    class_name: str = "",
) -> LineSpanEdit:
    """Build a ``LineSpanEdit`` replacing ``cls_node``'s base/keyword header cleanly."""
    target_name = class_name or cls_node.name
    kw_parts = _class_keyword_clauses(cls_node) if keywords is None else list(keywords)
    header_args = [*(b for b in new_bases if b), *(k for k in kw_parts if k)]
    suffix = f"({', '.join(header_args)})" if header_args else ""
    indent = " " * cls_node.col_offset
    body_start = first_class_body_lineno(cls_node)
    if body_start <= cls_node.lineno:
        suite_txt = "; ".join(ast.unparse(st) for st in cls_node.body)
        end_ln = _stmt_end_lineno(cls_node)
        return LineSpanEdit(
            cls_node.lineno,
            end_ln,
            f"{indent}class {target_name}{suffix}: {suite_txt}",
        )
    header_end = body_start - 1
    same_line_header = cls_node.lineno == header_end
    in_line_bounds = 1 <= cls_node.lineno <= len(source_lines)
    comment = (
        _extract_trailing_line_comment(source_lines[cls_node.lineno - 1])
        if same_line_header and in_line_bounds
        else ""
    )
    return LineSpanEdit(
        cls_node.lineno,
        header_end,
        f"{indent}class {target_name}{suffix}:{comment}",
    )


def rewrite_class_header_bases(
    source: str,
    class_name: str,
    new_bases: Sequence[str],
    *,
    lineno: int = 0,
    keywords: Sequence[str] | None = None,
    class_rename: str = "",
    validate_syntax: bool = True,
) -> str:
    """Rewrite ``class_name``'s base list and optional keywords while preserving body."""
    tree = ast.parse(source)
    found = _ClassDefLookup(class_name, lineno).matches(tree)
    if not found:
        return source
    edit = format_class_header_edit(
        source.splitlines(),
        found[0],
        new_bases,
        keywords=keywords,
        class_name=class_rename,
    )
    return apply_line_span_edits(source, [edit], validate_syntax=validate_syntax)


class _TopClassIndexFinder(_SingleNodeExtractor):
    """Check whether a top-level statement is ``class <target_name>:``."""

    def __init__(self, target_name: str) -> None:
        self.target_name = target_name
        self.matched_nodes: list[ast.ClassDef] = []

    def matches(self, stmt: ast.stmt) -> list[ast.ClassDef]:
        self.matched_nodes = []
        self.visit(stmt)
        return self.matched_nodes

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == self.target_name:
            self.matched_nodes.append(node)


class _TypeCheckingGuardChecker(_SingleNodeExtractor):
    """Identify ``if TYPE_CHECKING:`` statements and future-annotations imports."""

    def __init__(self) -> None:
        self.is_type_checking: bool = False
        self.is_future_annotations: bool = False

    def inspect(self, stmt: ast.stmt) -> tuple[bool, bool]:
        self.is_type_checking = False
        self.is_future_annotations = False
        self.visit(stmt)
        return (self.is_type_checking, self.is_future_annotations)

    def visit_If(self, node: ast.If) -> None:
        if ast.unparse(node.test).rsplit(".", 1)[-1] == "TYPE_CHECKING":
            self.is_type_checking = True

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "__future__":
            self.is_future_annotations = any(a.name == "annotations" for a in node.names)


class _HoistableTopStmtClassifier(_SingleNodeExtractor):
    """Determine whether a top-level statement is safe to hoist and collect its bound names."""

    def __init__(self) -> None:
        self.hoistable: bool = False
        self.bound_names: set[str] = set()

    def classify(self, stmt: ast.stmt) -> tuple[bool, set[str]]:
        self.hoistable = False
        self.bound_names = set()
        if _TypeCheckingGuardChecker().inspect(stmt)[0]:
            return (False, set())
        self.visit(stmt)
        if not self.hoistable and stmt.__class__.__name__ == "TypeAlias":
            self.hoistable = True
            for sub in ast.iter_child_nodes(stmt):
                info = _name_info(sub)
                if info.is_name:
                    self.bound_names.add(info.ident)
                    break
        return (self.hoistable, set(self.bound_names))

    def _bind_def(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.hoistable = True
        self.bound_names.add(node.name)
        for dec in node.decorator_list:
            for arg in _register_decorator_args(dec)[:2]:
                s_val = _string_const_info(arg)[0]
                if s_val:
                    self.bound_names.add(s_val)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind_def(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._bind_def(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._bind_def(node)

    def visit_Import(self, node: ast.Import) -> None:
        self.hoistable = True
        for alias in node.names:
            self.bound_names.add(alias.asname or alias.name.split(".", 1)[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.hoistable = True
        for alias in node.names:
            if alias.name != "*":
                self.bound_names.add(alias.asname or alias.name)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.hoistable = True
        for tgt in node.targets:
            self.bound_names.update(_stored_target_names(tgt))

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.hoistable = True
        self.bound_names.update(_stored_target_names(node.target))

    def generic_visit(self, node: ast.AST) -> None:
        collector = _LocalBindingCollector()
        collector.visit(node)
        self.bound_names.update(collector.bound)


class _EagerEvalLoadCollector(_FunctionDefPairMixin):
    """Collect names eagerly evaluated at module definition time (skipping function bodies)."""

    def __init__(self, *, postponed_annotations: bool) -> None:
        self.postponed_annotations = postponed_annotations
        self.loaded: set[str] = set()

    def collect(self, node: ast.AST) -> set[str]:
        self.loaded = set()
        self.visit(node)
        return set(self.loaded)

    def visit_Name(self, node: ast.Name) -> None:
        if _name_info(node).is_load:
            self.loaded.add(node.id)

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d)):
            self.visit(default)
        if not self.postponed_annotations:
            if node.returns:
                self.visit(node.returns)
            for arg in _argument_nodes(node.args):
                if arg.annotation:
                    self.visit(arg.annotation)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d)):
            self.visit(default)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.target)
        if node.value:
            self.visit(node.value)
        if not self.postponed_annotations:
            self.visit(node.annotation)


def hoist_forward_base_declarations(
    source: str,
    class_name: str,
    base_exprs: str | Sequence[str],
    *,
    validate_syntax: bool = True,
) -> str | None:
    """Hoist acyclic later same-module declarations needed by ``base_exprs``."""
    expr_list = (base_exprs,) if base_exprs == str(base_exprs) else tuple(base_exprs)
    active_exprs = [e for e in expr_list if e.strip()]
    if not active_exprs:
        return source
    tree = ast.parse(source)
    finder = _TopClassIndexFinder(class_name)
    cls_idx = -1
    cls_nodes: list[ast.ClassDef] = []
    for idx, stmt in enumerate(tree.body):
        matched = finder.matches(stmt)
        if matched:
            cls_idx = idx
            cls_nodes = matched
            break
    if cls_idx < 0:
        return None

    base_names: set[str] = set()
    for expr_txt in active_exprs:
        try:
            expr_ast = ast.parse(expr_txt, mode="eval")
        except SyntaxError:
            return None
        for sub in ast.walk(expr_ast):
            info = _name_info(sub)
            if info.is_load:
                base_names.add(info.ident)
    if not base_names:
        return source

    classifier = _HoistableTopStmtClassifier()
    tc_checker = _TypeCheckingGuardChecker()
    classified = [classifier.classify(st) for st in tree.body]
    stmt_hoistable = [item[0] for item in classified]
    stmt_defs = [item[1] for item in classified]

    runtime_before: set[str] = set()
    for defs in stmt_defs[:cls_idx]:
        runtime_before.update(defs)
    unresolved = base_names - runtime_before
    if not unresolved:
        return source

    tc_defs: set[str] = set()
    postponed = False
    for st in tree.body:
        is_tc, is_future_ann = tc_checker.inspect(st)
        postponed = postponed or is_future_ann
        if is_tc:
            tc_collector = _LocalBindingCollector()
            for child in ast.iter_child_nodes(st):
                tc_collector.visit(child)
            tc_defs.update(tc_collector.bound)

    later_indices = [
        idx for idx in range(cls_idx + 1, len(tree.body)) if stmt_defs[idx] & unresolved
    ]
    later_covered: set[str] = set()
    for idx in later_indices:
        later_covered.update(stmt_defs[idx])
    still_missing = unresolved - later_covered
    if still_missing & tc_defs:
        return None
    if not later_indices:
        return source

    load_collector = _EagerEvalLoadCollector(postponed_annotations=postponed)
    to_hoist: set[int] = set(later_indices)
    changed = True
    while changed:
        changed = False
        if cls_idx in to_hoist:
            return None
        for h_idx in sorted(to_hoist):
            if not stmt_hoistable[h_idx]:
                return None
            h_stmt = tree.body[h_idx]
            loads = load_collector.collect(h_stmt) - stmt_defs[h_idx]
            for k in range(cls_idx, h_idx):
                if k not in to_hoist and (stmt_defs[k] & loads):
                    if k == cls_idx:
                        return None
                    to_hoist.add(k)
                    changed = True

    src_lines = source.splitlines()
    cls_first = _stmt_start_lineno(cls_nodes[0])
    blocks: list[str] = []
    removals: list[LineSpanEdit] = []
    for h_idx in sorted(to_hoist):
        h_stmt = tree.body[h_idx]
        h_first = _stmt_start_lineno(h_stmt)
        h_end = _stmt_end_lineno(h_stmt)
        blocks.append("\n".join(src_lines[h_first - 1 : h_end]))
        removals.append(LineSpanEdit(h_first, h_end, ""))
    trimmed = apply_line_span_edits(source, removals, validate_syntax=False)
    t_lines = trimmed.splitlines()
    insert_lines = [*("\n\n".join(blocks).splitlines()), "", ""]
    t_lines[cls_first - 1 : cls_first - 1] = insert_lines
    hoisted = "\n".join(t_lines) + ("\n" if source.endswith("\n") else "")
    if validate_syntax:
        ast.parse(hoisted)
    return hoisted


_ABC_TAIL_BASES: frozenset[str] = frozenset({"ABC", "abc.ABC"})


def splice_base_into_class_header(
    source: str,
    class_name: str,
    new_base_expr: str,
    *,
    position: str = "before_abc",
    validate_syntax: bool = True,
) -> str | None:
    """Hoist forward declarations for ``new_base_expr`` and splice into ``class_name``."""
    clean_base = new_base_expr.strip()
    if not clean_base:
        return source
    hoisted_list = [
        hoist_forward_base_declarations(
            source, class_name, (clean_base,), validate_syntax=validate_syntax
        )
    ]
    if not hoisted_list[0]:
        return None
    working = hoisted_list[0]
    tree = ast.parse(working)
    found = _TopClassIndexFinder(class_name)
    cls_nodes: list[ast.ClassDef] = []
    for stmt in tree.body:
        cls_nodes = found.matches(stmt)
        if cls_nodes:
            break
    if not cls_nodes:
        return None
    cls_node = cls_nodes[0]
    existing = [ast.unparse(b) for b in cls_node.bases]
    if clean_base in existing:
        return working
    if position == "left":
        ordered_bases = [clean_base, *existing]
    elif position == "right":
        ordered_bases = [*existing, clean_base]
    else:
        ordered_bases = [
            *(b for b in existing if b not in _ABC_TAIL_BASES),
            clean_base,
            *(b for b in existing if b in _ABC_TAIL_BASES),
        ]
    return rewrite_class_header_bases(
        working,
        class_name,
        ordered_bases,
        lineno=cls_node.lineno,
        validate_syntax=validate_syntax,
    )


def _indent_member_block(block: str, body_indent: str) -> str:
    dedented = textwrap.dedent(block).strip("\n")
    if not dedented.strip():
        return ""
    return "\n".join(f"{body_indent}{ln}" if ln.strip() else "" for ln in dedented.splitlines())


def append_class_members(
    source: str,
    class_name: str,
    member_blocks: Sequence[str],
    *,
    lineno: int = 0,
    validate_syntax: bool = True,
) -> str | None:
    """Append formatted member declaration blocks to ``class_name``'s suite."""
    tree = ast.parse(source)
    found = _ClassDefLookup(class_name, lineno).matches(tree)
    if not found:
        return None
    cls_node = found[0]
    body_indent = " " * (cls_node.col_offset + 4)
    normalized = [
        rendered for blk in member_blocks if (rendered := _indent_member_block(blk, body_indent))
    ]
    if not normalized:
        return source
    joined_members = "\n\n".join(normalized)
    placeholder_checker = _PlaceholderStmtChecker()
    if first_class_body_lineno(cls_node) <= cls_node.lineno:
        c_indent = " " * cls_node.col_offset
        header_args = [
            *(ast.unparse(b) for b in cls_node.bases),
            *_class_keyword_clauses(cls_node),
        ]
        b_clause = f"({', '.join(header_args)})" if header_args else ""
        kept = [
            _indent_member_block(ast.unparse(st), body_indent)
            for st in cls_node.body
            if not placeholder_checker.of(st)
        ]
        full = "\n".join([f"{c_indent}class {cls_node.name}{b_clause}:", *kept, joined_members])
        return apply_line_span_edits(
            source,
            [LineSpanEdit(cls_node.lineno, _stmt_end_lineno(cls_node), full)],
            validate_syntax=validate_syntax,
        )
    if len(cls_node.body) == 1 and placeholder_checker.of(cls_node.body[0]):
        p_st = cls_node.body[0]
        return apply_line_span_edits(
            source,
            [LineSpanEdit(p_st.lineno, _stmt_end_lineno(p_st), joined_members)],
            validate_syntax=validate_syntax,
        )
    src_lines = source.splitlines()
    end_ln = _stmt_end_lineno(cls_node)
    return apply_line_span_edits(
        source,
        [LineSpanEdit(end_ln, end_ln, f"{src_lines[end_ln - 1]}\n\n{joined_members}")],
        validate_syntax=validate_syntax,
    )


@dataclass(frozen=True)
class DeclarationSlice:
    """Intra-module declaration SCC closure and surgery plan for ``move-symbol``."""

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
        info = _name_info(node)
        if info.is_load:
            if info.ident not in excluded:
                loaded.add(info.ident)
        else:
            s_val = _string_const_info(node)[0].strip()
            if s_val.isidentifier() and s_val not in excluded:
                loaded.add(s_val)
    return loaded


class _TopDefinedSymbolsExtractor(_SingleNodeExtractor):
    """Extract top-level defined symbol names and import bindings from one module statement."""

    def __init__(self, import_line_by_bound: dict[str, str]) -> None:
        self.import_line_by_bound = import_line_by_bound
        self.is_import: bool = False
        self.defined: tuple[str, ...] = ()

    def inspect(self, stmt: ast.stmt) -> tuple[bool, tuple[str, ...]]:
        self.is_import = False
        self.defined = ()
        self.visit(stmt)
        return (self.is_import, self.defined)

    def visit_Import(self, node: ast.Import) -> None:
        self.is_import = True
        for alias in node.names:
            bound = alias.asname or alias.name.split(".", 1)[0]
            clause = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
            self.import_line_by_bound[bound] = f"import {clause}"

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.is_import = True
        mod = node.module or ""
        dots = "." * node.level
        if mod != "__future__":
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                clause = f"{alias.name} as {alias.asname}" if alias.asname else alias.name
                self.import_line_by_bound[bound] = f"from {dots}{mod} import {clause}"

    def _visit_named_decl(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        names = [node.name]
        for dec in node.decorator_list:
            for arg in _register_decorator_args(dec)[:2]:
                s_val = _string_const_info(arg)[0]
                if s_val and s_val not in names:
                    names.append(s_val)
        self.defined = tuple(names)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_named_decl(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_named_decl(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_named_decl(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        out: list[str] = []
        for tgt in node.targets:
            for ident in _stored_target_names(tgt):
                if ident != "__all__" and ident not in out:
                    out.append(ident)
        self.defined = tuple(out)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        ident = _name_info(node.target).ident
        if ident and ident != "__all__":
            self.defined = (ident,)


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
    """Carve ``seed_symbols`` and exclusive private helpers out of ``source``."""
    tree = ast.parse(source)
    lines = source.splitlines()
    import_line_by_bound: dict[str, str] = {}
    stmt_records: list[tuple[int, int, tuple[str, ...], set[str], ast.stmt]] = []
    top_extractor = _TopDefinedSymbolsExtractor(import_line_by_bound)

    for stmt in tree.body:
        start = _stmt_start_lineno(stmt)
        end = _stmt_end_lineno(stmt)
        is_imp, defs = top_extractor.inspect(stmt)
        if is_imp:
            continue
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

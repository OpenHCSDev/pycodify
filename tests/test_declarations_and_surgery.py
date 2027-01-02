"""Tests for structured Python declarations and AST-validated module surgery."""

from __future__ import annotations

import ast

import pytest

from pycodify import (
    AnnotatedAssignment,
    Assignment,
    ClassDeclaration,
    CodeBlock,
    FunctionDeclaration,
    LineSpanEdit,
    append_class_members,
    apply_line_span_edits,
    ensure_module_imports,
    find_class_def,
    first_class_body_lineno,
    generate_python_source,
    hoist_forward_base_declarations,
    insert_top_level_declarations,
    prune_imported_symbols,
    remove_nominal_classes,
    rename_member_references,
    rename_module_symbol,
    replace_ast_expr_spans,
    replace_identifier_tokens,
    rewrite_class_header_bases,
    rewrite_module_import_paths,
    slice_top_level_declarations,
    splice_base_into_class_header,
)

DATACLASS_IMPORT = ("dataclasses", "dataclass")


def test_class_and_function_declarations_with_import_resolution() -> None:
    decl = ClassDeclaration(
        name="OrderState",
        bases=("DeclaredFamily",),
        keywords=(("affix", "'State'"),),
        decorators=("dataclass(frozen=True)",),
        docstring="Nominal order state root.",
        imports=frozenset(
            {
                DATACLASS_IMPORT,
                ("metaclass_registry.declared_family", "DeclaredFamily"),
            }
        ),
        body_items=(
            AnnotatedAssignment("order_id", "str"),
            AnnotatedAssignment("attempt", "int", default_expr="0", has_default=True),
            Assignment("KIND", "order"),
            FunctionDeclaration(
                name="is_terminal",
                signature_args="self",
                return_annotation="bool",
                body_lines=("return self.attempt >= 3",),
            ),
        ),
    )
    rendered = generate_python_source(CodeBlock.from_items([decl]))
    expected = (
        "from dataclasses import dataclass\n"
        "from metaclass_registry.declared_family import DeclaredFamily\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class OrderState(DeclaredFamily, affix='State'):\n"
        "    'Nominal order state root.'\n"
        "    order_id: str\n"
        "    attempt: int = 0\n"
        "    KIND = 'order'\n"
        "\n"
        "    def is_terminal(self) -> bool:\n"
        "        return self.attempt >= 3"
    )
    assert rendered == expected


def test_apply_line_span_edits_and_overlap_guard() -> None:
    source = "class Alpha:\n    x = 1\n\nclass Beta:\n    x = 1\n\nclass Gamma(Beta):\n    pass\n"
    edited = apply_line_span_edits(
        source,
        [
            LineSpanEdit(4, 5, ""),
            LineSpanEdit(7, 8, "class Gamma(Alpha):\n    pass"),
        ],
    )
    assert "class Beta" not in edited
    assert "class Gamma(Alpha):" in edited

    with pytest.raises(ValueError, match="Overlapping"):
        apply_line_span_edits(
            source,
            [LineSpanEdit(1, 3, "x = 1"), LineSpanEdit(2, 4, "y = 2")],
        )


def test_ensure_imports_and_insert_top_level_declarations() -> None:
    source = (
        '"""Module docstring."""\n'
        "from __future__ import annotations\n"
        "\n"
        "import os\n"
        "\n"
        "class Leaf:\n"
        "    pass\n"
    )
    with_imports = ensure_module_imports(
        source,
        [DATACLASS_IMPORT, ("os", "path"), ("pkg.curr", "Leaf")],
        current_module="pkg.curr",
    )
    assert "from dataclasses import dataclass\n" in with_imports
    assert "pkg.curr" not in with_imports

    with_mixin = insert_top_level_declarations(
        with_imports,
        ["class SharedMixin:\n    def ping(self) -> str:\n        return 'ok'"],
    )
    assert with_mixin.index("class SharedMixin:") < with_mixin.index("class Leaf:")


def test_rewrite_module_import_paths_and_token_renames() -> None:
    source = (
        "from pkg.old_mod import OldItem, KeepItem\n"
        "from . import sibling_old\n"
        "\n"
        "# OldItem in comment stays untouched\n"
        "LABEL = 'OldItem'\n"
        "item = OldItem(other.OldItem)\n"
    )
    rewritten_imports = rewrite_module_import_paths(
        source,
        {
            "pkg.old_mod": "pkg.sub.new_mod",
            "pkg.sibling_old": "pkg.moved.sibling_new",
        },
        current_module="pkg.consumer",
    )
    assert "from pkg.sub.new_mod import OldItem, KeepItem" in rewritten_imports
    assert "from pkg.moved import sibling_new as sibling_old" in rewritten_imports

    renamed = replace_identifier_tokens(
        rewritten_imports,
        {"OldItem": "UnifiedItem"},
        skip_attribute_access=True,
    )
    assert "from pkg.sub.new_mod import UnifiedItem, KeepItem" in renamed
    assert "# OldItem in comment stays untouched" in renamed
    assert "LABEL = 'OldItem'" in renamed
    assert "item = UnifiedItem(other.OldItem)" in renamed


def test_rename_module_symbol_respects_lexical_shadowing_and_dynamic_factories() -> None:

    src = """
from other import OldWidget as LocalAlias
from target_mod import OldWidget

__all__ = ["OldWidget", "keep"]

OldWidget = declare_record("OldWidget", __name__, (("x", int),))

def use_global(a: OldWidget) -> OldWidget:
    return OldWidget(a.x)

def shadowed(OldWidget: int) -> int:
    return OldWidget + 1

def local_shadow() -> int:
    OldWidget = 42
    return OldWidget
"""
    out = rename_module_symbol(
        src,
        "OldWidget",
        "NewWidget",
        rewrite_import_from_modules=("target_mod",),
    )
    assert "from other import OldWidget as LocalAlias" in out
    assert "from target_mod import NewWidget" in out
    assert '__all__ = ["NewWidget", "keep"]' in out
    assert 'NewWidget = declare_record("NewWidget", __name__, (("x", int),))' in out
    assert "def use_global(a: NewWidget) -> NewWidget:" in out
    assert "return NewWidget(a.x)" in out
    assert "def shadowed(OldWidget: int) -> int:\n    return OldWidget + 1" in out
    assert "OldWidget = 42\n    return OldWidget" in out


def test_rename_member_references_and_remove_nominal_classes_batch() -> None:

    src = """
class Alpha:
    __slots__ = ("old_field",)

    def old_method(self) -> int:
        return self.old_field

Beta, Gamma = declare_records(
    __name__,
    {
        "Beta": ([("old_field", "int", 1)], {"_kw_only": True}),
        "Gamma": ([("keep", "str", "''")], {"_kw_only": True}),
    },
)

def caller(a: Alpha) -> Beta:
    val = a.old_method()
    return Beta(old_field=val)
"""
    renamed = rename_member_references(
        src,
        "old_field",
        "new_field",
        owner_classes=("Alpha", "Beta"),
        keyword_callees=("Beta",),
    )
    renamed = rename_member_references(
        renamed,
        "old_method",
        "new_method",
        owner_classes=("Alpha",),
    )
    assert '__slots__ = ("new_field",)' in renamed
    assert "def new_method(self) -> int:" in renamed
    assert "return self.new_field" in renamed
    assert "'new_field'" in renamed or '"new_field"' in renamed
    assert "Beta(new_field=val)" in renamed
    assert "a.new_method()" in renamed

    trimmed = remove_nominal_classes(renamed, ("Beta",))
    assert "Beta" not in trimmed.split("def caller")[0]
    assert "Gamma, = declare_records(" in trimmed or "(Gamma,) = declare_records(" in trimmed


def test_slice_top_level_declarations_carves_private_closure_and_sccs() -> None:

    src = """
from pathlib import Path
from typing import Sequence

def _exclusive_helper(p: Path) -> str:
    return p.name

def _shared_helper(items: Sequence[str]) -> int:
    return len(items)

class MovedService:
    def run(self, p: Path) -> int:
        label = _exclusive_helper(p)
        return _shared_helper([label])

class RemainingService:
    def count(self, items: Sequence[str]) -> int:
        return _shared_helper(items)
"""
    sliced = slice_top_level_declarations(src, ("MovedService",))
    assert sliced.moved_symbols == ("_exclusive_helper", "MovedService")
    assert "from pathlib import Path" in sliced.required_import_lines
    assert sliced.moved_needs_from_remaining == ("_shared_helper",)
    assert sliced.remaining_needs_from_moved == ()
    assert "class MovedService" not in sliced.remaining_source
    assert "def _exclusive_helper" not in sliced.remaining_source
    assert "class RemainingService" in sliced.remaining_source


def test_rewrite_class_header_bases_and_constant_aware_insertion() -> None:
    src = (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "\n"
        "_PREFIX = 'v1'\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class Consumer(\n"
        "    OldBase,\n"
        "    affix='Item',\n"
        "):\n"
        "    @property\n"
        "    def tag(self) -> str:\n"
        "        return _PREFIX\n"
    )
    cls_node = find_class_def(ast.parse(src), "Consumer")
    assert cls_node
    assert first_class_body_lineno(cls_node) == 11

    rewritten = rewrite_class_header_bases(src, "Consumer", ("NewMixin", "OldBase"))
    assert "class Consumer(NewMixin, OldBase, affix='Item'):" in rewritten
    assert "@property\n    def tag(self) -> str:" in rewritten

    bare = rewrite_class_header_bases(rewritten, "Consumer", (), keywords=())
    assert "class Consumer:\n    @property" in bare

    anchored = insert_top_level_declarations(
        rewritten,
        ["class NewMixin:\n    pass"],
        before_symbols=("Consumer",),
        after_module_constants=True,
    )
    assert anchored.index("_PREFIX = 'v1'") < anchored.index("class NewMixin:")
    assert anchored.index("class NewMixin:") < anchored.index("class Consumer(")


def test_rename_module_symbol_local_import_and_annotation_strings() -> None:
    src = (
        "class Mode:\n"
        "    cached: 'TransportDeclaration | None' = None\n"
        "\n"
        "    def resolve(self) -> 'TransportDeclaration':\n"
        "        from pkg.modes import TransportDeclaration\n"
        "        return TransportDeclaration.__registry__['tcp']\n"
        "\n"
        "    def unrelated(self) -> int:\n"
        "        from other.modes import TransportDeclaration\n"
        "        return TransportDeclaration.count\n"
    )
    renamed = rename_module_symbol(
        src,
        "TransportDeclaration",
        "Transport",
        include_declarations=False,
        rewrite_import_from_modules=("pkg.modes",),
        current_module="pkg.cfg",
    )
    assert "cached: 'Transport | None' = None" in renamed
    assert "def resolve(self) -> 'Transport':" in renamed
    assert "from pkg.modes import Transport\n" in renamed
    assert "return Transport.__registry__['tcp']" in renamed
    assert "from other.modes import TransportDeclaration" in renamed
    assert "return TransportDeclaration.count" in renamed


def test_hoist_forward_bases_splice_append_prune_and_expr_spans() -> None:
    src = (
        "from __future__ import annotations\n"
        "from abc import ABC\n"
        "from typing import TYPE_CHECKING\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    from pkg.types import OnlyTypingBase, UnusedProto\n"
        "\n"
        "class Domain(ABC):\n"
        "    pass\n"
        "\n"
        "_HELPER_TAG = 'ok'\n"
        "\n"
        "class LaterMixin:\n"
        "    TAG = _HELPER_TAG\n"
    )
    assert splice_base_into_class_header(src, "Domain", "OnlyTypingBase") is None

    spliced = splice_base_into_class_header(src, "Domain", "LaterMixin")
    assert spliced
    assert spliced.index("_HELPER_TAG = 'ok'") < spliced.index("class LaterMixin:")
    assert spliced.index("class LaterMixin:") < spliced.index("class Domain(LaterMixin, ABC):")

    with_members = append_class_members(
        spliced,
        "Domain",
        ["def label(self) -> str:\n    return self.TAG"],
    )
    assert with_members
    assert "pass" not in with_members
    assert "    def label(self) -> str:\n        return self.TAG" in with_members

    pruned = prune_imported_symbols(
        with_members,
        {("pkg.types", "OnlyTypingBase"), ("pkg.types", "UnusedProto")},
        current_module="pkg.domain",
    )
    assert "TYPE_CHECKING" not in pruned

    tree = ast.parse("result = alpha + beta\n")
    binop = tree.body[0].value  # type: ignore[attr-defined]
    replaced = replace_ast_expr_spans(
        "result = alpha + beta\n",
        [
            (
                binop.lineno,
                binop.col_offset,
                binop.end_lineno or 1,
                binop.end_col_offset or 21,
                "gamma",
            )
        ],
    )
    assert replaced == "result = gamma\n"
    assert (
        hoist_forward_base_declarations("class A:\n    pass\nclass B:\n    ref = A\n", "A", "B")
        is None
    )

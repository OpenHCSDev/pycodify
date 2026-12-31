"""Structured Python class, function, and annotated field declarations for pycodify."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from .core import FormatContext, SourceFormatter, SourceFragment, to_source


class SourceDeclaration(ABC):
    """Nominal base for structured Python declaration statements."""

    __slots__ = ()

    @abstractmethod
    def format_declaration(self, context: FormatContext) -> SourceFragment:
        """Render this declaration at ``context.indent`` with its required imports."""
        raise NotImplementedError


@dataclass(frozen=True)
class DecoratedDeclaration(SourceDeclaration):
    """Shared base for declarations carrying ``@decorator`` lines and ``docstring``."""

    decorators: tuple[str, ...] = field(default=(), kw_only=True)
    docstring: str = field(default="", kw_only=True)
    imports: frozenset[tuple[str, str]] = field(default_factory=frozenset, kw_only=True)

    def format_declaration(self, context: FormatContext) -> SourceFragment:
        lines: list[str] = []
        ind = context.indent_str
        for dec in self.decorators:
            clean_dec = dec[1:] if dec.startswith("@") else dec
            lines.append(f"{ind}@{clean_dec}")
        return self._format_decorated_body(context, lines)

    @abstractmethod
    def _format_decorated_body(
        self,
        context: FormatContext,
        header_lines: list[str],
    ) -> SourceFragment:
        """Append declaration header and indented body onto ``header_lines``."""
        raise NotImplementedError


@dataclass(frozen=True)
class AnnotatedAssignment(SourceDeclaration):
    """Annotated variable or class field declaration (``name: Annotation [= default]``)."""

    name: str
    annotation: str
    default_expr: str = ""
    has_default: bool = False
    imports: frozenset[tuple[str, str]] = field(default_factory=frozenset)

    def format_declaration(self, context: FormatContext) -> SourceFragment:
        prefix = f"{context.indent_str}{self.name}: {self.annotation}"
        if self.has_default or self.default_expr:
            val = self.default_expr if self.default_expr else "None"
            return SourceFragment(f"{prefix} = {val}", self.imports)
        return SourceFragment(prefix, self.imports)


@dataclass(frozen=True)
class FunctionDeclaration(DecoratedDeclaration):
    """Structured function or method declaration block."""

    name: str
    signature_args: str = "self"
    return_annotation: str = ""
    body_lines: tuple[str, ...] = ("pass",)
    is_async: bool = False

    def _format_decorated_body(
        self,
        context: FormatContext,
        header_lines: list[str],
    ) -> SourceFragment:
        ind = context.indent_str
        body_ind = context.indented().indent_str
        kw = "async def" if self.is_async else "def"
        ret = f" -> {self.return_annotation}" if self.return_annotation else ""
        header_lines.append(f"{ind}{kw} {self.name}({self.signature_args}){ret}:")
        emitted_body = False
        if self.docstring:
            header_lines.append(f"{body_ind}{self.docstring!r}")
            emitted_body = True
        for raw_line in self.body_lines:
            header_lines.append(f"{body_ind}{raw_line}" if raw_line else "")
            emitted_body = True
        if not emitted_body:
            header_lines.append(f"{body_ind}pass")
        return SourceFragment("\n".join(header_lines), self.imports)


@dataclass(frozen=True)
class ClassDeclaration(DecoratedDeclaration):
    """Structured nominal Python ``class`` declaration with composable body items."""

    name: str
    bases: tuple[str, ...] = ()
    keywords: tuple[tuple[str, str], ...] = ()
    body_items: tuple[object, ...] = ()

    def _format_decorated_body(
        self,
        context: FormatContext,
        header_lines: list[str],
    ) -> SourceFragment:
        ind = context.indent_str
        body_ctx = context.indented()
        body_ind = body_ctx.indent_str
        all_imports: set[tuple[str, str]] = set(self.imports)
        header_parts = [*self.bases, *(f"{k}={v}" for k, v in self.keywords)]
        header_suffix = f"({', '.join(header_parts)})" if header_parts else ""
        header_lines.append(f"{ind}class {self.name}{header_suffix}:")

        body_lines: list[str] = []
        if self.docstring:
            body_lines.append(f"{body_ind}{self.docstring!r}")
        for item in self.body_items:
            frag = to_source(item, body_ctx)
            all_imports |= frag.imports
            if body_lines and "\n" in frag.code:
                body_lines.append("")
            body_lines.append(frag.code)
        if not body_lines:
            body_lines.append(f"{body_ind}pass")
        header_lines.extend(body_lines)
        return SourceFragment("\n".join(header_lines), frozenset(all_imports))


class DeclarationFormatter(SourceFormatter):
    """Format :class:`SourceDeclaration` instances via polymorphic ``format_declaration``."""

    priority = 95

    def can_format(self, value: object) -> bool:
        return isinstance(value, SourceDeclaration)

    def format(self, value: object, context: FormatContext) -> SourceFragment:
        if not isinstance(value, SourceDeclaration):
            raise TypeError(f"Expected SourceDeclaration, got {type(value)!r}")
        return value.format_declaration(context)

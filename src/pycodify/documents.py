"""A dataclass saved as one Python module of assignments."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import MISSING, Field, fields
from typing import TypeVar, get_type_hints

from .core import Assignment, BlankLine, CodeBlock, generate_python_source
from .decoding import _build_constructor_symbol_map, discover_type_symbols, parse_python_assignments

DocumentT = TypeVar("DocumentT", bound="SourceDocument")


class SourceDocument:
    """A dataclass whose constructor fields are a module's public assignments.

    Each ``init=True`` field is written as one module-level assignment named
    after the field, in declaration order, and read back statically by that name
    without ``exec``. The field declaration is the only place the name is spelled.
    """

    __slots__ = ()

    @classmethod
    def assignment_fields(cls) -> tuple[Field[object], ...]:
        """Return the fields saved as assignments, in declaration order."""
        return tuple(field for field in fields(cls) if field.init)  # type: ignore[arg-type]

    @classmethod
    def assignment_names(cls) -> tuple[str, ...]:
        """Return the names this document assigns at module level."""
        return tuple(field.name for field in cls.assignment_fields())

    @classmethod
    def from_namespace(
        cls: type[DocumentT],
        namespace: Mapping[str, object],
    ) -> DocumentT:
        """Instantiate the document from an already-decoded module namespace."""
        values: dict[str, object] = {}
        for field in cls.assignment_fields():
            if field.name in namespace:
                values[field.name] = namespace[field.name]
            elif field.default is MISSING and field.default_factory is MISSING:
                raise ValueError(f"{cls.__name__} source must define {field.name!r}.")
        return cls(**values)

    @classmethod
    def approved_source_symbols(cls) -> Mapping[str, Callable[..., object]]:
        """Return pure domain callables explicitly approved for static AST decoding on ``cls``."""
        return {}

    @classmethod
    def from_source(
        cls: type[DocumentT],
        source: str,
        *,
        extra_constructors: Mapping[str, Callable[..., object]] | Iterable[object] = (),
    ) -> DocumentT:
        """Decode Python source statically from AST without ``exec`` or arbitrary imports."""
        try:
            hints = get_type_hints(cls, include_extras=True)
        except Exception:
            hints = {f.name: f.type for f in cls.assignment_fields()}
        symbol_map = discover_type_symbols([cls, *hints.values()])
        symbol_map.update(cls.approved_source_symbols())
        symbol_map.update(_build_constructor_symbol_map(extra_constructors))
        namespace = parse_python_assignments(source, constructors=symbol_map)
        return cls.from_namespace(namespace)

    def body(self) -> CodeBlock:
        """Return one assignment per saved field, separated by blank lines."""
        items: list[object] = []
        for name in self.assignment_names():
            if items:
                items.append(BlankLine())
            items.append(Assignment(name, getattr(self, name)))
        return CodeBlock.from_items(items)

    def to_source(self, *, header: str = "", clean_mode: bool = False) -> str:
        """Render the document as a complete Python module."""
        return generate_python_source(self.body(), header=header, clean_mode=clean_mode)

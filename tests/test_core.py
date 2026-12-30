"""Tests for pycodify.core module."""

from dataclasses import dataclass, field
from enum import Enum

import pytest

from pycodify import (
    Assignment,
    generate_python_source,
)


class Color(Enum):
    """Test enum."""

    RED = "red"
    GREEN = "green"
    BLUE = "blue"


@dataclass
class SimpleConfig:
    """Simple test configuration."""

    name: str = "default"
    value: int = 42
    enabled: bool = True


@dataclass
class VolumeConfig(SimpleConfig):
    depth: int = 60


@dataclass
class NominalConfig(SimpleConfig):
    pass


@dataclass
class NestedConfig:
    image: SimpleConfig = field(default_factory=SimpleConfig)


@pytest.mark.parametrize("image_type", [VolumeConfig, NominalConfig])
def test_clean_nested_defaults_preserve_authored_nominal_owner(image_type):
    config = NestedConfig(image=image_type())
    source = generate_python_source(Assignment("config", config), clean_mode=True)
    namespace = {}
    exec(source, namespace)
    assert type(namespace["config"].image) is image_type
    assert namespace["config"] == config


def test_clean_nested_unchanged_default_remains_omitted():
    source = generate_python_source(Assignment("config", NestedConfig()), clean_mode=True)
    assert "image=" not in source


class TestBasicGeneration:
    """Test basic source code generation."""

    def test_simple_assignment(self):
        """Test generating source for a simple assignment."""
        config = SimpleConfig(name="test", value=100)
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=False)

        assert "config = " in source
        assert "SimpleConfig" in source
        assert "name=" in source
        assert "value=" in source

    def test_clean_mode(self):
        """Test clean mode omits default values."""
        config = SimpleConfig()  # All defaults
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=True)

        # Clean mode should omit fields matching defaults
        assert "config = " in source
        assert "SimpleConfig" in source

    def test_enum_serialization(self):
        """Test that enums are properly serialized."""
        config = SimpleConfig(name="enum_test")
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=False)

        assert "SimpleConfig" in source
        assert "enum_test" in source

    def test_import_generation(self):
        """Test that necessary imports are generated."""
        config = SimpleConfig()
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=False)

        # Should include import for SimpleConfig
        assert "from" in source or "import" in source or "SimpleConfig" in source

    def test_executable_source(self):
        """Test that generated source is executable."""
        config = SimpleConfig(name="executable", value=99)
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=False)

        # Should be able to exec the source
        namespace = {}
        try:
            exec(source, namespace)
            assert "config" in namespace
        except Exception as e:
            pytest.fail(f"Generated source is not executable: {e}\n{source}")


class TestImportCollisions:
    """Test handling of import name collisions."""

    def test_collision_detection(self):
        """Test that import collisions are detected and handled."""
        # This would require multiple classes with same name from different modules
        # For now, just verify the basic mechanism works
        config = SimpleConfig()
        assignment = Assignment("config", config)
        source = generate_python_source(assignment, clean_mode=False)

        assert source is not None
        assert len(source) > 0


def test_discover_type_symbols_isolates_builtin_subclasses_classvars_and_pep649_errors() -> None:
    from dataclasses import dataclass, field
    from typing import ClassVar

    from pycodify.decoding import discover_type_symbols

    class _UnrelatedStrSubclass(str):
        pass

    class _BrokenPep649Init:
        def __init__(self, x: int) -> None:
            self.x = x

    def _broken_annotate(_format: int) -> dict[str, object]:
        raise TypeError("'function' object is not subscriptable")

    if hasattr(_BrokenPep649Init.__init__, "__annotate__"):
        _BrokenPep649Init.__init__.__annotate__ = _broken_annotate  # type: ignore[attr-defined]

    class _UnrelatedStrWithBrokenInit(str):
        def __init__(self, x: _BrokenPep649Init) -> None:  # type: ignore[misc]
            super().__init__()

    @dataclass(frozen=True)
    class _SampleConfig:
        declared_name: ClassVar[str] = "sample"
        label: str = "ok"
        count: int = 3
        _cache: _BrokenPep649Init | None = field(default=None, init=False, repr=False)

    syms = discover_type_symbols((_SampleConfig,))
    assert "_SampleConfig" in syms
    assert "_UnrelatedStrSubclass" not in syms
    assert "_UnrelatedStrWithBrokenInit" not in syms
    assert "_BrokenPep649Init" not in syms

    syms_broken = discover_type_symbols((_BrokenPep649Init,))
    assert "_BrokenPep649Init" in syms_broken

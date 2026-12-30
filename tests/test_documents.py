"""A SourceDocument dataclass is saved as, and loaded from, its field names."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from pycodify import SourceDocument


@dataclass(frozen=True)
class Recipe(SourceDocument):
    title: str
    steps: list[str] = field(default_factory=list)
    loaded_from: str | None = field(default=None, init=False, compare=False)


def test_assignment_names_are_the_constructor_fields() -> None:
    assert Recipe.assignment_names() == ("title", "steps")


def test_source_assigns_each_field_once_and_loads_back_equal() -> None:
    recipe = Recipe(title="tea", steps=["boil", "steep"])

    source = recipe.to_source(header="# Recipe")

    assert source.splitlines()[0] == "# Recipe"
    namespace: dict[str, object] = {}
    exec(source, namespace)
    assert {name for name in namespace if not name.startswith("__")} == {"title", "steps"}
    assert Recipe.from_source(source) == recipe


def test_absent_field_takes_its_declared_default() -> None:
    assert Recipe.from_namespace({"title": "tea"}) == Recipe(title="tea")


def test_absent_required_field_is_an_error() -> None:
    with pytest.raises(ValueError, match="Recipe source must define 'title'"):
        Recipe.from_namespace({"steps": []})


def test_names_outside_the_declaration_are_ignored() -> None:
    assert Recipe.from_namespace({"title": "tea", "other": 1}) == Recipe(title="tea")


from abc import ABC
from enum import Enum
from pathlib import Path
from pycodify import StaticDecodeError, parse_python_assignments


class StepMode(Enum):
    FAST = "fast"
    EXACT = "exact"


class SolverPolicy(ABC):
    pass


@dataclass(frozen=True)
class ExactBnbPolicy(SolverPolicy):
    max_anchors: int = 28
    rmsd_cutoff: float = 1.25


@dataclass(frozen=True)
class GreedyPolicy(SolverPolicy):
    beam_width: int = 12


@dataclass(frozen=True)
class WorkflowDoc(SourceDocument):
    policy: SolverPolicy
    policies: tuple[SolverPolicy, ...]
    mode: StepMode = StepMode.EXACT
    data_dir: Path = Path("/data/campaign/run_a")
    out_dir: Path = Path("/data/campaign/run_b")


def test_from_source_decodes_polymorphic_subclasses_paths_and_enums_without_exec() -> None:
    campaign = Path(Path.cwd().anchor) / "data" / "campaign"
    doc = WorkflowDoc(
        policy=ExactBnbPolicy(max_anchors=36, rmsd_cutoff=1.5),
        policies=(GreedyPolicy(beam_width=16), ExactBnbPolicy(max_anchors=20)),
        mode=StepMode.FAST,
        data_dir=campaign / "input_1",
        out_dir=campaign / "output_1",
    )
    src = doc.to_source(clean_mode=True)
    assert f"path_root = Path({str(campaign)!r})" in src
    decoded = WorkflowDoc.from_source(src)
    assert decoded == doc


def test_from_source_rejects_arbitrary_code_execution() -> None:
    with pytest.raises(StaticDecodeError):
        WorkflowDoc.from_source("__import__('os').system('echo pwned')\n")
    with pytest.raises(StaticDecodeError):
        parse_python_assignments("x = eval('1+1')\n")

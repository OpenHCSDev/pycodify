pycodify
========

``pycodify`` serializes Python dataclasses, enums, callables, and paths into executable Python source and decodes structured Python source documents back into typed objects through static AST parsing without ``exec``.

First round-trip
----------------

.. code-block:: python

   from dataclasses import dataclass
   from pycodify import Assignment, SourceDocument, generate_python_source

   @dataclass(frozen=True)
   class StageConfig:
       name: str = "default"
       workers: int = 4

   config = StageConfig(name="production", workers=8)
   rendered = generate_python_source(Assignment("config", config), clean_mode=True)
   decoded = SourceDocument.from_source(rendered, allowed_types={"StageConfig": StageConfig})
   assert decoded.assignments["config"] == config

Explicit mode is the default (``clean_mode=False``) and records default-valued fields. Pass ``clean_mode=True`` when default elision is desired.

.. toctree::
   :maxdepth: 2

   usage
   architecture
   api

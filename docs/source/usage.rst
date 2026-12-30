How-to guide: format values and decode source documents
=======================================================

Choose clean mode or explicit mode
----------------------------------

Explicit mode (``clean_mode=False``) writes every declared dataclass field. Clean mode (``clean_mode=True``) omits fields whose current values equal their declared defaults:

.. code-block:: python

   from dataclasses import dataclass
   from pycodify import Assignment, generate_python_source

   @dataclass
   class ProcessingConfig:
       input_path: str = "/data/input"
       num_workers: int = 4

   config = ProcessingConfig(input_path="/data/production", num_workers=8)
   concise = generate_python_source(Assignment("config", config), clean_mode=True)
   complete = generate_python_source(Assignment("config", config), clean_mode=False)

Decode source documents statically without exec
-----------------------------------------------

Use ``SourceDocument.from_source`` or ``parse_python_assignments`` with an explicit type whitelist to reconstruct Python assignments from AST nodes without executing arbitrary code:

.. code-block:: python

   from dataclasses import dataclass
   from pycodify import Assignment, SourceDocument, generate_python_source

   @dataclass(frozen=True)
   class EndpointSpec:
       host: str = "localhost"
       port: int = 7777

   text = generate_python_source(Assignment("endpoint", EndpointSpec(port=9000)))
   document = SourceDocument.from_source(text, allowed_types={"EndpointSpec": EndpointSpec})
   assert document.assignments["endpoint"] == EndpointSpec(host="localhost", port=9000)

Implement custom value spelling with PythonSourceLiteral
--------------------------------------------------------

A type whose Python representation is a factory or registry call rather than its constructor subclasses ``PythonSourceLiteral``:

.. code-block:: python

   from dataclasses import dataclass
   from pycodify import (
       Assignment,
       FormatContext,
       PythonSourceLiteral,
       SourceFragment,
       generate_python_source,
       imported_name,
   )

   @dataclass(frozen=True)
   class RegistryLookup(PythonSourceLiteral):
       key: str

       def source_fragment(self, context: FormatContext) -> SourceFragment:
           lookup = imported_name("pycodify", "to_source", context)
           return SourceFragment(f"{lookup.code}({self.key!r})", lookup.imports)

   rendered = generate_python_source(Assignment("entry", RegistryLookup("alpha")))

Type discovery inspects ``init=True`` dataclass fields, ignores ``ClassVar`` declarations, and does not walk ``builtins`` runtime subclasses.

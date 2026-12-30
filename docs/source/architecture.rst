Explanation: two-pass import resolution and static AST decoding
===============================================================

Why code generation runs two passes
-----------------------------------

Emitting valid Python source requires local import aliases before constructor calls are written, yet alias collisions are only known after visiting every referenced type in the object graph. ``generate_python_source`` resolves that dependency in three deterministic stages:

1. **Path discovery**: traverse the document once with ``PathCollector`` so ``PathFactoring`` binds shared parent directories and repeated absolute ``pathlib.Path`` values at the top of the file.
2. **Import collection and collision resolution**: traverse the object graph to collect ``(module, name)`` pairs, then call ``resolve_imports`` to sort imports and derive module-qualified aliases for colliding symbol names.
3. **Final rendering**: traverse the graph with the resolved ``FormatContext.name_mappings`` to emit collision-free Python code.

Nominal formatter registry
--------------------------

Each value family maps to a ``SourceFormatter`` subclass registered automatically through ``__init_subclass__`` and ordered by ``priority``. Unhandled objects raise ``TypeError`` rather than falling back to unparseable ``repr`` text.

Static AST decoding boundary
----------------------------

``src/pycodify/decoding.py`` and ``src/pycodify/documents.py`` parse Python source with ``ast.parse`` and evaluate only whitelisted constructors, attribute accesses, literals, path joins, and sequence assignments. Untrusted statements or unwhitelisted call targets raise ``StaticDecodeError`` immediately without invoking ``exec`` or ``eval``.

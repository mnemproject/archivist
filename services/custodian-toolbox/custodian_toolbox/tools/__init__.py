"""The tool modules. Importing each (via `registry`) registers its `@tool(kind)` functions.

Each module is a thin, deterministic mapping of a named `kind` + params onto the EXISTING
archivist primitives (CloudChain drivers, the bootstrap Stack, content/physical builders). The
tool bodies keep every heavy import (substrate / mnembook / bootstrap / content / physical) LAZY,
so importing the registry stays light and the pure mapping logic is offline-testable with fakes."""

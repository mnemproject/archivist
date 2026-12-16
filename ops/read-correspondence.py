#!/usr/bin/env python3
"""Read a custodian's correspondence REPLY — the OPERATOR side of `content.correspondence` (self-serve).

Moved to mnem-core as `mnem_core.ops.read_correspondence` (B11 wave d, docs/b11-split-plan.md). This script is a thin wrapper kept
so its path still works: run it, import it by name, or load it by path (the tests and the Reading Room's
`ops_module("read-correspondence")` do), and the module you get is an alias of the core one (`ops/_core_script.py`).
"""
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _core_script  # noqa: E402

_core_script.add_service_paths('content', 'index', 'mnembook', 'bootstrap')
_core_script.alias(globals(), "mnem_core.ops.read_correspondence")

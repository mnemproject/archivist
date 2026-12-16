#!/usr/bin/env python3
"""Register a joiner AFTER the custodian accepts their Packet 1 — the JOINER's step-2, in ONE command.

Moved to mnem-core as `mnem_core.ops.register_join` (B11 wave d, docs/b11-split-plan.md). This script is a thin wrapper kept
so its path still works: run it, import it by name, or load it by path (the tests and the Reading Room's
`ops_module("register-join")` do), and the module you get is an alias of the core one (`ops/_core_script.py`).
"""
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _core_script  # noqa: E402

_core_script.add_service_paths('content', 'mnembook', 'physical', 'bootstrap', 'index')
_core_script.alias(globals(), "mnem_core.ops.register_join")

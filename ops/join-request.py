#!/usr/bin/env python3
"""Create a JOIN REQUEST package (Packet 1) — run this FIRST when joining an archive someone else runs.

Moved to mnem-core as `mnem_core.ops.join_request` (B11 wave d, docs/b11-split-plan.md). This script is a thin wrapper kept
so its path still works: run it, import it by name, or load it by path (the tests and the Reading Room's
`ops_module("join-request")` do), and the module you get is an alias of the core one (`ops/_core_script.py`).
"""
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _core_script  # noqa: E402

_core_script.add_service_paths('content')
_core_script.alias(globals(), "mnem_core.ops.join_request")

#!/usr/bin/env python3
"""File a governance request into a custodian's REQUEST BOOK VIA KILAI — no node, no ingress, no GCP.

Moved to mnem-core as `mnem_core.ops.file_request_kilai` (B11 wave d, docs/b11-split-plan.md). This script is a thin wrapper kept
so its path still works: run it, import it by name, or load it by path (the tests and the Reading Room's
`ops_module("file-request-kilai")` do), and the module you get is an alias of the core one (`ops/_core_script.py`).
"""
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _core_script  # noqa: E402

_core_script.add_service_paths('content', 'physical', 'index', 'mnembook', 'bootstrap')
import bootstrap  # noqa: E402,F401 — registers the stack builder, the index factories and the kilai edges
import physical.requests  # noqa: E402,F401 — registers the request record's params wall
_core_script.alias(globals(), "mnem_core.ops.file_request_kilai")

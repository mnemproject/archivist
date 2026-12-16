"""Make the sibling `content` + `physical` + `mnembook` packages importable for index's tests (sys.path, not
an install) — mirrors services/bootstrap/tests/conftest.py and services/physical/tests/conftest.py's approach
for their own siblings. (The `index` package itself is on the path via pyproject's pythonpath=["."].)

Why the siblings are needed: the index is a PROJECTION of the content plane, not an independent store, so
its tests build the genuine upstream and project from that rather than from hand-written index rows — real
`content.treebook`/`content.store`/`content.archiver` books whose commits the projection then indexes
(test_projection, test_projection_cascade, test_app, test_site_app, test_uploads, test_authz), plus
`content.index_sync` and `content.api_participant` for the sync and participant paths. `physical` supplies
the canonical `channel_config` bytes the resolver is asked to route against (test_routing, test_runtime) and
`physical.requests.register_ingest_filer` for the joiner flow. Without those 7 modules die at collection with
ModuleNotFoundError.

`mnembook` is here for a TRANSITIVE reason, not a direct import: test_joiner_flow.py drives the joiner
protocol over real seams, which means a real `bootstrap.stack.build_stack` (it adds `bootstrap` to the path
itself, inline), and build_stack lazily imports `mnembook.client.MnembookClient` when it assembles the stack.
Being lazy, that one does not surface at collection — it fails the 3 joiner tests at run time instead. Its
module load is stdlib-only (substrateinterface stays lazy inside the live-only paths), so it costs the suite
nothing and stays offline.

sys.path makes the sibling PACKAGES importable but does not put their third-party deps in the venv — those
are declared in pyproject's `test` extra (see the note there). Everything stays offline: the chain client is
faked, so `live` is not involved.
"""
import os
import sys

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../services
for _svc in ("content", "physical", "mnembook"):
    _p = os.path.join(_SERVICES, _svc)
    if _p not in sys.path:
        sys.path.insert(0, _p)

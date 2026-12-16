"""Make the sibling `content` package importable for the app tests (sys.path, not an install) — mirrors
services/physical/tests/conftest.py and services/app-runtime/tests/conftest.py's approach for their own
siblings. (The `messenger` package itself is on the path via pyproject's pythonpath=["."].)

Why the sibling is needed: messenger is a thin service OVER a mediated messages book, and `content.message`
is where the message/receipt yTypes and the reused mail sealing actually live. So tests/test_app.py drives
the genuine content stack — a `content.treebook.TreeBook` over a `content.store.ContentStore` +
`content.archiver.Archiver`, sealed with `content.crypto`/`content.keywrap` keys — rather than faking the
book the service is defined against. Without this the module dies at collection with ModuleNotFoundError.

sys.path makes the sibling importable but does not supply its third-party deps; messenger's `test` extra
already declares the ones these paths pull in (blake3 + cryptography). All of it is offline — the roster,
anchor and enc_key chain reads are injected fakes.
"""
import os
import sys

_SERVICES = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../services
for _svc in ("content",):
    _p = os.path.join(_SERVICES, _svc)
    if _p not in sys.path:
        sys.path.insert(0, _p)

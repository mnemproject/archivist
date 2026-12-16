"""Put the sibling service packages on the path so the postoffice tests resolve offline.

The endpoint tests need `content` (envelope + mail crypto). The drain tests build a REAL `content.Databook`
principal book and exercise `physical.email_route` routing, so `physical` + `index` (the repository the
content stack uses) ride too. Mirrors the intake / physical test conventions — no install needed."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_SERVICES = os.path.normpath(os.path.join(_HERE, "..", ".."))
for _svc in ("content", "physical", "index", "mnembook", "bootstrap"):
    _p = os.path.join(_SERVICES, _svc)
    if _p not in sys.path:
        sys.path.insert(0, _p)

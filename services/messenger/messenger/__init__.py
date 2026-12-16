"""mnem messenger (SRV-6) — party-agnostic threaded messaging over a mediated messages book.

See docs/messenger-design.md. `app.create_app` builds the HTTP surface over an injected book + roster +
verify + anchor; `deploy.build_app`/`deploy.live_app` bind it to a live deployment Stack (the Cloud Run
entrypoint is `messenger.deploy:live_app`); `roster.build_roster` parses a policy string; `auth` is the
signed-request envelope.
"""
from .app import create_app
from .auth import AuthError, canonical_request, verify_request
from .deploy import build_app, live_app
from .roster import Roster, build_roster

__all__ = ["create_app", "build_app", "live_app", "AuthError", "canonical_request", "verify_request",
           "Roster", "build_roster"]

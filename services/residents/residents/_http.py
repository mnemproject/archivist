"""The portal's one way to reach the hands over HTTP: the standard library, with REDIRECTS REFUSED.

`urllib`'s default opener follows a 3xx and carries every request header — `Authorization` included — to the new
URL, whatever its host or scheme (CPython's `redirect_request`). The portal's bearer must reach the hands and
nothing else, so a redirect is never followed: the 3xx comes back as an `HTTPError` with its status, which the
callers treat as a failure (`DirectoryUnavailable`, a mailer outage)."""
from __future__ import annotations

import urllib.request


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ARG002
        return None                                   # → urllib raises HTTPError(code); nothing is re-sent


def opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_RefuseRedirects())


def is_redirect(status: int) -> bool:
    return 300 <= int(status) < 400

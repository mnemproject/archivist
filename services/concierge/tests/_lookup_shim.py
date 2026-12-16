"""What the concierge's `/residents/lookup` used to answer, as a plain function over the book.

The route is GONE (Q20 of docs/actants-and-invites-design.md: nothing in the directory routes by email), and so is
`/directory/lookup`. The BOOK rule the portal's lookup applied is still in `directory_actant`
(`portal_holder_by_email`, which `/residents/mail/signin-code` still calls), and the residents tests still pin it.
This shim answers from that rule exactly as the route did, so those tests keep their coverage of the rule without
the route. `tests/test_lookups_removed.py` pins that both routes answer 404.
"""
from __future__ import annotations

import json

from content import residents_settings as rs


class Resp:
    def __init__(self, status: int, body):
        self.status_code, self._body = status, body
        self.text = json.dumps(body, separators=(",", ":"))

    def json(self):
        return self._body


def lookup(rw, email) -> Resp:
    if not isinstance(email, str):
        return Resp(400, {"detail": "email is one address"})
    try:
        key = rs.check_email(email)
    except ValueError:
        return Resp(400, {"detail": "email is one address"})
    holder = rw.hand.book.portal_holder_by_email(key)
    if holder is None:
        return Resp(404, {"detail": "not an active resident"})
    order = [r for r in rs.RIGHTS if r in holder["rights"]]
    return Resp(200, {"resident_id": holder["holder_id"], "display_name": holder.get("display_name"),
                      "emails": list(holder.get("emails") or []), "status": holder["status"], "rights": order,
                      "kind": holder["kind"]})

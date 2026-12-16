"""Timeline inbox — the timeline-shaped surface over the GENERIC ingest spool (`content.inbox`).

The spool/drain machinery this module introduced was promoted book-agnostic (the timeline is ONE
book type, not a mandatory write surface — docs/generic-ingress-plan.md): `content.inbox.Spool`
holds the envelopes, and "file a spooled envelope as a timeline post" is now just the `timeline`
FILER in `inbox.FILERS`. This shim keeps the original call shape (`submit(post, photos)` /
`process_pending`) for the iOS uploader path, `ops/timeline.py drain`, and the live deployment's
spool dirs — old on-disk `{post, photos}` envelopes still drain (inbox normalizes them).
"""
from __future__ import annotations

from typing import Any, Optional

from . import inbox
from .inbox import process_pending  # noqa: F401 — same drain; envelopes carry their filer


class Spool(inbox.Spool):
    """The generic spool with the timeline's original submit shape."""

    def submit(self, post: dict, photos: list, *, now: Optional[float] = None) -> str:  # type: ignore[override]
        """Spool one post: `post` = {posted_at?, caption?, policy?}, `photos` =
        [{data, mime_type, label?, alt?}]. Returns the ticket."""
        if not photos:
            raise ValueError("a post needs at least one photo")
        return super().submit(photos, filer="timeline", params=post, now=now)

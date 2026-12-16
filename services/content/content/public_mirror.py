"""The public serving mirror — the ONE place plaintext leaves the sealed plane (content-plane-
simplification §7), so its writer is GATED and its gate is the design's F3 rule verbatim:

    the mirror write is gated on an INDEPENDENTLY VERIFIABLE public marking: visibility lives in the
    sealed, ANCHORED record, and the mirror writer re-reads it from the anchored tree — never from a
    request parameter or an in-memory flag — and fails closed when it isn't provably public.

Everywhere else in the design a bug degrades to ciphertext or litter; a visibility bug HERE writes
plaintext to a world-readable bucket, irreversibly (edge caches, scrapers, write-once objects the
runtime cannot delete). Hence:

  - `anchored_visibility` resolves the stream's directory card FROM A CHAIN ROOT the caller just read
    (`navigate.resolve` pinned to that root — never the in-memory tree, which could be ahead of or
    behind what the chain attests) and unseals it with the directory book's key. Anything unresolvable
    or undecodable is None — and None means DENY.
  - `PublicMirrorWriter.write` re-gates EVERY byte: only content whose anchored marking is exactly
    `"public"` is ever mirrored. The one-way door (§7 F15) follows: a stream that never had the public
    marking never emits a public byte ("visibility is decided before the first public byte"); a
    marking later narrowed to `granted` stops FUTURE bytes (the gate re-reads), while the bytes
    already served are beyond any toggle — un-publishing them is the custodian's de-publish runbook
    (`ops/depublish.py`: un-link, bucket delete, CDN purge), never a flag. That runbook removes THIS
    mirror's keys unconditionally, because they are namespaced per book. It cannot do the same in the
    shared public namespace (`store.PUBLIC_NAMESPACE`), where identical bytes from two books dedup to one
    address: there it computes a live set over every remaining public root first, and retains anything
    another book still reaches. Neither half erases what the edge already served.

The mirror is a DERIVED, DISPOSABLE projection of the sealed truth (never a second source of truth):
it holds cleartext copies at STABLE SERVING KEYS (`<book>/stream/<session>/<name>` — HLS players need
a fixed playlist URL whose content changes), so the writer takes a plain overwriting `put(key, bytes)`
— the private bucket's create-only discipline protects TRUTH; the mirror is rebuildable from it.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Optional

from . import navigate
from .directory_card import card_path

PUBLIC = "public"
# Visibilities whose CLEARTEXT may be served on the public plane. `public` (listed) + `unlisted`
# (watchable by link, not listed) are byte-public; `granted` is NOT mirrored (sealed/gated reads only).
MIRRORABLE = ("public", "unlisted")


def anchored_visibility(archiver: Any, channel_id: int, chain_root: Optional[str],
                        book_uuid: str, *, key: bytes) -> Optional[str]:
    """The stream's `visibility`, re-read from the ANCHORED directory tree at `chain_root` (the root the
    caller just read from the chain — the independently verifiable marking, §7 F3). None — meaning the
    caller must FAIL CLOSED — when there is no root, no card at the sharded path, or the card doesn't
    decode; never an exception, never a guess."""
    if not chain_root:
        return None
    try:
        kuri = navigate.resolve(archiver.store, chain_root, card_path(book_uuid))
        card = json.loads(archiver.retrieve(kuri, channel_id, key=key))
        # NO default: the discovery-listing schema may default an absent field to public, but THIS
        # gate feeds the one irreversible plaintext path — a card that doesn't carry the field is
        # not PROVABLY public (schema drift, a foreign object at the path), so it denies.
        vis = card.get("visibility")
        return vis if isinstance(vis, str) else None
    except Exception:  # noqa: BLE001 — unresolvable/undecodable marking = None = deny (fail closed)
        return None


class PublicMirrorWriter:
    """The gated plaintext writer. `put(key, data)` is the public-bucket write (overwriting — serving
    keys are stable); `resolve_visibility(book_uuid) -> str|None` re-reads the ANCHORED marking (bind
    `anchored_visibility` over a fresh chain-root read; never cache it across writes). `prefix` (e.g.
    the app id) namespaces the serving keys like the private layout does."""

    def __init__(self, put: Callable[[str, bytes], Any],
                 resolve_visibility: Callable[[str], Optional[str]], *, prefix: str = "",
                 on_refusal: Optional[Callable[[str, str], Any]] = None):
        self._put = put
        self._resolve = resolve_visibility
        self._prefix = prefix
        self._on_refusal = on_refusal

    @classmethod
    def over_chain(cls, put: Callable[[str, bytes], Any], archiver: Any, channel_id: int, *,
                   key: bytes, current_root: Callable[[], Optional[str]], prefix: str = "",
                   on_refusal: Optional[Callable[[str, str], Any]] = None) -> "PublicMirrorWriter":
        """The SAFE binding, made structural: `current_root` is a callable that reads the directory
        channel's LIVE anchored root (e.g. `lambda: mnembook.channel_custodian_metadata(dir_ch)`),
        and every `write` re-reads it — the fresh-root discipline `anchored_visibility` demands can't
        be forgotten because this constructor owns it. Prefer this over hand-binding
        `resolve_visibility` (where a cached or in-memory root is a one-line mistake with an
        irreversible blast radius)."""
        def resolve(book_uuid: str) -> Optional[str]:
            return anchored_visibility(archiver, channel_id, current_root(), book_uuid, key=key)
        return cls(put, resolve, prefix=prefix, on_refusal=on_refusal)

    def serving_key(self, book_uuid: str, session_id: str, name: str) -> str:
        return f"{self._prefix}{book_uuid}/stream/{session_id}/{name}"

    def write(self, book_uuid: str, session_id: str, name: str, data: bytes) -> bool:
        """Mirror one cleartext object (a segment, a rendered `live.m3u8`) iff the book's ANCHORED
        marking is byte-public (`public` OR `unlisted`) RIGHT NOW. Returns True when mirrored, False when
        refused — a refusal is the gate working, not an error (the caller keeps serving the sealed plane)."""
        vis = self._resolve(book_uuid)
        if vis not in MIRRORABLE:
            if self._on_refusal is not None:
                self._on_refusal(book_uuid, f"anchored visibility is {vis!r}, not in {MIRRORABLE} — "
                                            f"no public byte leaves the sealed plane")
            return False
        self._put(self.serving_key(book_uuid, session_id, name), bytes(data))
        return True

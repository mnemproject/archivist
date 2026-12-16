"""The postoffice's durable spool — the inbound mailbox the endpoint writes and the drain consumes.

Cloud Run is STATELESS: an instance scales to zero and recycles, so instance-local storage would LOSE
spooled mail between cold starts. The store is therefore external-durable by construction — mirroring
`intake.store`. Two backends behind one Protocol:

  - `InMemoryStore` — tests + a single-instance dev run (volatile).
  - `GcsStore` — production: one small JSON object per packet in a bucket, keyed by the four lifecycle
    PREFIXES a packet moves between (`inbound/` → `delivered/` | `unrouted/` | `dropped/`).

Every packet is visible and NEVER lost: an unroutable message moves to `unrouted/` (a human can inspect
it), a mail-loop / drop-action message moves to `dropped/` (with a reason), a delivered message moves to
`delivered/`. A packet that FAILS to deliver stays in `inbound/` and is retried next pass — but only up
to a bounded number of attempts: a routed-but-persistently-undeliverable packet (e.g. the operator's
principal never verifies / has no enc_key) moves to `failed/` (a terminal, still-VISIBLE dead-letter a
human can inspect + re-inject), so a knowable-undeliverable address can't grow `inbound/` unboundedly or
make every drain pass re-attempt an ever-growing backlog.

`held/` (organization build plan D2) is where a message goes when the recipient's INBOX POLICY does not let it
straight in: the policy said hold, the sender is not authenticated, the policy could not be read, or a person
must approve it first. A held packet carries the `reason` and `needs_approval`; it is never filed into a book
by the drain. Like every other bucket it is visible and never lost.

Plan D3 adds the way OUT of `held/`: an approved `deliver_message` request RELEASES a held packet (the drain
files it, then `move_from(HELD, DELIVERED, …)` stamps the approving request's uuid), and a rejected one moves it
to `dropped/`. `get` reads one packet in any bucket (the release checks the held bytes against the request's
sha256 before it acts).
"""
from __future__ import annotations

import json
from typing import Optional, Protocol

# The lifecycle prefixes a packet moves between (`failed/` is the bounded-retry dead-letter, § the drain).
INBOUND, DELIVERED, UNROUTED, DROPPED, FAILED = "inbound", "delivered", "unrouted", "dropped", "failed"
HELD = "held"          # D2: the inbox policy held it (or it awaits a person's approval) — never auto-filed
RELEASING = "releasing"  # D3: a release CLAIMED it out of held/ (so a concurrent drop cannot); then delivered/
# every bucket a packet can sit in once disposed — `seen` consults these, so a provider retry of a held or
# dropped message is never re-spooled (and so never re-decided)
_DISPOSED = (DELIVERED, UNROUTED, DROPPED, HELD, RELEASING)


class Store(Protocol):
    """Keyless persistence for inbound-email packets (plain dicts). The store never interprets a packet
    beyond its `uuid`; the routing/sealing decisions live in the drain, the auth in the app layer."""

    def put_inbound(self, uuid: str, packet: dict) -> None: ...
    def get_inbound(self, uuid: str) -> Optional[dict]: ...
    def list_inbound(self) -> list: ...
    def move(self, uuid: str, dest: str, *, reason: Optional[str] = None,
             fields: Optional[dict] = None) -> None: ...
    def seen(self, uuid: str) -> bool: ...
    def get(self, prefix: str, uuid: str) -> Optional[dict]: ...
    def move_from(self, src: str, dest: str, uuid: str, *, reason: Optional[str] = None,
                  fields: Optional[dict] = None) -> bool: ...


class InMemoryStore:
    """Volatile store for tests + single-instance dev. Not for a scale-to-zero Cloud Run deploy."""

    def __init__(self) -> None:
        self._by_prefix: dict = {INBOUND: {}, DELIVERED: {}, UNROUTED: {}, DROPPED: {}, FAILED: {}, HELD: {},
                                 RELEASING: {}}

    def put_inbound(self, uuid: str, packet: dict) -> None:
        self._by_prefix[INBOUND][uuid] = dict(packet)

    def get_inbound(self, uuid: str) -> Optional[dict]:
        p = self._by_prefix[INBOUND].get(uuid)
        return dict(p) if p else None

    def list_inbound(self) -> list:
        return [dict(p) for _u, p in sorted(self._by_prefix[INBOUND].items())]

    def move(self, uuid: str, dest: str, *, reason: Optional[str] = None,
             fields: Optional[dict] = None) -> None:
        """Move a packet out of `inbound/` into `dest` (`delivered`/`unrouted`/`dropped`/`held`), stamping an
        optional `reason` (dropped, held) and any extra `fields` (held: `needs_approval`, the policy
        decision). Idempotent-friendly: a missing source is a no-op."""
        self.move_from(INBOUND, dest, uuid, reason=reason, fields=fields)

    def move_from(self, src: str, dest: str, uuid: str, *, reason: Optional[str] = None,
                  fields: Optional[dict] = None) -> bool:
        """Move a packet from `src` to `dest` (D3: `held` → `delivered` / `dropped`), stamping `reason` and
        `fields`. Returns False (and changes nothing) when the packet is not in `src`."""
        packet = self._by_prefix.get(src, {}).pop(uuid, None)
        if packet is None:
            return False
        packet = {**packet, **(fields or {})}
        if reason is not None:
            packet = {**packet, "reason": reason}
        self._by_prefix.setdefault(dest, {})[uuid] = packet
        return True

    def get(self, prefix: str, uuid: str) -> Optional[dict]:
        p = self._by_prefix.get(prefix, {}).get(uuid)
        return dict(p) if p else None

    def seen(self, uuid: str) -> bool:
        """True if this uuid exists in ANY lifecycle prefix — the endpoint's idempotency check. Consulting
        only `inbound/` would re-spool (and so re-deliver) a message whose provider retry lands AFTER the
        drain already disposed it; a message once seen is seen forever within the spool's lifetime."""
        return any(uuid in self._by_prefix[p] for p in (INBOUND,) + _DISPOSED)

    # test/inspection helpers ---------------------------------------------------------------------
    def list_prefix(self, prefix: str) -> list:
        return [dict(p) for _u, p in sorted(self._by_prefix.get(prefix, {}).items())]

    def count(self, prefix: str) -> int:
        return len(self._by_prefix.get(prefix, {}))


class GcsStore:  # pragma: no cover — live backend (needs google-cloud-storage + a bucket)
    """Durable GCS-backed spool — one JSON object per packet, so any Cloud Run instance serves any packet
    and a scale-to-zero recycle loses nothing. Layout under `prefix`:
        <prefix>/inbound/<uuid>.json
        <prefix>/delivered/<uuid>.json
        <prefix>/unrouted/<uuid>.json
        <prefix>/dropped/<uuid>.json
        <prefix>/failed/<uuid>.json      (bounded-retry dead-letter — still visible + re-injectable)
        <prefix>/held/<uuid>.json        (D2: held by the inbox policy / awaiting approval — never auto-filed)
    A `move` copies the object to the destination prefix and deletes the source (GCS has no atomic rename).
    """

    def __init__(self, bucket: str, *, prefix: str = "postoffice", client=None) -> None:
        from google.cloud import storage  # noqa: PLC0415 — live-only
        self._bucket = (client or storage.Client()).bucket(bucket)
        self._prefix = prefix.strip("/")

    def _blob(self, sub: str, uuid: str):
        return self._bucket.blob(f"{self._prefix}/{sub}/{uuid}.json")

    def put_inbound(self, uuid: str, packet: dict) -> None:
        self._blob(INBOUND, uuid).upload_from_string(json.dumps(packet), content_type="application/json")

    def get_inbound(self, uuid: str) -> Optional[dict]:
        blob = self._blob(INBOUND, uuid)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    def list_inbound(self) -> list:
        out = []
        for blob in self._bucket.list_blobs(prefix=f"{self._prefix}/{INBOUND}/"):
            out.append(json.loads(blob.download_as_bytes()))
        return sorted(out, key=lambda p: (p.get("received_at", ""), p.get("uuid", "")))

    def move(self, uuid: str, dest: str, *, reason: Optional[str] = None,
             fields: Optional[dict] = None) -> None:
        self.move_from(INBOUND, dest, uuid, reason=reason, fields=fields)

    def move_from(self, src: str, dest: str, uuid: str, *, reason: Optional[str] = None,
                  fields: Optional[dict] = None) -> bool:
        blob = self._blob(src, uuid)
        if not blob.exists():
            return False
        packet = json.loads(blob.download_as_bytes())
        packet.update(fields or {})
        if reason is not None:
            packet["reason"] = reason
        self._blob(dest, uuid).upload_from_string(json.dumps(packet), content_type="application/json")
        blob.delete()
        return True

    def get(self, prefix: str, uuid: str) -> Optional[dict]:
        blob = self._blob(prefix, uuid)
        return json.loads(blob.download_as_bytes()) if blob.exists() else None

    def seen(self, uuid: str) -> bool:
        """True if this uuid exists in ANY lifecycle prefix — see `InMemoryStore.seen`. Cheap existence
        checks, no listing."""
        return any(self._blob(p, uuid).exists() for p in (INBOUND,) + _DISPOSED)

    def list_prefix(self, prefix: str) -> list:
        return [json.loads(b.download_as_bytes())
                for b in self._bucket.list_blobs(prefix=f"{self._prefix}/{prefix}/")]

    def count(self, prefix: str) -> int:
        return sum(1 for _ in self._bucket.list_blobs(prefix=f"{self._prefix}/{prefix}/"))

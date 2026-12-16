#!/usr/bin/env python3
"""De-publish content from the PUBLIC plane — the custodian runbook that answers a member's "did you
delete it" with something true.

Publishing is a one-way door: public objects are world-readable at a stable content address and the tenant
runtime holds no delete, so once cleartext has been served only the CUSTODIAN can remove it. This tool
removes what our control actually reaches, and reports — as part of its output, not as a footnote — where
that control stops. It never promises erasure of the past.

Two shapes of public bytes, and they are NOT symmetric:

  A. **the per-book stream mirror** — `<prefix><book_uuid>/stream/<session>/<name>`, cleartext copies at
     stable serving keys (`content.public_mirror`). Namespaced per book, so nobody else can be reaching
     them: `plan_depublish` lists the prefix and every key is the book's own to delete.

  B. **the shared public namespace** — `<prefix>public/<schema>/<ab>/<cd>/<hash>` (`content.store.
     PUBLIC_NAMESPACE`), where a public book writes its whole tree, leaves AND folders, in cleartext. It is
     CONTENT-ADDRESSED AND DEDUPED ACROSS BOOKS: two members publishing identical bytes write the same key.
     So a blob reachable from the de-published book may ALSO be reachable from someone else's, and deleting
     it breaks THEIR reel. `plan_erasure` is the half that establishes this, and it is why this tool
     computes a live set instead of listing a prefix.

  plan (default):  depublish.py --store-ref gs://<bucket> --book <uuid> --channel 1 --channel 2 …
  erase:           … --unlink-confirmed --apply
  purge the edge:  … --serve-base https://cdn.mnembyte.net [--cf-zone <id> --cf-token-env CF_TOKEN]

DRY-RUN BY DEFAULT — deleting requires an explicit `--apply`, and `--apply` additionally requires
`--unlink-confirmed` (see `unlink_steps`: the un-link is an APP act this tool cannot perform, and deleting
bytes that are still mounted in a live feed produces 404s where a removal was wanted).

FAIL CLOSED, LOUDLY. Every path that cannot establish the complete live set raises `LiveSetIncomplete` and
DELETES NOTHING. A partial live set is not a smaller true answer: it is a set of references nobody saw, and
acting on it deletes bytes someone still reaches. `physical.publish.ZoneListingIncomplete` is the precedent
and the reasoning is identical.

`ContentStore.delete` is deliberately NOT used and deliberately NOT weakened — it refuses the shared
namespace because a BOOK cannot know whether a shared blob is safe to remove. That reasoning is still true.
What changes here is only WHO is asking: the custodian holds `objects.list` over every public root and can
establish what a book never could. Hence a custodian tool in `ops/`, beside `orphan-gc.py`, over
`_content_plane_gcs`'s listing surface — never a runtime capability.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
for _svc in ("mnembook", "content", "physical"):
    _p = os.path.join(_HERE, "..", "services", _svc)
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from _content_plane_gcs import (BlobLister, FakeBlobLister, GcsBlobLister,  # noqa: E402,F401
                                key_to_kuri, parse_store_ref, public_prefix, public_store,
                                store_for_book)


class LiveSetIncomplete(RuntimeError):
    """The complete set of references into the shared public namespace could not be established, so
    nothing is deleted.

    The twin of `physical.publish.ZoneListingIncomplete`, for the same reason: a listing that stopped
    early, a root that would not resolve, a tree that would not walk, or a chain that answered for no
    channels is not a smaller true answer. It is a set of references this run did not see — and every
    unseen reference is a blob some other member still reaches. Raising BEFORE the first delete leaves the
    public plane exactly as it was."""


# ---- A · the per-book stream mirror (namespaced, nobody else reaches it) ----------------------------------

def plan_depublish(lister, *, prefix: str, book_uuid: str, session_id: str | None = None) -> list:
    """The serving keys to remove: everything under the book's mirror prefix, or one session's. Pure —
    injected lister, so it's testable and the plan is printable before any delete.

    No live set is needed here and none would mean anything: the stream mirror key embeds the book_uuid,
    so these objects are unreachable from any other book by construction."""
    scope = f"{prefix}{book_uuid}/stream/"
    if session_id:
        scope = f"{scope}{session_id}/"
    return sorted(b.key for b in lister.list_blobs(scope))


# ---- B · the shared public namespace — the live-set decision, PURE ----------------------------------------

@dataclass(frozen=True)
class ErasurePlan:
    """What `--apply` would do to the shared public namespace, and — the interesting half — what it would
    NOT do and why. `retained` is `(key, book_uuid)`: the blob, and a book that still reaches it."""

    candidates: int = 0
    delete_keys: list[str] = field(default_factory=list)
    retained: list[tuple[str, str]] = field(default_factory=list)
    skipped_by_grace: list[str] = field(default_factory=list)
    bytes_erasable: int = 0

    def as_dict(self) -> dict:
        return {"candidates": self.candidates,
                "erasable": len(self.delete_keys),
                "retained_because_still_referenced": len(self.retained),
                "skipped_by_grace": len(self.skipped_by_grace),
                "bytes_erasable": self.bytes_erasable,
                "delete_keys": list(self.delete_keys),
                "retained": [{"key": k, "still_reached_by_book": b} for k, b in self.retained],
                "grace_keys": list(self.skipped_by_grace)}


def plan_erasure(candidates, target_kuris, live_by_kuri, *, prefix: str, now: datetime,
                 grace: timedelta) -> ErasurePlan:
    """Decide, PURELY, which shared-namespace objects the de-publish may erase.

    `candidates`: `BlobInfo`s listed under `<prefix>public/` — the whole shared namespace.
    `target_kuris`: the closure of the book being de-published. A key outside it is somebody else's
        publication that this book never touched, and is not this operation's business at all.
    `live_by_kuri`: kuri → a book_uuid that STILL reaches it, over every REMAINING public root (the target
        excluded, because it has already been un-linked). Built by `compute_live_by_kuri`, which raises
        rather than returning a partial map.

    A candidate is erased iff it is (1) in the target's closure, (2) in NO remaining public root's closure,
    and (3) at least `grace` old. The grace window is the same rule `orphan-gc.py` states and for the same
    reason, reaching further here: the shared namespace is DEFINED by different books writing identical
    bytes, and a push lands its blobs BEFORE the root that references them is anchored. So a blob another
    member pushed minutes ago is genuinely reachable from nothing yet, and deleting it destroys an
    in-flight publication that had not done anything wrong. Age is the only thing that distinguishes it
    from litter, exactly as in the reaper.

    A key that does not parse as a content address (a stray/foreign object) is never a candidate."""
    plan_candidates = 0
    to_delete: list[str] = []
    retained: list[tuple[str, str]] = []
    graced: list[str] = []
    reclaim = 0
    for info in candidates:
        kuri = key_to_kuri(info.key, prefix)
        if kuri is None or kuri not in target_kuris:
            continue                     # foreign shape, or not published by this book
        plan_candidates += 1
        holder = live_by_kuri.get(kuri)
        if holder is not None:
            retained.append((info.key, holder))
            continue
        if now - info.updated < grace:
            graced.append(info.key)      # possibly an in-flight push by another book — not litter
            continue
        to_delete.append(info.key)
        reclaim += info.size
    return ErasurePlan(candidates=plan_candidates, delete_keys=sorted(to_delete),
                       retained=sorted(retained), skipped_by_grace=sorted(graced),
                       bytes_erasable=reclaim)


# ---- B · establishing the live set (the part that must fail closed) ---------------------------------------

def collect_public_keys(lister, prefix: str) -> list:
    """Every object under the shared public namespace, as a LIST — the listing materialized here so a
    failure partway through the walk is caught HERE, before any planning, rather than silently truncating
    a generator that the planner would then read as "no more references".

    Any error out of the lister becomes `LiveSetIncomplete`. `GcsBlobLister.list_blobs` paginates lazily,
    so a credentials expiry or a transport failure surfaces mid-iteration; swallowing it would hand the
    planner a prefix of the truth and the planner cannot tell a prefix from the whole."""
    out = []
    try:
        for info in lister.list_blobs(prefix):
            out.append(info)
    except LiveSetIncomplete:
        raise
    except Exception as exc:  # noqa: BLE001 — ANY listing failure means the namespace is only half seen
        raise LiveSetIncomplete(
            f"listing the public namespace {prefix!r} failed after {len(out)} objects ({type(exc).__name__}: "
            f"{exc}) — refusing to plan an erasure against a listing that cannot prove it reached the end, "
            f"because every object it did not reach is a reference nobody saw") from exc
    return out


def book_public_closure(store, root: str, *, book_uuid: str, tree_closure) -> set[str]:
    """Every kuri one public root reaches: `tree_closure` UNION the native sealed blobs it fills.

    The union is not optional. A leaf yObj points at its media through `source.ypath`, and a closure that
    counted only structure would say a 530MB video was 23KB of yObjs — as a LIVE set that under-counts
    what is still referenced, which on this path means deleting somebody's media while keeping its
    metadata. `content.replicate.tree_closure` accumulates both in one walk; that is what `_blobs` is for.

    A public book seals nothing (`TreeBook(shared=True)`), so this walk needs no key — which is precisely
    what makes a key-free custodian able to establish a live set a book never could."""
    blobs: set[str] = set()
    kuris = tree_closure(store, root, home_book_uuid=book_uuid, _blobs=blobs)
    return set(kuris) | blobs


def compute_live_by_kuri(store, roots, *, tree_closure) -> dict[str, str]:
    """kuri → a book_uuid that still reaches it, over every REMAINING public root.

    `roots` is `[(book_uuid, root_kuri), …]`, already excluding the book being de-published. The value is
    an attribution, not a count: "retained because <book> still reaches it" is the line a custodian can
    actually give a member, and a bare boolean cannot be checked by anyone.

    RAISES `LiveSetIncomplete` when any single root will not walk. Skipping the bad root and continuing
    would produce a live set that is smaller than the truth by exactly the references that root held —
    which is the deletion of another member's bytes, arrived at through an error that was logged."""
    live: dict[str, str] = {}
    for book_uuid, root in roots:
        try:
            reached = book_public_closure(store, root, book_uuid=book_uuid, tree_closure=tree_closure)
        except Exception as exc:  # noqa: BLE001 — an unwalkable root is an unknown live set, never an empty one
            raise LiveSetIncomplete(
                f"the public root {root} of book {book_uuid} would not walk ({type(exc).__name__}: {exc}) "
                f"— its references are unknown, so this run cannot establish that any blob is unreferenced") \
                from exc
        for kuri in reached:
            live.setdefault(kuri, book_uuid)
    return live


def remaining_public_roots(book_client, channel_ids, *, store, exclude_book: str) -> list:
    """Which channels still hold a PUBLIC root, as `[(book_uuid, root_kuri), …]`, `exclude_book` dropped.

    "Public" is decided WITHOUT keys and WITHOUT app schema, by the one test that is both structural and
    independently verifiable: does the anchored root RESOLVE IN THE PUBLIC NAMESPACE? A public book writes
    its whole tree there in cleartext, a private book writes none of it — so a root the public store holds
    is a root that can reach public bytes, and one it does not hold cannot. Reading a directory card's
    `visibility` marking would be the app's answer to a different question, would need the directory book's
    key, and would leave this tool wrong on any deployment that is not that app.

    RAISES `LiveSetIncomplete` on an empty channel list (the false-all-clear class: a run that resolves
    zero channels would report every blob unreferenced and erase the lot), and on any chain or store read
    that fails — an unreadable channel is a channel whose references are unknown."""
    ids = [int(c) for c in channel_ids]
    if not ids:
        raise LiveSetIncomplete(
            "no channels to examine — a de-publish that establishes its live set from ZERO channels would "
            "find every blob unreferenced and erase all of them. Pass --channel (repeatable) or "
            "--all-channels.")
    roots: list[tuple[str, str]] = []
    for channel_id in ids:
        try:
            book_uuid = book_client.book_uuid_of(channel_id)
            root = book_client.channel_custodian_metadata(channel_id)
        except Exception as exc:  # noqa: BLE001
            raise LiveSetIncomplete(
                f"channel {channel_id} would not resolve ({type(exc).__name__}: {exc}) — whether it holds "
                f"a public root that still reaches these blobs is unknown") from exc
        if not book_uuid or book_uuid == exclude_book:
            continue
        if not root:
            # No anchored root: this book references nothing YET. Its in-flight push is covered by the
            # grace window in `plan_erasure`, not by pretending it has a root to walk.
            continue
        try:
            held = store.has(root)
        except Exception as exc:  # noqa: BLE001
            raise LiveSetIncomplete(
                f"could not determine whether book {book_uuid}'s root {root} lives in the public namespace "
                f"({type(exc).__name__}: {exc}) — an undecided root is an unknown live set") from exc
        if held:
            roots.append((book_uuid, root))
    return roots


# ---- 1 · the un-link, which this tool cannot perform and therefore states exactly -------------------------

def unlink_steps(book_uuid: str, *, feed_book_uuid: str | None = None) -> list[str]:
    """The exact un-link the custodian must perform BEFORE this tool erases anything — reported, because
    this tool genuinely cannot do it and will not pretend otherwise.

    Un-linking is removing reachability, and it is the part that always works: it needs no live set, it
    breaks nobody else's reel, and after it the content is gone from every public surface even if not one
    byte is deleted. Deletion is the part that is conditional. So it goes first, always.

    IT IS AN APP ACT. The mount lives in the mnembyte feed's `mount_folder` entry for the book's
    `feed_mount_path`, and the mnembyte application is not in this repository — its source is its own code
    book. Dropping the mount is a write to the FEED book by the feed's actant, and the anchored-visibility
    narrowing is a write to the app's directory card. This tool holds neither seat and no chain signer, and
    inventing a chain write here — guessing at a schema in another repo, signed by a custodian key — is how
    a de-publish corrupts a feed root instead of clearing one. So: state the step, refuse to delete until
    the operator confirms it was done (`--unlink-confirmed`), and let the app do the app's job."""
    feed = feed_book_uuid or "<feed book>"
    return [
        f"1. In the mnembyte app: drop book {book_uuid}'s mount from the public feed — remove the "
        f"`mount_folder` entry at `feed_mount_path({book_uuid})` in feed book {feed}, and commit + anchor "
        f"the feed's new root. This is what makes the content unreachable from discovery.",
        f"2. In the mnembyte app: narrow book {book_uuid}'s anchored visibility away from `public`/"
        f"`unlisted` (the directory card's `visibility`), and anchor it. `content.public_mirror` re-reads "
        f"that marking on every write, so this stops any FUTURE public byte at the mirror gate.",
        "3. Confirm both are anchored, then re-run this tool with --unlink-confirmed --apply. Erasing "
        "bytes that are still mounted turns a live feed into 404s instead of removing an entry from it.",
    ]


# ---- 4 · the report, including the limits ----------------------------------------------------------------

# What a de-publish cannot reach, stated in the output rather than in a docstring nobody pastes to a member.
IRRECOVERABLE = [
    "Edge caches and CDN copies already served: a purge evicts Cloudflare's edge, and it cannot reach a "
    "browser cache, a downstream proxy, or a response already delivered.",
    "Copies downloaded, screen-recorded, or scraped while the content was public: outside anyone's control, "
    "permanently.",
    "Sealed replicas in other members' own books: a like copies the cleartext and re-seals it under the "
    "liker's key, so it is a DIFFERENT ciphertext at a different address in a book this custodian does not "
    "hold. Those persist, unserved and undiscoverable, once the content is denylisted — they are not "
    "erasable by this tool.",
    "The on-chain anchor: the chain records a root HASH, not content. It is not deleted (it cannot be), and "
    "it contains none of the bytes — a hash of content nobody can now fetch reveals nothing.",
]


def render_member_answer(report: dict) -> str:
    """The de-publish written out as the answer to "did you delete it" — the thing a custodian pastes to a
    member. It says what was removed, what was kept and by whose reference, what was purged, and what is
    beyond recall. A report that stated only the successes would be the dishonest half of a true story."""
    lines: list[str] = []
    book = report.get("book", "")
    lines.append(f"De-publish of book {book} — {'APPLIED' if report.get('apply') else 'DRY RUN (nothing was changed)'}")
    lines.append("")
    unlink = report.get("unlink", {})
    if unlink.get("confirmed"):
        lines.append("Un-linked: the book's feed mount and public visibility were retracted in the app "
                     "before this run (confirmed by the operator). It is unreachable from discovery.")
    else:
        lines.append("Un-link: NOT confirmed — this tool cannot perform it. Required steps:")
        lines.extend(f"    {s}" for s in unlink.get("steps", []))
    lines.append("")
    mirror = report.get("stream_mirror", {})
    lines.append(f"Stream-mirror objects removed: {mirror.get('deleted', 0)} of {mirror.get('planned', 0)} planned.")
    plan = report.get("shared_namespace", {})
    lines.append(f"Shared public objects erased: {report.get('erased', 0)} of {plan.get('candidates', 0)} "
                 f"this book published ({plan.get('bytes_erasable', 0)} bytes).")
    retained = plan.get("retained") or []
    if retained:
        lines.append(f"RETAINED — {len(retained)} object(s) hold bytes another published book still reaches, "
                     f"so deleting them would break that member's content. They are deduped: identical "
                     f"bytes have one address. Still reached by:")
        for row in retained[:20]:
            lines.append(f"    {row['key']}  ← book {row['still_reached_by_book']}")
        if len(retained) > 20:
            lines.append(f"    … and {len(retained) - 20} more")
    graced = plan.get("grace_keys") or []
    if graced:
        lines.append(f"HELD BACK — {len(graced)} object(s) are newer than the grace window and may belong to "
                     f"another member's in-flight publication. Re-run after the window to erase them.")
    cdn = report.get("cdn", {})
    if cdn.get("purged"):
        lines.append(f"CDN: {cdn['purged']} URL(s) purged from the edge.")
    elif cdn.get("gap"):
        lines.append(f"CDN: NOT PURGED — {cdn['gap']}. The origin objects are gone; the edge may keep "
                     f"serving them until its TTL expires.")
    lines.append("")
    lines.append("What cannot be recalled:")
    lines.extend(f"    - {limit}" for limit in IRRECOVERABLE)
    return "\n".join(lines)


def purge_url(key: str, *, prefix: str, serve_base: str) -> str:
    """The public URL an object key is served at — the CDN purge takes URLs, the bucket takes keys. The
    store prefix is the bucket-internal namespacing and is NOT part of the served path."""
    tail = key[len(prefix):] if prefix and key.startswith(prefix) else key
    return f"{serve_base.rstrip('/')}/{tail}"


# ---- the wiring ------------------------------------------------------------------------------------------

def run(*, store_ref: str, book_uuid: str, channels, lister, book_client, store,
        tree_closure, target_root: str | None, apply: bool, unlink_confirmed: bool,
        grace: timedelta, now: datetime | None = None, session_id: str | None = None,
        serve_base: str | None = None, purge=None, purge_gap: str | None = None,
        feed_book_uuid: str | None = None) -> dict:
    """Orchestrate one de-publish: un-link (reported) → live set + erase → CDN purge → honest report.
    Everything external is injected, so the whole run is exercised with fakes and no network."""
    now = now or datetime.now(timezone.utc)
    _bucket, root_prefix = parse_store_ref(store_ref) if store_ref.startswith("gs://") else ("", "")
    pub_prefix = public_prefix(store_ref)

    report: dict = {"store_ref": store_ref, "book": book_uuid, "apply": bool(apply),
                    "grace_hours": grace.total_seconds() / 3600.0,
                    "unlink": {"confirmed": bool(unlink_confirmed),
                               "performable_here": False,
                               "steps": unlink_steps(book_uuid, feed_book_uuid=feed_book_uuid)}}

    # A · the per-book stream mirror.
    mirror_keys = plan_depublish(lister, prefix=root_prefix, book_uuid=book_uuid, session_id=session_id)
    mirror_deleted = 0

    # B · the shared namespace: the target's closure, then every remaining public root's.
    if target_root:
        try:
            target_kuris = book_public_closure(store, target_root, book_uuid=book_uuid,
                                               tree_closure=tree_closure)
        except Exception as exc:  # noqa: BLE001
            raise LiveSetIncomplete(
                f"the de-published book's own root {target_root} would not walk ({type(exc).__name__}: "
                f"{exc}) — what it published into the public namespace is unknown, so there is no set of "
                f"objects this run can honestly claim to be erasing") from exc
        roots = remaining_public_roots(book_client, channels, store=store, exclude_book=book_uuid)
        live_by_kuri = compute_live_by_kuri(store, roots, tree_closure=tree_closure)
        candidates = collect_public_keys(lister, pub_prefix)
        plan = plan_erasure(candidates, target_kuris, live_by_kuri, prefix=pub_prefix, now=now, grace=grace)
        report["remaining_public_roots"] = len(roots)
    else:
        plan = ErasurePlan()
        report["remaining_public_roots"] = 0
        report["note"] = ("no --root given: the book has no anchored public root to walk, so only the "
                          "per-book stream mirror is in scope")

    report["stream_mirror"] = {"planned": len(mirror_keys), "deleted": 0, "keys": list(mirror_keys)}
    report["shared_namespace"] = plan.as_dict()

    erased = 0
    if apply:
        if not unlink_confirmed:
            raise RuntimeError(
                "--apply requires --unlink-confirmed. The un-link is an APP act this tool cannot perform "
                "(see the reported steps), and it must land FIRST: erasing bytes that are still mounted in "
                "the feed replaces the content with 404s instead of removing it from discovery.")
        for key in mirror_keys:
            lister.delete_blob(key)
            mirror_deleted += 1
        for key in plan.delete_keys:
            lister.delete_blob(key)
            erased += 1
    report["stream_mirror"]["deleted"] = mirror_deleted
    report["erased"] = erased

    # C · the edge. Deleting the origin does not evict what the CDN already holds.
    # Only keys actually removed from the origin are purged. Purging a key that is still served would
    # evict a live object for nothing; the dry run prints its plan and touches no edge.
    purged_urls: list[str] = []
    if serve_base and apply:
        purged_urls = [purge_url(k, prefix=root_prefix, serve_base=serve_base)
                       for k in list(mirror_keys) + list(plan.delete_keys)]
    cdn: dict = {"urls": purged_urls, "purged": 0}
    if not serve_base:
        cdn["gap"] = "no --serve-base given, so the served URLs of the deleted keys are unknown"
    elif purge is None:
        cdn["gap"] = purge_gap or ("no Cloudflare credentials configured (--cf-zone / --cf-token-env), so "
                                   "the purge list was printed but not issued")
    elif purged_urls:
        cdn["purged"] = int(purge(purged_urls))
    report["cdn"] = cdn
    return report


def _cloudflare_purge(zone_id: str, token: str):
    """Bind `physical.publish.CloudflareZone.purge_files` over a live HTTP transport — the SAME client the
    publish path writes DNS with, so there is one Cloudflare surface and one place the token lives. Lazily
    imported: a unit test injects `purge=` and never needs `requests`."""
    import requests  # noqa: PLC0415 — live-only
    from physical.publish import CloudflareZone

    def api(method: str, path: str, payload):
        resp = requests.request(method, f"https://api.cloudflare.com/client/v4{path}",
                                headers={"Authorization": f"Bearer {token}",
                                         "Content-Type": "application/json"},
                                json=payload, timeout=30)
        resp.raise_for_status()
        return resp.json()

    return CloudflareZone(api, zone_id).purge_files


def main() -> int:
    ap = argparse.ArgumentParser(
        description="De-publish a book from the public plane (custodian) — dry-run by default.")
    ap.add_argument("--store-ref", required=True, help="the content bucket — gs://bucket[/prefix]")
    ap.add_argument("--book", required=True, help="the uuid of the book being de-published")
    ap.add_argument("--root", default=None,
                    help="the book's anchored public root kuri (what it published); without it only the "
                         "per-book stream mirror is in scope")
    ap.add_argument("--channel", action="append", type=int, default=None,
                    help="a channel to include when computing the live set (repeatable)")
    ap.add_argument("--all-channels", action="store_true",
                    help="compute the live set over every channel the chain knows")
    ap.add_argument("--session", default=None, help="limit the stream mirror to one session id")
    ap.add_argument("--rpc", action="append", default=None, help="RPC endpoint, repeatable")
    ap.add_argument("--grace-hours", type=float, default=48.0,
                    help="never erase a public object younger than this — it may be another book's "
                         "in-flight push (identical bytes dedup to one key); default 48h")
    ap.add_argument("--serve-base", default=None, help="the public serving base URL (e.g. https://cdn.mnembyte.net)")
    ap.add_argument("--cf-zone", default=None, help="Cloudflare zone id, to issue the edge purge")
    ap.add_argument("--cf-token-env", default="CLOUDFLARE_API_TOKEN",
                    help="env var holding the Cloudflare API token (never passed on the command line)")
    ap.add_argument("--unlink-confirmed", action="store_true",
                    help="assert the app-side un-link (feed mount + visibility) is already anchored")
    ap.add_argument("--apply", action="store_true", help="actually delete (default: plan only)")
    args = ap.parse_args()

    if not args.store_ref.startswith("gs://"):
        ap.error("--store-ref must be gs://bucket[/prefix] for a real run")
    if args.root and not args.channel and not args.all_channels:
        ap.error("computing the live set needs --channel N (repeatable) or --all-channels")

    bucket, _prefix = parse_store_ref(args.store_ref)
    lister = GcsBlobLister(bucket)
    store = public_store(args.store_ref)

    from content.replicate import tree_closure  # noqa: PLC0415
    from mnembook.client import connect  # noqa: PLC0415 — live-only (.[live] extra)
    book_client = connect(args.rpc or ["ws://127.0.0.1:9944"])
    channels = list(args.channel or [])
    if args.all_channels:
        channels = list(range(1, int(book_client.total_channels()) + 1))

    purge = None
    purge_gap = None
    token = os.environ.get(args.cf_token_env or "")
    if args.cf_zone and token:
        purge = _cloudflare_purge(args.cf_zone, token)
    elif args.cf_zone and not token:
        purge_gap = f"--cf-zone given but ${args.cf_token_env} is unset — no purge was issued"

    try:
        report = run(store_ref=args.store_ref, book_uuid=args.book, channels=channels, lister=lister,
                     book_client=book_client, store=store, tree_closure=tree_closure,
                     target_root=args.root, apply=args.apply, unlink_confirmed=args.unlink_confirmed,
                     grace=timedelta(hours=args.grace_hours), session_id=args.session,
                     serve_base=args.serve_base, purge=purge, purge_gap=purge_gap)
    except LiveSetIncomplete as exc:
        print(json.dumps({"error": "LiveSetIncomplete", "deleted": 0, "detail": str(exc)}, indent=2))
        return 2

    print(json.dumps(report, indent=2))
    print()
    print(render_member_answer(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())

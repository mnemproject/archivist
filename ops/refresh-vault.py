#!/usr/bin/env python3
"""Re-read the operator's whoami and restamp the vault cache — the READ-ONLY refresh.

The skill's first golden rule is "the whoami is truth; the vault is a stamped cache of it", and until this
script existed there was no supported way to re-read the truth. `ops/register-join.py` performed the FIRST
refresh and nothing performed the later ones, so an operator whose `join_project` had just been approved
still read `projects: []` out of their own vault and had to hand-write a fetch to see their new seat. The
documented workaround — re-run `register-join.py` — is a REGISTRATION: it re-enters the
`set_principal_channel` path and, on the VPC-internal RPC that is the normal operator posture, cannot read
the current channel and therefore SUBMITS. A refresh must never be able to do that.

READ-ONLY WITH RESPECT TO THE CHAIN, STRUCTURALLY. `no_chain_writes()` installs an import hook for the
whole body of `main()` that makes `mnembook.client` / `mnembook.relay_client` — the only two modules in
this repo that can submit an extrinsic — UNIMPORTABLE. There is no code path from here to a chain write,
not by intent but by construction: the modules that could do it cannot be loaded. (This script does hold
the operator's sr25519 key, because the gateway read is a SIGNED `/authorize-request`; signing a read
capability is not a chain act.)

WHAT IT WRITES (the vault only):
  `whoami.yobj` + `state/sync.json` (the anchor stamp), `identity.json`'s projections, `deployment.json`
  re-projected from the whoami's `deployment{}` block, and the `books/` + `projects/` stubs — all through
  `content.operator_vault.refresh`, which is the ONE writer of that cache. Nothing is re-implemented here:
  the merge policy is the model's (a value REPLACES, an ABSENT key PRESERVES, an explicit `null` REVOKES).

`--dry-run` reads the whoami and reports the same diff WITHOUT writing anything — the preview is computed
through `plan_deployment_projection`, the same pure merge the real write uses, so it cannot drift from it.

Usage:
  ops/refresh-vault.py --deployment <name> --identity <who> [--dry-run]
  ops/refresh-vault.py --deployment <name> --identity <who> --index https://index.<domain>
  # run with a venv that has substrate-interface, e.g. services/bootstrap/.venv/bin/python

Exit codes: 0 refreshed (or previewed), 2 a vault refusal, 3 the whoami is not available YET (a 404 — the
custodian's write has not projected; normal right after a join), 4 a refusal from the vault model.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import urllib.error
from datetime import datetime, timezone

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
for _s in ("content", "mnembook", "physical", "bootstrap", "index"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _s))
sys.path.insert(0, _OPS)

import _vault_cli as vcli                      # noqa: E402
from content import operator_vault as ov       # noqa: E402

#: Exit code for "the whoami is not projected yet" — a WAIT, not a failure of this command.
EXIT_NOT_YET = 3
#: Exit code for a model refusal (identity/deployment mismatch, an unsafe name in a whoami, …).
EXIT_REFUSED_MODEL = 4

#: The only modules in this repo that can submit an extrinsic. A refresh must not be able to import them.
CHAIN_WRITE_MODULES = ("mnembook.client", "mnembook.relay_client")


class ChainWriteAttempted(ImportError):
    """Raised when something under a refresh tries to import a chain-writing module. It is an `ImportError`
    on purpose: it fires at IMPORT, before any call could be composed, so the failure is "this code was
    reached", never "this extrinsic was sent"."""


class no_chain_writes:  # noqa: N801 — a context manager used as a statement, named like one
    """Make the chain-write modules unimportable for the duration of the block.

    This is what turns "this script must never submit an extrinsic" from a comment into a property. A
    `sys.meta_path` finder is consulted for every fresh import, so any path — a helper imported from a
    sibling ops script, a lazy import inside a library, a future edit here — that reaches for
    `mnembook.client` raises instead of connecting. Scoped to the block (never installed at import time)
    so importing this module inside a test session cannot break unrelated tests that legitimately load
    the chain client."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname in CHAIN_WRITE_MODULES:
            raise ChainWriteAttempted(
                f"{fullname} was imported under ops/refresh-vault.py — a refresh is READ-ONLY with respect "
                f"to the chain and must never submit an extrinsic. If a chain act is genuinely needed, it "
                f"belongs in a script the operator invokes deliberately, not in a cache refresh.")
        return None

    def __enter__(self):
        sys.meta_path.insert(0, self)
        return self

    def __exit__(self, *exc):
        try:
            sys.meta_path.remove(self)
        except ValueError:                      # someone else cleared it; nothing to undo
            pass
        return False


class WhoamiNotAvailable(Exception):
    """The whoami leaf could not be read because it is NOT THERE YET (a 404 / not projected). Distinct
    from every other read failure: it is the normal state in the window between a custodian's approval and
    their write landing on the index, and the operator's answer is "wait and re-run", not "something is
    broken"."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_register_join():
    """Import the sibling `ops/register-join.py` for the whoami READ path it already owns — `_read_leaf`
    (authorize-request → gateway → unseal), `_book_root`, and `vault_cache_whoami` (which wraps
    `ov.refresh` with the deployment-mismatch guard).

    Reused rather than copied: a second implementation of the whoami read would be a second set of rules
    about which root a cache is stamped at, which is precisely the divergence the one-writer discipline
    exists to prevent. Its chain imports are all function-local and live in `main()`, which is never called
    from here — and under `no_chain_writes()` they could not load anyway."""
    spec = importlib.util.spec_from_file_location("ops_register_join",
                                                  os.path.join(_OPS, "register-join.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def principal_book_key(ctx, book_uuid: "str | None") -> "bytes | None":
    """The identity's content key for its own principal book, out of the vault keyring. `None` when the
    ring has no entry — which is a real, sayable state (a seat whose key was delivered elsewhere), never
    a reason to read the sealed leaf raw."""
    if not book_uuid:
        return None
    ring = (ctx.keyring() or {}).get("keys") or {}
    hexed = ring.get(book_uuid)
    return bytes.fromhex(hexed) if hexed else None


def fetch_whoami(rj, *, index: str, media: str, book_uuid: str, channel, mnemonic: str,
                 content_key: bytes) -> tuple:
    """`(whoami_dict, root_kuri)` — ROOT FIRST, THEN THE LEAF, for the same reason `register-join.py` does
    it in that order: the stamp must name a root the cache is AT LEAST as new as. Reading the root
    afterwards would stamp a whoami re-filed in the window at the NEW root, and `is_fresh` would answer
    True over a cache that already missed a grant change. Pessimistic is the only direction a freshness
    stamp is allowed to be wrong in.

    A 404 / not-yet-projected leaf raises `WhoamiNotAvailable`, never a traceback."""
    root_kuri = rj._book_root(index, book_uuid)
    try:
        blob = rj._read_leaf(index, media, book_uuid, "/whoami.yobj", mnemonic,
                             content_key=content_key, channel=channel)
    except SystemExit as e:                     # `_read_leaf`'s "not projected on the index yet"
        raise WhoamiNotAvailable(str(e)) from e
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise WhoamiNotAvailable(f"the gateway has no /whoami.yobj for {book_uuid} yet (404)") from e
        raise
    return json.loads(blob), root_kuri


def whoami_books_and_projects(whoami: dict) -> tuple:
    """`(books, projects)` the whoami claims — the SAME coordinates `ov.refresh` syncs stubs from, so a
    dry run previews the set the real run would write."""
    books, projects = [], []
    pb = (whoami.get("principal_book") or {}).get("uuid")
    if pb:
        books.append(pb)
    for proj in whoami.get("projects") or []:
        pid = proj.get("project_id")
        if not pid:
            continue
        projects.append(pid)
        buuid = proj.get("book_uuid") or proj.get("uuid")
        if buuid:
            books.append(buuid)
    return books, projects


def endpoint_changes(prev: dict, planned: dict) -> dict:
    """`{key: (was, now)}` over `ov.ENDPOINT_KEYS` — every endpoint whose projected value differs from the
    file on disk. Driven off the model's exported key list so a new endpoint field starts being reported
    here the day it is added, instead of being silently dropped from every refresh report."""
    return {k: (prev.get(k), planned.get(k)) for k in ov.ENDPOINT_KEYS
            if prev.get(k) != planned.get(k)}


def report(*, dry_run: bool, added_books, removed_books, added_projects, removed_projects,
           changed_endpoints: dict, revoked, root_kuri, stale_stubs_note: bool = True) -> None:
    """Say what changed — and ALWAYS say `revoked`, including when it is empty.

    An endpoint the custodian retracted is the operator losing a route (on a private-RPC deployment
    `relay_url` is their ONLY chain-write path), and a retraction reported only when non-empty is a
    retraction the operator has no habit of looking for. Printing `revoked: none` every time is what makes
    the one time it says `relay_url` legible."""
    lead = "[dry-run] would refresh" if dry_run else "refreshed"
    print(f"  {lead} @ {root_kuri or 'unknown root — the cache reads STALE'}")
    for label, added, removed in (("projects", added_projects, removed_projects),
                                  ("books", added_books, removed_books)):
        if added:
            print(f"  + {label} gained: {', '.join(sorted(added))}")
        if removed:
            note = ("  (the stub STAYS in the vault — a refresh never deletes; the whoami simply no "
                    "longer lists it)" if stale_stubs_note else "")
            print(f"  - {label} no longer in the whoami: {', '.join(sorted(removed))}{note}")
        if not added and not removed:
            print(f"  · {label} unchanged")
    if changed_endpoints:
        for k, (was, now) in sorted(changed_endpoints.items()):
            print(f"  ~ endpoint {k}: {was!r} → {now!r}")
    else:
        print("  · endpoints unchanged")
    # ALWAYS, empty or not — see the docstring.
    print(f"  · revoked: {', '.join(revoked) if revoked else 'none'}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Re-read the whoami and restamp the operator vault cache (READ-ONLY on the chain).")
    ap.add_argument("--index", default=None,
                    help="index origin (default: the vault's deployment.json `index`)")
    ap.add_argument("--media", default=None,
                    help="media gateway origin (default: the vault's deployment.json `media`)")
    ap.add_argument("--dry-run", action="store_true",
                    help="read the whoami and report the diff; write NOTHING")
    vcli.add_vault_args(ap)
    args = ap.parse_args(argv)

    with no_chain_writes():
        return _run(args)


def _run(args) -> int:
    ctx = vcli.bind(args)                       # refuses (exit 2) rather than picking an identity
    print(vcli.describe(ctx), file=sys.stderr)

    eps = vcli.endpoints(ctx)
    index = vcli.fill(args.index, eps.get("index"))
    media = vcli.fill(args.media, eps.get("media"))
    if not (index and media):
        vcli.refuse(f"{ctx.deployment}/{ctx.identity} has no index/media endpoint in the vault "
                    f"(index={index!r} media={media!r}) — pass --index/--media, or register first "
                    f"(ops/register-join.py).")

    book_uuid, channel = ov.principal_book_coords(ctx)
    if not book_uuid:
        vcli.refuse(f"{ctx.deployment}/{ctx.identity} has no principal book recorded — there is no whoami "
                    f"to refresh. Register with ops/register-join.py first.")
    joink = ctx.join_keys() or {}
    mnemonic = joink.get("sr25519_mnemonic")
    if not mnemonic:
        vcli.refuse(f"{ctx.deployment}/{ctx.identity} has no keys/join-keys.json — the whoami read is a "
                    f"SIGNED authorize-request and needs this identity's own key.")
    key = principal_book_key(ctx, book_uuid)
    if key is None:
        vcli.refuse(f"the vault keyring for {ctx.deployment}/{ctx.identity} holds no content key for the "
                    f"principal book {book_uuid} — the whoami is SEALED and cannot be read without it. "
                    f"Collect it (ops/collect-keys.py) or ask the custodian for the key by `message`.")

    rj = load_register_join()
    try:
        whoami, root_kuri = fetch_whoami(rj, index=index, media=media, book_uuid=book_uuid,
                                         channel=channel, mnemonic=mnemonic, content_key=key)
    except WhoamiNotAvailable as e:
        print(f"  · the whoami is NOT AVAILABLE YET for {ctx.deployment}/{ctx.identity} ({e}).\n"
              f"    This is normal in the window between a custodian's approval and their write "
              f"projecting on the index — nothing was changed in the vault. Re-run in a minute; if it "
              f"persists, ask the custodian whether the write landed.", file=sys.stderr)
        return EXIT_NOT_YET

    before_books = set(ctx.books())
    before_projects = set(ctx.projects())
    after_books, after_projects = whoami_books_and_projects(whoami)
    now = _now_iso()

    if args.dry_run:
        # The preview is computed through the SAME pure merge the write uses (`plan_deployment_projection`),
        # so it can never describe a projection the real run would not perform.
        planned, revoked = ov.plan_deployment_projection(
            ov.read_deployment(ctx.root, ctx.deployment) or {}, ctx.deployment,
            dict(whoami.get("deployment") or {}), custodian=whoami.get("custodian"),
            derived_from=f"whoami@{root_kuri}" if root_kuri else "whoami@unknown-root", now=now)
        report(dry_run=True,
               added_books=set(after_books) - before_books, removed_books=before_books - set(after_books),
               added_projects=set(after_projects) - before_projects,
               removed_projects=before_projects - set(after_projects),
               changed_endpoints=endpoint_changes(ctx.deployment_json or {}, planned),
               revoked=revoked, root_kuri=root_kuri)
        print("  [dry-run] nothing was written — re-run without --dry-run to land it")
        return 0

    prev_dep = dict(ctx.deployment_json or {})
    try:
        # ONE WRITER: `vault_cache_whoami` → `ov.refresh`. It also carries the deployment-mismatch guard
        # (a whoami this operator legitimately holds on ANOTHER archive must not rewrite this one's
        # endpoints), which is exactly as load-bearing on a refresh as it is at registration.
        summary = rj.vault_cache_whoami(ctx, whoami, index=index, principal_book=book_uuid,
                                        principal_channel=channel, read_at_root=root_kuri, now=now)
    except ov.VaultError as e:
        print(f"  ✗ the whoami was NOT cached ({type(e).__name__}: {e}) — the vault is unchanged.\n"
              f"{rj._cache_remedy(e)}", file=sys.stderr)
        return EXIT_REFUSED_MODEL

    ctx.reload()
    ov.write_vault_md(ctx.root)
    ov.refresh_local_md(ctx.root)                  # LOCAL.md beside it (C11); never fails the act
    report(dry_run=False,
           added_books=set(summary.get("books") or []) - before_books,
           removed_books=before_books - set(summary.get("books") or []),
           added_projects=set(summary.get("projects") or []) - before_projects,
           removed_projects=before_projects - set(summary.get("projects") or []),
           changed_endpoints=endpoint_changes(prev_dep, ctx.deployment_json or {}),
           revoked=summary.get("revoked") or [], root_kuri=summary.get("principal_root"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

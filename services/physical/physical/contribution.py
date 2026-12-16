"""Lane 2 — a NON-actant contributes via a DELEGATED, actant-keyed ingress
(docs/mnem-application-runtime.md §4, the sanitization contract).

A true non-actant CANNOT touch the channel: `add_arikuri` (and the CAS) are actant-gated, so it can
neither push content nor file a PR directly. It contributes through an INGRESS — a service holding an
actant key — that SANITIZES the submission and STAGES it as arikuris ON THE CONTRIBUTOR'S BEHALF
(content saved to the remote; main is NOT flipped), then files a `pull_request` naming the contributor
as `requester`. The custodian merges.

The security boundary has TWO halves, and this module owns only ONE of them. Because the ingress's
actant key is a CAPABILITY AMPLIFIER, both are load-bearing:
  1. AUTHENTICATION — proving the submission came from `contributor` — is the CALLER'S job (the ingress
     verifies a signature / delegation token BEFORE calling in). This module does NOT do it; it only
     enforces that a request is filed in the authenticated caller's OWN name (`stage_contribution`
     requires `contributor == by`, the authenticated principal — mirroring `requests.ingest_filer`),
     so the amplifier can't attribute a contribution to someone else.
  2. SANITIZATION — `sanitize_items` — is what THIS module guarantees: the ingress stages only content
     it will stand behind (path/size here; a production ingress also schema-validates + re-checks the
     x:enum walls at decision time). A wire-up author must supply (1); it is NOT implied by (2).

This is the chain-enforced "protected main": operators are NOT actants; the ingress is the only writer,
and it writes only what it authenticated + sanitized. (Contrast lane 1: an ACTANT contributor pushes
its own arikuris then PRs — `docs/mnem-application-runtime.md` §3.)
"""
from __future__ import annotations

from typing import Any

MAX_ITEM_BYTES = 1 << 20   # 1 MiB — a sanitization cap; a production ingress tunes it per book/kind


def sanitize_items(items: Any, *, prefix: str = "/contrib/") -> list:
    """The boundary's SANITIZE step — reject anything the ingress won't stand behind with its actant
    key. Minimal here (path under `prefix`, non-empty, bounded). A production ingress ALSO
    schema-validates each yObj, re-checks the caller's entitlement, and re-checks closed vocabularies
    at decision time (the x:enum wall) — see the §4 contract. Returns the cleaned items."""
    clean = []
    for it in items:
        path, data = it.get("path"), it.get("data")
        if not isinstance(path, str) or not path.startswith(prefix):
            raise ValueError(f"sanitize: path must start with {prefix!r}, got {path!r}")
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError(f"sanitize: {path!r} has empty/invalid data")
        if len(data) > MAX_ITEM_BYTES:
            raise ValueError(f"sanitize: {path!r} exceeds {MAX_ITEM_BYTES} bytes")
        clean.append({"path": path, "data": bytes(data)})
    return clean


def stage_contribution(stack: Any, channel_id: int, target_book: str, request_book: Any, *,
                       contributor: str, items: Any, ingress_signer: Any, key: bytes,
                       created_at: str, by: str, prefix: str = "/contrib/") -> tuple:
    """Stage a non-actant's contribution + file its `pull_request` — the delegated-auth path. The
    INGRESS (holding `ingress_signer`, an actant) sanitizes, stages the content as arikuris on a fork
    of live main (main is NOT flipped — no CAS), and files the PR naming `contributor` as requester.
    Returns `(pr_path, proposed_root, staged_paths)`. The custodian merges later (the pull_request flow).

    AUTHENTICATION is the CALLER'S job — this function does NOT verify a signature; it enforces that the
    PR is filed in the authenticated caller's OWN name: `contributor` MUST equal `by` (the principal the
    ingress already authenticated), mirroring `requests.ingest_filer`. The ingress's actant key is a
    capability amplifier, so without this check a caller could stage a contribution as SOMEONE ELSE.
    What this function itself guarantees is SANITIZATION (`sanitize_items`) — the content the ingress
    stands behind with its actant key.

    NOTE: a production ingress stages on a THROWAWAY fork; here it files onto the stack's book (the chain
    root is untouched, so no lasting effect — the merger reloads live main before grafting)."""
    from physical.requests import build_request

    if contributor != by:                                    # (0) AUTHZ — file only in one's own name
        raise ValueError(f"contributor {contributor!r} is not the authenticated address {by!r} — "
                         f"a contribution is filed in one's own name")
    clean = sanitize_items(items, prefix=prefix)             # (1) SANITIZE — the content wall
    book = stack._book(target_book, channel_id)
    current = stack.mnembook.channel_custodian_metadata(channel_id)
    if current and current != book.root_kuri:
        book.load(current)                                   # stage onto a fork of LIVE main
    for it in clean:                                          # (2) STAGE — ingress (actant) files → add_arikuri
        book.file(it["path"], it["data"], key=key, signer=ingress_signer)
    proposed = book.root_kuri
    stack.mnembook.add_arikuri(proposed, channel_id, signer=ingress_signer)   # save the proposed root
    paths = [it["path"] for it in clean]
    pr = build_request("pull_request", target_book, contributor, created_at=created_at,   # (3) FILE the PR
                       params={"to_root_kuri": proposed, "paths": paths,
                               "lane": "non-actant-ingress", "staged_by": str(ingress_signer)})
    _kuri, path = request_book.file_request(pr, signer=ingress_signer, committed_at=created_at)
    return path, proposed, paths

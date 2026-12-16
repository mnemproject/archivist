"""PROMOTION — testnet → mainnet, the transition that SEALS a deploy (docs/mnem-application-runtime.md §7).

The app iterates on testnet (ephemeral subdomain, decommissionable, its own testnet data book). Promotion is
the deliberate act of standing it up on mainnet: the SAME code, a PERMANENT host, and its OWN mainnet data
book. Per the design, **setting the domain is what seals the deploy** — a mainnet host binding is permanent
(the mnem-domains mainnet-freeze / the `retire_domain` permanence gate), so promotion cannot happen without
naming that host, and once named it is not casually retired.

`promote_to_mainnet` produces the promoted `app_runtime` config as ONE reviewable transition and enforces the
promotion-specific guards on top of `build_app_runtime`'s three structural invariants:

  • a host is REQUIRED (setting the domain is the seal);
  • trusted_publishers must be non-empty (a running env's supply-chain gate — invariant 2, enforced because we
    set mainnet `status="running"`);
  • DATA ISOLATION — the mainnet data book(s) must not overlap the testnet data book(s): mainnet only ever
    writes the mainnet book (dev/prod isolation is the whole point of two environments);
  • mainnet is permanent (invariant 3, set here).

It re-runs `build_app_runtime`, so all three structural invariants are re-checked on the promoted config — a
promotion can never produce a config the builder would reject. The actual DNS freeze + Cloud Run deploy are
the custodian's infra acts (arann / mnem-domains); this owns the config transition they act on."""
from __future__ import annotations

from typing import Optional

from .app_runtime import build_app_runtime, environment


def promote_to_mainnet(app_runtime: dict, *, host: str, data_books: list,
                       endpoint: Optional[dict] = None, ingress: str = "public",
                       cloudrun_ref: Optional[str] = None) -> dict:
    """Return a NEW `app_runtime` with its `mainnet` environment filled in + set `running` on a PERMANENT
    `host` — the promotion transition. `data_books` are the mainnet books the runtime will write; they MUST
    NOT overlap the testnet data books (data isolation). Preserves the shared identity/code + the testnet env
    unchanged. Raises ValueError on a missing host, empty trusted_publishers, or a testnet/mainnet data
    overlap; re-runs `build_app_runtime` so the structural invariants are re-checked.

    WHO CALLS THIS. Nothing in this repo does, and that is not an oversight to be tidied away. Promotion is
    a DELIBERATE lifecycle act — it freezes a mainnet host forever (`mnem-domains`: a mainnet mapping is
    immutable, so renaming one is a new mapping, never a change) — so it is invoked by an operator, per
    `skills/mnem-arann/SKILL.md` §"promote to mainnet", not by any automatic path. This function is the pure
    transition + the invariant wall that act has to pass through; it is intentionally not wired to a
    trigger. What WOULD wire it is a `promote` request kind fulfilled by a custodian tool (the shape the
    other governance acts already use in `physical.requests` + `custodian_toolbox.tools`), which would give
    promotion an audit trail and a human gate instead of a hand-run call. Until that exists, do not delete
    this as unreachable: the mainnet tier it produces is enforced throughout, and this is the only code that
    checks the promotion's preconditions."""
    if not host:
        raise ValueError("promotion needs a mainnet host — setting the domain is what seals the deploy")
    if not app_runtime.get("trusted_publishers"):
        raise ValueError("cannot promote to a running mainnet without trusted_publishers — a running env "
                         "requires the supply-chain allow-list (docs §7)")
    mainnet_books = [d for d in (data_books or []) if d and d.get("book_uuid")]
    if not mainnet_books:
        raise ValueError("promotion needs at least one mainnet data_book (its own, isolated from testnet)")
    # DATA ISOLATION — mainnet must not write a testnet book (dev/prod isolation is the point of two envs)
    testnet_uuids = {d.get("book_uuid") for d in environment(app_runtime, "testnet").get("data_books", [])} \
        if "testnet" in app_runtime.get("environments", {}) else set()
    overlap = testnet_uuids & {d["book_uuid"] for d in mainnet_books}
    if overlap:
        raise ValueError(f"mainnet data_books overlap testnet's ({sorted(overlap)}) — mainnet only ever writes "
                         "the mainnet book (dev/prod data isolation)")

    envs = dict(app_runtime.get("environments", {}))     # keep testnet (and anything else) unchanged
    mainnet_spec: dict = {"host": host, "data_books": mainnet_books, "ingress": ingress,
                          "status": "running", "permanent": True}
    if endpoint is not None:
        mainnet_spec["endpoint"] = endpoint
    if cloudrun_ref is not None:
        mainnet_spec["cloudrun_ref"] = cloudrun_ref
    envs["mainnet"] = mainnet_spec

    # re-build from the source config so ALL structural invariants (code∉data, running⇒publishers, mainnet
    # permanent) are re-validated on the promoted result — promotion can't create a config the builder rejects.
    return build_app_runtime(
        app_runtime["app_id"], app_runtime["runtime_address"], app_runtime["code_book"],
        environments=envs, owner=app_runtime.get("owner"),
        trusted_publishers=app_runtime.get("trusted_publishers"),
        runtime_version=app_runtime.get("runtime_version"),
        data_book_version=app_runtime.get("data_book_version"),
        secrets_ref=app_runtime.get("secrets_ref"), name=app_runtime.get("name"),
        label=app_runtime.get("label"), description=app_runtime.get("description"))

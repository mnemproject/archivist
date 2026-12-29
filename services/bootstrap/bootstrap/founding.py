"""Two-level founding — stand up a deployment's SUDO + CUSTODIAN authorities (channels 1–4, or 1–6 with namespaces).

Design: `docs/two-level-authority-and-per-book-keys.md` (P0b). Founding is no longer "one operator, one
inventory book"; it splits the root of trust into two authorities, each self-founding its own inventory +
request book via the single `Stack.provision_principal` primitive. On a chain WITHOUT namespaces (pre-108) the
layout is the original four channels:

  ch1  sudo inventory          (sudo signs)      — the base infra + sudo keys; sudo also stands up the
                                                   starting validator/node setup and records it here
  ch2  sudo REQUEST book       (sudo signs)      — custodians are its actants; sudo's loop fulfils
                                                   whitelist / revoke / grant_balance
  ch3  custodian inventory     (custodian signs) — the custodian's keys + the per-book key registry
  ch4  custodian REQUEST book  (custodian signs) — its actants/listeners are the writers; the custodian's
                                                   loop fulfils create_book / grant_balance

The custodian is seated as an ACTANT in sudo's ch2 (sudo signs that one add) so it can file requests UP to
sudo. Each of the four authority books (and, with namespaces, each namespace's own book) gets its OWN generated
content key (the per-book-key model), registered as an
`encryption_key` credential (a custody POINTER, never the bytes) in the OWNING authority's inventory.

Who signs is forced by the pallet, not policy: sudo signs its Root gates + funding + its own channels; the
custodian signs its own channels; sudo signs the single seating add. Nothing is auto-signed beyond the passed
signers — every extrinsic is a signed act the operator decided to make.

**Cloud-authoritative:** build the stack in `mode="cloud"` to found on the GCS-authoritative store (the index
mints signed URLs, the media server 302-redirects; the store never sees plaintext). Founding itself is
mode-agnostic — it only calls `stack` methods — so this function works in either mode; the ceremony chooses.

THE SYSTEM NAMESPACES (NS6, Q-A1). On a chain that carries namespaces (runtime 108), the custodian makes
`/system` and `/directory` FIRST — before any book of its own — and its inventory and request book are created
UNDER `/system`; `/directory` waits for each person's principal book and the people directory. The layout then is

  ch1  sudo inventory          (root — sudo's books sit above every namespace the custodian holds)
  ch2  sudo REQUEST book       (root)
  ch3  /system                 (custodian signs; a namespace channel with its own book, no seats)
  ch4  /directory              (custodian signs; the same)
  ch5  custodian inventory     (under /system)
  ch6  custodian REQUEST book  (under /system)

and the custodian's ledger (ch5) records both namespaces (`namespace_registration` + their books' registrations,
stamped `origin_request = founding:namespace:<path>`, so N2's migration never adopts or retires them). Each
namespace book's key is registered for custody like the other four. On a chain WITHOUT namespaces nothing of this
is made: the four books are founded as before and the custodian's two are recorded PENDING `/system`
(`result["placement"]`), for NS5's sweep.

Seeding each inventory with the deployment's real infrastructure facts (for sudo: the validator/node it runs)
is the caller's next step — open the returned inventory book and file the records (e.g. via
`ops/bootstrap_inventory.py`), exactly as `provision_principal` defers seeding. This keeps founding a clean
provision + key-registration skeleton, decoupled from the spec schema.
"""
from __future__ import annotations

from typing import Any

#: What founding stamps on the two namespaces it makes (`origin_request`): neither N2's key (`n2:namespace:<path>`),
#: which its resume and rollback look up, nor a request uuid.
FOUNDING_NAMESPACE_ORIGIN = "founding:namespace:"
#: The namespaces founding makes, in order, with their human names.
FOUNDING_NAMESPACES = (("/system", "System"), ("/directory", "Directory"))


def _supports_namespaces(stack: Any) -> bool:
    """Does the chain carry namespaces? An answer that cannot be had is NO here: the custodian's books are then
    founded at the root and recorded PENDING — the side that never claims a placement it did not make."""
    fn = getattr(stack.mnembook, "supports_namespaces", None)
    try:
        return bool(fn()) if fn is not None else False
    except Exception:  # noqa: BLE001 — unknown support is not support
        return False


def _make_namespace(stack: Any, path: str, *, custodian: str, signer: Any) -> dict:
    """The CHAIN half of one founding namespace: a channel with its own book (uuid bound, a fresh key minted and
    persisted), marked a namespace. Made with NO seats at all, not even the triage listener — under runtime 108 a
    namespace's actants govern, and its listeners are members, of everything placed beneath it (the same rule as
    the `create_namespace` tool). Recorded in the ledger once the ledger exists (`_record_namespace`)."""
    from content.book_id import book_uuid as _book_uuid

    client = stack.mnembook
    if hasattr(stack, "require_escrow"):
        stack.require_escrow("found_namespace")     # K2 D3 — before the channel exists, not after
    cid = client.create_channel(custodian, signer=signer)
    bk = _book_uuid(client.genesis_hash(), cid)
    client.set_book_uuid(cid, bk, signer=signer)
    stack.mint_book_key(bk)
    client.mark_namespace(cid, True, signer=signer)
    return {"path": path, "channel_id": cid, "book_uuid": bk}


class _NoLedgerYet:
    """The custodian's ledger at founding, before its book exists: it holds no namespace. Resolving `/system`
    against it on a chain without namespaces answers "pending" without reading some other book as the ledger."""

    def list_namespace_registrations(self) -> list:
        return []


def _record_namespace(inv: Any, ns: dict, *, display: str, signer: Any, committed_at: str) -> None:
    """The LEDGER half: the namespace book's registration (the system project, purpose and role `namespace`, as
    `create_namespace` files it) and the `namespace_registration` itself, in the custodian's own inventory."""
    from physical.app_registry import build_book_registration, build_namespace_registration

    origin = FOUNDING_NAMESPACE_ORIGIN + ns["path"]
    inv.ensure_book_registration_type(signer=signer, committed_at=committed_at)
    inv.file_book_registration(build_book_registration(
        ns["book_uuid"], ns["channel_id"], "arann", purpose="namespace", origin_request=origin, role="namespace",
        description=f"the namespace book of {ns['path']} (ch{ns['channel_id']})"),
        signer=signer, committed_at=committed_at)
    inv.ensure_namespace_registration_type(signer=signer, committed_at=committed_at)
    inv.file_namespace_registration(build_namespace_registration(
        ns["channel_id"], ns["book_uuid"], ns["path"], origin_request=origin, created_at=committed_at,
        display=display), signer=signer, committed_at=committed_at)


def _check_founding_stack(stack: Any, what: str) -> None:
    """The two guards every founding runs before any extrinsic (the reasons are in `found_deployment`)."""
    if getattr(stack, "triage_agent", None) is not None:
        raise ValueError(
            f"{what}: stack.triage_agent must be None during founding — it would grant the analysis "
            "agent READ on the sudo/custodian governance books. Mint + set the triage agent AFTER "
            "founding (it reads content/conversation books, never the authority books).")
    if not getattr(stack, "keyring_paths", None):
        raise ValueError(
            f"{what}: stack.keyring_paths is empty — the keys this founding mints would live "
            "in memory only and be lost on exit. Build the stack with build_stack(..., keyring_paths="
            "[<workspace keyring>, <off-system backup>], vault_id=(<who>, <deployment>)) so mint_book_key "
            "auto-persists each mint, then record the returned keyring_locations in the founding record "
            "(founding.json).")


#: The chain's own two books (`chain_books=True`): {what: (name in /system, purpose)}.
CHAIN_BOOKS = {"code": ("chain-code", "the source this chain's node and runtime are built from"),
               "data": ("chain-data", "this chain's manifest, its runtimes and the record of every upgrade")}


def found_single_authority(stack: Any, *, custodian: str, signer: Any, committed_at: str,
                           chain_books: bool = False) -> dict:
    """Found a deployment whose custodian IS its chain's sudo: the shape a hosted tenant has (one key, in the cloud
    toolbox's Secret Manager). There is no separate sudo tier, so no sudo books: the custodian's two are the only
    authority books, with /system and /directory made first where the chain has namespaces:

      ch1 /system   ch2 /directory   ch3 custodian inventory   ch4 custodian REQUEST book     (runtime 108 and later)
      ch1 custodian inventory   ch2 custodian REQUEST book, both PENDING /system              (no namespaces)

    The low-privilege runtime key is seated by `seat_runtime`, AFTER the caller has saved this founding's record: a
    founding is provision-ONCE, so nothing that can be done again belongs in here.

    `chain_books` (a chain with namespaces only) also makes the chain's own CODE and DATA books in /system, so that an
    upgrade has somewhere to file its source, runtime and record before it is signed, and their keys are escrowed,
    backed up and kept with the founding's others. Returned as `chain_books`: {"code"|"data": {channel_id, book_uuid}}.

    Returns `found_deployment`'s shape without the sudo entries. The same guards apply."""
    from physical.system_namespaces import SYSTEM_NAMESPACE

    _check_founding_stack(stack, "found_single_authority")
    if stack.mnembook.principal_channel_of(custodian):
        raise ValueError(f"found_single_authority: {custodian!r} already has an inventory channel; founding runs once")
    namespaces: list = []
    if _supports_namespaces(stack):
        stack.provision_agent(custodian, sudo_signer=signer)
        namespaces = [dict(_make_namespace(stack, path, custodian=custodian, signer=signer), display=display)
                      for path, display in FOUNDING_NAMESPACES]
    system_ch = namespaces[0]["channel_id"] if namespaces else None
    r = stack.provision_principal(
        custodian, governs=True, role="custodian", committed_at=committed_at, sudo_signer=signer, addr_signer=signer,
        fund_amount=0, namespace=SYSTEM_NAMESPACE, namespace_channel=system_ch,
        ledger=None if system_ch is not None else _NoLedgerYet())
    inv = stack.conversation_book(r["inv_book_uuid"], r["inv_cid"])
    for ns in namespaces:
        _record_namespace(inv, ns, display=ns["display"], signer=signer, committed_at=committed_at)
    own: dict = {}
    for what, (name, purpose) in (CHAIN_BOOKS.items() if chain_books and system_ch is not None else ()):
        cid, book, _key = stack.provision_book(custodian, signer=signer, committed_at=committed_at, purpose=purpose,
                                               namespace=SYSTEM_NAMESPACE, namespace_channel=system_ch)
        stack.register_book(book, cid, None, signer=signer, committed_at=committed_at, purpose=purpose, inventory=inv,
                            namespace_channel=system_ch, name=name)
        own[what] = {"channel_id": cid, "book_uuid": book}
    pending = []
    for book_uuid in (r["inv_book_uuid"], r["req_book_uuid"], *(ns["book_uuid"] for ns in namespaces),
                      *(b["book_uuid"] for b in own.values())):
        stack.register_encryption_key(book_uuid, inventory=inv, signer=signer, committed_at=committed_at)
        pending.append({"authority": "custodian", "book_uuid": book_uuid, "credential_name": f"enckey-{book_uuid}"})
    return {"custodian": r, "custodian_inventory": inv, "chain_books": own,
            "namespaces": [{k: ns[k] for k in ("path", "channel_id", "book_uuid")} for ns in namespaces],
            "placement": {"custodian": r.get("placement")},
            "pending_key_backups": pending, "keyring_locations": list(stack.keyring_paths)}


def seat_runtime(client: Any, runtime: str, *, channels: tuple, signer: Any, fund_amount: int = 0) -> dict:
    """Make the low-privilege address the session, request processor and watcher sign with usable, and seat it as an
    ACTANT on `channels` (the two authority books), exactly as a tenant's is: never in the custodian set, so it can
    make no channel, and never a signer of sudo. Idempotent: each step is skipped when it holds. The scribe set comes
    before a seat (the pallet's known-nodes gate); the fund pays the fees of its own writes."""
    if runtime == getattr(signer, "ss58_address", signer):
        raise ValueError("seat_runtime: the runtime key must not be the custodian's own")
    did: dict = {"scribe": False, "funded": False, "seated": []}
    if not client.is_node_in_scribe_set(runtime):
        client.force_add_scribe(runtime, signer=signer)
        did["scribe"] = True
    if fund_amount and client.free_balance(runtime) < fund_amount:
        client.transfer(runtime, fund_amount, signer=signer)
        did["funded"] = True
    for cid in channels:
        if runtime not in client.channel_actants(cid):
            client.add_actant(cid, runtime, signer=signer)
            did["seated"].append(cid)
    return did


def found_deployment(stack: Any, *, sudo: str, custodian: str, sudo_signer: Any, custodian_signer: Any,
                     committed_at: str, sudo_fund: int = 0, custodian_fund: int = 0) -> dict:
    """Found a two-level deployment on `stack`'s chain. Provisions both authorities (2× `provision_principal`),
    seats the custodian in sudo's request book, and registers each book's per-book key in its owning authority's
    inventory: four on a chain without namespaces, six with them (+ the `/system` and `/directory` books, made
    first — see the module docstring for both layouts). Returns::

        {"sudo":      {<provision_principal result>},   # inv_cid/req_cid/*_book_uuid/*_key + provisioned
         "custodian": {<provision_principal result>},
         "sudo_inventory":      <PrincipalBook for ch1>,   # opened, keyed — seed the infra records into these
         "custodian_inventory": <PrincipalBook for ch3, or ch5 under /system>,
         "namespaces": [{path, channel_id, book_uuid}, …],  # /system + /directory, or [] without namespaces
         "placement": {"sudo": …, "custodian": …},          # per book: placed / pending / root
         "pending_key_backups": [{authority, book_uuid, credential_name}, …],  # the 4 (or 6) keys awaiting backup
         "keyring_locations":   [<path>, …]}   # where the minted keys were persisted — RECORD these in the
                                               # founding record (founding.json) so a later session can find them

    The per-book keys are registered WITHOUT a custody location, so they land PENDING backup: they EXIST
    but the operator has not confirmed WHERE they're backed up. `pending_key_backups` drives the creation-time
    BACKUP GATE — back the keyring up off-system, then `register_encryption_key(book_uuid, sealed_on/stored_on=…)`
    for each to confirm — which the operator skill treats as a release-blocker before founding is "done".

    `sudo`/`custodian` are ss58 addresses; `sudo_signer`/`custodian_signer` their keypairs. `sudo_signer` also
    funds (it is the endowment source) — sudo is kept off-cloud, so this is invoked where the sudo key lives.
    Idempotency: `provision_principal` is provision-ONCE (raises if an address is already provisioned), so a
    re-run of a partially-founded deployment fails loudly rather than orphaning a seeded inventory.

    Guard: `stack.triage_agent` MUST be unset during founding. `create_book` auto-grants the triage agent a
    listener seat on every book it creates, so a pre-set triage agent would silently get READ on the SUDO and
    CUSTODIAN governance books (keys registry + governance requests — not operator content). The triage agent
    is minted AFTER founding (operator skill Workflow 1 step 6) and only ever reads content/conversation books."""
    # KEY-PERSISTENCE GUARD (P1, docs/session-identity-and-agent-ecosystem.md G3): founding mints four (six with
    # namespaces) per-book keys, and a stack without `keyring_paths` holds them IN MEMORY ONLY — the exact shape of the
    # mummai founding incident (keys hand-saved to a generic Desktop file, location recorded nowhere). Refuse
    # up front, before any extrinsic: build the stack with `keyring_paths=[<workspace>, <backup>]` (and/or
    # `vault_id=(who, deployment)` — build_stack appends the vault path) so every mint auto-persists.
    # Path NAMES are validated by build_stack itself (require_locatable_name, fail-fast) — a stack that
    # reaches this guard cannot be carrying a generic-named path that would die mid-founding.
    _check_founding_stack(stack, "found_deployment")
    from physical.system_namespaces import ROOT, SYSTEM_NAMESPACE

    # sudo's books sit at the ROOT by design: sudo is above every namespace the custodian holds
    sudo_r = stack.provision_principal(
        sudo, governs=True, role="sudo", committed_at=committed_at,
        sudo_signer=sudo_signer, addr_signer=sudo_signer, fund_amount=sudo_fund, namespace=ROOT)
    # THE SYSTEM NAMESPACES FIRST (NS6): the custodian must exist as a node to make a channel, so it is provisioned
    # (funded + scribe + custodian set) before it makes /system and /directory. Funded HERE, once: the fees for
    # those two channels leave its balance below `custodian_fund`, so letting provision_principal fund again
    # (it tops up whenever the balance is below the amount) would move the endowment a second time. Its own
    # provision_agent then only re-asserts the two sets (idempotent).
    namespaces: list = []
    custodian_principal_fund = custodian_fund
    if _supports_namespaces(stack):
        stack.provision_agent(custodian, sudo_signer=sudo_signer, fund_amount=custodian_fund)
        custodian_principal_fund = 0
        namespaces = [dict(_make_namespace(stack, path, custodian=custodian, signer=custodian_signer),
                           display=display) for path, display in FOUNDING_NAMESPACES]
    system_ch = namespaces[0]["channel_id"] if namespaces else None
    # The custodian's books in /system — created UNDER it in one act. Without namespaces the namespace path alone
    # is passed: it resolves to nothing on this chain, so both books are founded at the root and recorded PENDING.
    custodian_r = stack.provision_principal(
        custodian, governs=True, role="custodian", committed_at=committed_at,
        sudo_signer=sudo_signer, addr_signer=custodian_signer, fund_amount=custodian_principal_fund,
        governor_req_cid=sudo_r["req_cid"], governor_signer=sudo_signer,
        namespace=SYSTEM_NAMESPACE, namespace_channel=system_ch,
        ledger=None if system_ch is not None else _NoLedgerYet())

    # register each book's per-book key in its OWNING authority's inventory (custody pointer, never the bytes).
    # These are registered WITHOUT a location, so they are PENDING backup (see register_encryption_key /
    # key_custody_alerts): the keys EXIST but the operator has not yet confirmed WHERE they're backed up.
    # `pending_key_backups` enumerates them so the caller/skill can drive the creation-time BACKUP GATE — back
    # the keyring up off-system, then re-register each with a location — before treating founding as complete.
    pending_key_backups = []
    sudo_inv = stack.conversation_book(sudo_r["inv_book_uuid"], sudo_r["inv_cid"])
    for book_uuid in (sudo_r["inv_book_uuid"], sudo_r["req_book_uuid"]):
        stack.register_encryption_key(book_uuid, inventory=sudo_inv, signer=sudo_signer,
                                      committed_at=committed_at)
        pending_key_backups.append({"authority": "sudo", "book_uuid": book_uuid,
                                    "credential_name": f"enckey-{book_uuid}"})
    custodian_inv = stack.conversation_book(custodian_r["inv_book_uuid"], custodian_r["inv_cid"])
    # the namespaces into the custodian's ledger, now that it exists (its book is under /system already)
    for ns in namespaces:
        _record_namespace(custodian_inv, ns, display=ns["display"], signer=custodian_signer,
                          committed_at=committed_at)
    for book_uuid in (custodian_r["inv_book_uuid"], custodian_r["req_book_uuid"],
                      *(ns["book_uuid"] for ns in namespaces)):
        stack.register_encryption_key(book_uuid, inventory=custodian_inv, signer=custodian_signer,
                                      committed_at=committed_at)
        pending_key_backups.append({"authority": "custodian", "book_uuid": book_uuid,
                                    "credential_name": f"enckey-{book_uuid}"})

    return {"sudo": sudo_r, "custodian": custodian_r,
            "sudo_inventory": sudo_inv, "custodian_inventory": custodian_inv,
            # NS6: the system namespaces founding made (empty on a chain without them), and where each authority's
            # books went — placed, PENDING (no namespaces on this chain), or the root (sudo's, by design)
            "namespaces": [{k: ns[k] for k in ("path", "channel_id", "book_uuid")} for ns in namespaces],
            "placement": {"sudo": sudo_r.get("placement"), "custodian": custodian_r.get("placement")},
            "pending_key_backups": pending_key_backups,
            # where the minted keys were auto-persisted (mint_book_key writes every path per mint). The
            # founding ceremony records these in founding.json — "the system doesn't know where its secret
            # is" is the incident class this plan closes; a location that isn't recorded doesn't exist.
            "keyring_locations": list(stack.keyring_paths)}

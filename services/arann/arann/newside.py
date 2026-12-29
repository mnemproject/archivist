"""The new side of a move, on this machine: its founding record and its keys (A8.5a,
docs/arann-move-build-plan.md §2, §3.5).

THE RECORD. The archive's founding record holds PUBLIC facts only — the genesis, the sudo and custodian
addresses, the custodian's principal and request books (channel and UUID). It travels with the side file
(`side.read_founding`) and is ADOPTED here: the same facts, with this machine's own places (the local
node's RPC, the local bucket, the keyring path in this deployment's keys folder), and `moved_from` naming
where it came from. Nothing about the books changes, so every `bookUUID` and permalink stays the same; the
deployment keeps the archive's own name (the plan's preflight insists).

THE WORDS. The person types their recovery words once (`arann move`, at a hidden prompt). They must be this
archive's: their `//sudo` is the chain's sudo and the record's, and the custodian child phrase derived
from them is the record's custodian. Anything else is refused before anything is written.

REKEY, from the words alone:
  1. the new node's keystore: validator node n's own keys (`joinnode.write_keystore`, which refuses node 1
     and any node already in the validator set);
  2. the book keyring: every book key opened from its escrow on chain (`ops/recovery-drill.py` with
     `--write-keyring`, written only when EVERY channel opens). The drill reads the escrow from the
     content store, so this runs after the content has been copied here. Run again (on a resume, and at
     the switch-over) it REFRESHES the keyring: a fresh one is opened from the escrow, must hold every key
     the current one holds with the same value, and then replaces it — so a book made on the old side
     during the move is in the new side's keyring;
  3. the vault seat: the custodian's child phrase in the key vault and the operator vault, as `arann found`
     writes it (`found.finish_vault`) but in MERGE mode — a vault already holding this deployment (a
     restored vault, a person already joined) keeps its keyring entries, keeps its active identity, and
     its endpoints are left for the switch-over; the keyring also gets its key-vault home, as founding
     gives it; and the watcher's watchlist.
Each part is skipped or refreshed when it is already done (resumable). The words are never written by arann; the
custodian's CHILD phrase goes into the vaults exactly as founding puts it there (it is how the processor
signs), and a copied vault therefore exposes the custodian, never the root words or sudo.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
from typing import Callable, Optional

from . import found as fnd
from . import joinnode

Say = Callable[[str], None]
RECORD_FIELDS = ("genesis", "committed_at", "sudo_addr", "custodian_addr")


class NewSideError(RuntimeError):
    """The new side cannot take this step; the message says why."""


def adopt_record(*, data: Path, deployment: str, old: dict, genesis: str, rpc_ws: str, moved_from: str) -> dict:
    """Write this deployment's founding record from the old side's public one. Safe to run again with the
    same archive; a record of ANOTHER archive here is refused. Each book's UUID must be the one its channel
    has on this chain (`uuid5(genesis:channel)`), so a stale or edited record cannot point the services at
    other books."""
    from content.book_id import book_uuid
    if old.get("authority", "split") != "split":
        raise NewSideError("this archive's custodian is also its chain's sudo (a cloud archive made with one key); "
                           "moving one is not built yet. Its record was not taken over")
    if old.get("genesis") != genesis:
        raise NewSideError(f"the founding record is of chain {old.get('genesis')}, not this chain ({genesis})")
    places = fnd.Places(Path(data))
    raw_books = old.get("books") if isinstance(old.get("books"), dict) else {}
    books = {}
    for who in ("sudo", "custodian"):
        src = raw_books.get(who) if isinstance(raw_books.get(who), dict) else {}
        books[who] = {k: src.get(k) for k in ("inv_cid", "inv_book_uuid", "req_cid", "req_book_uuid")}
    if any(v in (None, "") for v in books["custodian"].values()):
        raise NewSideError("the founding record names no custodian principal and request books")
    for who, b in books.items():
        for cid, uid in (("inv_cid", "inv_book_uuid"), ("req_cid", "req_book_uuid")):
            if b[cid] in (None, ""):
                continue
            try:
                ok = book_uuid(genesis, int(b[cid])) == b[uid]
            except (TypeError, ValueError):
                ok = False
            if not ok:
                raise NewSideError(f"the founding record's {who} book on channel {b[cid]} is not that channel's "
                                   f"book on this chain")
    current = places.record()
    if current:
        same = all(current.get(k) == old.get(k) for k in RECORD_FIELDS) and current.get("books") == books
        if not same:
            raise NewSideError(f"{deployment} already holds the founding record of another archive")
        # the born-native marker travels with the record: without it the move opens the escrow with the account words
        # (which never open a v2 home grant) and a seat would be written with no PQ words. A record adopted before this
        # was carried is upgraded in place (every other field matches); two different markers are two archives.
        old_marker, cur_marker = old.get("pq_native_since"), current.get("pq_native_since")
        if old_marker and not cur_marker:
            current = {**current, "pq_native_since": old_marker}
            places.save(current)
        elif old_marker != cur_marker:
            raise NewSideError(f"{deployment}'s founding record disagrees with the old side's about being born "
                               f"post-quantum native; it is not this archive's record")
        return current
    record = {k: old.get(k) for k in RECORD_FIELDS}
    if old.get("pq_native_since"):
        record["pq_native_since"] = old["pq_native_since"]
    record.update({
        "deployment": deployment, "rpc": rpc_ws, "store": f"gs://{fnd.bucket_for(deployment)}",
        "books": books,
        # NS6: /system and /directory as founding made them — public facts, carried across the move
        "namespaces": [{k: n.get(k) for k in ("path", "channel_id", "book_uuid")}
                       for n in (old.get("namespaces") or []) if isinstance(n, dict)],
        "keyring": str(places.keyring(deployment)), "keyring_locations": [],
        "pending_key_backups": [], "escrow_pending": [], "placeholder": None, "moved_from": moved_from,
    })
    Path(data).mkdir(parents=True, exist_ok=True)
    places.save(record)
    return record


def check_words(record: dict, phrase: str, *, chain_sudo: str) -> tuple[str, object]:
    """(the custodian's child phrase, its keypair) when the words are this archive's; refused otherwise."""
    from substrateinterface import Keypair

    from .keys import authority_of, derive
    if not chain_sudo:
        raise NewSideError("the chain's sudo is not known; read it from the chain before checking the words")
    sudo = derive(phrase, authority=authority_of(record)).sudo_address
    if sudo != record.get("sudo_addr"):
        raise NewSideError("those words are not this archive's: their sudo is not its sudo")
    if sudo != chain_sudo:
        raise NewSideError("these are this archive's words, but the chain's sudo is no longer their //sudo key "
                           "(it was moved, for example to a Ledger, with set_key). A move signs the validator "
                           "changes with sudo, so it needs that signer (plan step A13); it cannot run on the "
                           "words alone")
    cust_words = fnd.child_phrase(phrase, "custodian")
    cust_kp = Keypair.create_from_mnemonic(cust_words, ss58_format=42)
    if cust_kp.ss58_address != record.get("custodian_addr"):
        raise NewSideError("those words are not this archive's: their custodian is not its custodian")
    return cust_words, cust_kp


def _drill(argv: list[str], words: str) -> tuple[int, str]:
    """ops/recovery-drill.py, in process, with the custodian's words on its stdin."""
    spec = importlib.util.spec_from_file_location("ops_recovery_drill", fnd.REPO_ROOT / "ops" / "recovery-drill.py")
    drill = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drill)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            code = drill.main(argv, stdin=io.StringIO(words + "\n"))
        except SystemExit as e:
            return 1, str(e)
    return code, out.getvalue()


def _report(out: str) -> Optional[dict]:
    """The drill's JSON report out of its stdout, even with other lines around it."""
    dec = json.JSONDecoder()
    for i, ch in enumerate(out):
        if ch != "{":
            continue
        try:
            obj, _end = dec.raw_decode(out[i:])
        except ValueError:
            continue
        if isinstance(obj, dict) and "channels" in obj:
            return obj
    return None


def _open_all(record: dict, cust_words: str, dest: Path, *, exports: dict, drill: Callable) -> int:
    """Open every book key from the escrow into a NEW keyring at `dest`. Returns how many channels.
    For a post-quantum native custodian (`pq_native_since` in the record) `cust_words` are its PQ words and the drill
    runs `--pq-words` (its home grant is v2, and the drill requires it)."""
    pq_args = (["--pq-words", "--custodian", record["custodian_addr"]] if record.get("pq_native_since") else [])
    with fnd.exported(dict(exports)):
        fnd.require_local_object_store()        # never the real GCS bucket of that name
        try:
            code, out = drill(["--rpc", record["rpc"], "--store", record["store"].rstrip("/") + "/",
                               "--write-keyring", str(dest), *pq_args], cust_words)
        except Exception as e:  # noqa: BLE001 — a network or store failure: say what kind, never more
            raise NewSideError(f"the recovery drill failed ({type(e).__name__}); is the new node up and the "
                               f"content here?") from None
    report = _report(out)
    if report is None:
        dest.unlink(missing_ok=True)
        raise NewSideError(f"the recovery drill did not finish: {out.strip()[-300:]}")
    if code != 0 or not report.get("ok") or not report.get("channels") or not dest.exists():
        dest.unlink(missing_ok=True)
        unopened = [r.get("channel") for r in report.get("channels") or [] if not r.get("opens")]
        raise NewSideError(f"not every book key opened from its escrow (channels {unopened or '?'}); no keyring "
                           f"was written. Is all the content here yet (the content step)?")
    return len(report["channels"])


def _ring_keys(path: Path) -> dict:
    d = json.loads(Path(path).read_text())
    return dict(d.get("keys") or {}) if ("keys" in d or "default" in d) else dict(d)


def rebuild_keyring(record: dict, cust_words: str, *, exports: dict, drill: Callable = _drill) -> dict:
    """Open every book key from its escrow into the record's keyring. When a keyring is already there, a
    fresh one is opened beside it and REPLACES it only if it holds every key the current one holds, with
    the same value (a keyring that disagrees with the escrow is never trusted, and never silently lost)."""
    keyring = Path(record["keyring"])
    keyring.parent.mkdir(parents=True, exist_ok=True)
    keyring.parent.chmod(0o700)
    if not keyring.exists():
        return {"channels": _open_all(record, cust_words, keyring, exports=exports, drill=drill)}
    fresh = keyring.with_name(keyring.name.replace(".json", "") + "-refresh.json")
    fresh.unlink(missing_ok=True)               # a leftover of a killed refresh: our own scratch
    n = _open_all(record, cust_words, fresh, exports=exports, drill=drill)
    have, new = _ring_keys(keyring), _ring_keys(fresh)
    differ = [b for b in have if b in new and have[b].lower() != new[b].lower()]
    lost = [b for b in have if b not in new]
    if differ or lost:
        fresh.unlink(missing_ok=True)
        raise NewSideError(f"the keyring here disagrees with the escrow on chain ({len(differ)} key(s) differ, "
                           f"{len(lost)} not in the escrow); it was left as it is — it needs a look")
    added = len(set(new) - set(have))
    os.replace(fresh, keyring)
    return {"channels": n, "added": added}


def _sync_vault_keyrings(record: dict, ident: str, root: str) -> list[str]:
    """The keyring's other homes: merged into the operator vault seat, and copied to the key vault (the
    home `arann found` gives it). Returns the key-vault copy's path."""
    from content import operator_vault as ov
    from content.vault import deposit
    ring = json.loads(Path(record["keyring"]).read_text())
    ov.write_keyring(root, record["deployment"], ident, fnd.merge_keyrings(ov.read_keyring(root, record["deployment"], ident), ring))
    from content.vault import vault_path
    kv = Path(vault_path(who="custodian", deployment=record["deployment"], purpose="keyring", ext="json",
                         identity=ident))
    try:
        have = json.loads(kv.read_text())
    except (OSError, ValueError):
        have = None
    merged = fnd.merge_keyrings(have, ring)          # a key held only there is kept; a clash is refused
    path = deposit(json.dumps(merged, indent=2), who="custodian", deployment=record["deployment"],
                   purpose="keyring", identity=ident, overwrite=True)
    return [path]


def rekey(*, data: Path, exports: dict, phrase: str, node: int, validators: list[str], chain_sudo: str,
          tick_url: str, drill: Callable = _drill, say: Say = print) -> dict:
    """The new side's keys from the words: keystore, keyring, vault seat. Each part skipped or refreshed
    when done."""
    places = fnd.Places(Path(data))
    record = places.record()
    if not record:
        raise NewSideError("this deployment has no founding record yet (the prepare step adopts it)")
    cust_words, cust_kp = check_words(record, phrase, chain_sudo=chain_sudo)
    say(f"  keystore: validator node {node}")
    ks = joinnode.write_keystore(Path(data) / "chain", phrase=phrase, node=node, validators=validators)
    say("  keyring: opening every book key from its escrow on chain")
    # the escrow opens with the PQ words for a post-quantum native custodian (build plan N3b), else the account words
    # only the FIRST PQ seed comes from the root: refused when the seat (if this machine has it) holds a rotated one
    pq_words = (fnd.first_pq_seed(record, phrase, vault_root=record.get("operator_vault"))
                if record.get("pq_native_since") else None)
    kr = rebuild_keyring(record, pq_words or cust_words, exports=exports, drill=drill)
    vault_root = fnd.preflight_vault(record.get("operator_vault"))
    if not fnd.seat_complete(Path(data)):
        say("  vault seat: the custodian, merged into what the vault already holds")
        if not record.get("keyring_locations"):
            record["keyring_locations"] = [record["keyring"]]
            places.save(record)
        fnd.finish_vault(places, record, cust_words=cust_words, cust_kp=cust_kp, vault_root=vault_root,
                         tick_url=tick_url, merge=True, pq_words=pq_words)
    record = places.record()
    homes = _sync_vault_keyrings(record, record["vault_identity"], vault_root)
    locations = [record["keyring"]] + [h for h in homes if h != record["keyring"]]
    if record.get("keyring_locations") != locations:
        record["keyring_locations"] = locations
        places.save(record)
    fnd.record_recovery(Path(data), {"ok": True, "channels": list(range(kr["channels"]))})
    return {"node": ks["node"], "validator": ks["validator"], "keyring": kr,
            "vault_identity": record.get("vault_identity")}

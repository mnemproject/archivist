"""Found the person's archive on their own chain (A3).

THE KEYS. The person writes down ONE recovery phrase, the root (24 words for an archive begun now; older
archives have 12). Nothing on the machine holds it.
  - `//sudo` (sr25519, Substrate's own path from the root): chain sudo. In memory only, while it signs.
  - the validator seeds (keys.py): in the node's keystore.
  - the custodian: its OWN 24-word CHILD phrase, derived one-way from the root (`child_phrase`). That is
    what lives on the machine, in the key vault and the operator vault, as `join-keys.json` with
    `sr25519_mnemonic` — the file shape a hosted join writes, so existing tools read it unchanged.
    A copied vault therefore exposes the custodian — never the root, never sudo.
  - the custodian's PQ SEED (post-quantum build plan N3b, design PD1): a SEPARATE 24-word child phrase,
    `pq_phrase(root)` (role `custodian-pq`), from which its encryption keys come (X25519 `enc_key` and
    ML-KEM-1024). The custodian is BORN post-quantum native: its vault identity carries the born-native marker
    (`pq_native: {since}`, recorded as `pq_native_since` in founding.json), its PQ words sit in the vault seat's
    `keys/pq-words.json`, and the home grant of its escrow is written v2 to the PQ seed's hybrid key
    (`EscrowConfig.from_pq_seed`), never v1. No key is bound on chain at founding (decision D-c). The founding
    refuses a root that is not 24 words, so the seed carries 256 bits (design PD6a, the arann exception).
    Only its FIRST seed is root-derived: after a PD1 rotation the root no longer gives the current one, and every
    tool that re-derives from the root (repair, the move, the recovery check) refuses rather than use a retired seed.
  - ONE KEY (`keys.SINGLE`, a cloud archive made with `chain init --one-key`): the custodian above is also the
    chain's sudo, as on a hosted tenant, so there is no `//sudo` and there are no sudo books. A third child phrase,
    the RUNTIME key (role `session-runtime`), is what the session, processor and watcher sign with; it holds two
    seats and nothing more. Both are derived from the root, which is still written nowhere. For such an archive the
    vault's copy of the custodian IS sudo, so no service on this machine is ever given it (`launch.custodian_mnemonic`);
    it goes only to the person's own Secret Manager, for the toolbox (`custody.py`).
  The root alone recovers everything: re-derive the child phrases, and the custodian's PQ words open every
  book key through the K2 escrow (`recovery_check`).

THE VAULT SEAT. The operator vault records the custodian as an OPERATOR-kind seat (the person operates
their own archive with the custodian's key), with its principal and request books — not as a
`kind=custodian` record (that kind holds names only, never a mnemonic, and is for a custodian someone
else runs). Its backup note says the key is re-derivable from the root words on paper.

THE FOUNDING is the existing one (`bootstrap.founding.found_deployment`, the call every hosted deployment
was founded with), on the local chain and object store, with K2 escrow on. It is provision-once on chain,
so this module is a small state machine over two files in the deployment folder:
  founding-started.json  written before the first extrinsic (who, genesis)
  founding.json          written the moment found_deployment returns, then extended:
                         vault_identity (vault written), recovery {ok, at} (drill passed)
A started-but-unrecorded founding is refused with the way out (`arann chain reset`), never retried
blindly into "already has an inventory channel".
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .keys import SINGLE, SPLIT, _normal, _scale_str, authority_of, mini_secret

MAI = 10**12
CUSTODIAN_FUND = 10 * MAI            # what sudo moves to the custodian at founding (fees for its work)
RUNTIME_FUND = 10 * MAI              # the runtime key's fees, a tenant's own stipend
CHILD_TAG = b"arann/child-phrase/v2"           # v2 (D9): 24 words from the full digest; v1 was 12
REPO_ROOT = Path(__file__).resolve().parents[3]
BACKUP_NOTE = "re-derivable from the root words, which are on paper only (arann child phrase v2)"

Say = Callable[[str], None]


class FoundError(RuntimeError):
    pass


def child_phrase(root: str, role: str) -> str:
    """A role's own 24-word phrase, one-way from the root: BIP-39 over all 256 bits of
    blake2b-256(SCALE(tag) ++ root mini-secret ++ SCALE(role)). Deterministic, so the root re-derives it;
    one-way, so the child reveals neither the root nor a sibling.

    v2 (post-quantum plan D9, settled 5 December 2026): v1 took the first 128 bits as 12 words, so even a
    24-word root yielded a 128-bit custodian. v2 changes the tag as well as the length, so a v1 child can
    never be mistaken for a v2 one; a custodian founded under v1 has a different address. There are no v1
    arann archives to carry (only the cloud custodian console is in use), so there is no v1 fallback."""
    from mnemonic import Mnemonic
    digest = hashlib.blake2b(_scale_str(CHILD_TAG) + mini_secret(_normal(root)) + _scale_str(role.encode()),
                             digest_size=32).digest()
    return Mnemonic("english").to_mnemonic(digest)


def pq_phrase(root: str) -> str:
    """The custodian's FIRST PQ seed: its own 24-word child phrase (role `custodian-pq`), a sibling of its account words
    and not derived from them (design PD1), so the root on paper re-derives it (design PD6a, the arann exception).
    Refuses a root that is not 24 words: a 12-word root would cap the seed at 128 bits.

    Only the FIRST seed: a PD1 rotation mints a fresh seed the root cannot derive. Every tool that re-derives from the
    root checks the result against the seat's PQ words (`first_pq_seed`) and refuses when they differ."""
    if len(_normal(root).split()) != 24:
        raise FoundError("a post-quantum native archive needs a 24-word root phrase (this one has "
                         f"{len(_normal(root).split())} words): its custodian's PQ seed carries the root's entropy")
    return child_phrase(root, "custodian-pq")


def first_pq_seed(record: dict, phrase: str, *, vault_root: Optional[str] = None) -> str:
    """`pq_phrase(phrase)` for this archive's custodian, REFUSED when its vault seat holds different PQ words: the
    seed was rotated (PD1), and the root re-derives only the first one. Never writes a seat or drills with a retired
    seed. A seat that is not there or not readable is no evidence either way (a move to a new machine has none)."""
    from content import operator_vault as ov
    words = pq_phrase(phrase)
    ident, root = record.get("vault_identity"), vault_root or record.get("operator_vault")
    held = None
    if ident and root:
        try:
            held = ov.read_pq_words(root, record.get("deployment"), ident)
        except (ov.VaultError, OSError, ValueError):
            held = None
    if held and " ".join(str(held.get("pq_mnemonic") or "").split()) != words:
        raise FoundError("this custodian's PQ seed was rotated: the root words re-derive only its FIRST seed, which "
                         "no longer opens its current keys. Use the rotated seed's own backed-up words; nothing was "
                         "written and nothing was drilled with the retired seed")
    return words


def bucket_for(deployment: str) -> str:
    return f"arann-{deployment}-content"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


@dataclass(frozen=True)
class Places:
    data: Path

    @property
    def started(self) -> Path:
        return self.data / "founding-started.json"

    @property
    def founding(self) -> Path:
        return self.data / "founding.json"

    @property
    def keys_dir(self) -> Path:
        return self.data / "keys"

    def runtime_key(self, deployment: str) -> Path:
        return self.keys_dir / f"{deployment}-session-runtime-words.txt"

    def keyring(self, deployment: str) -> Path:
        # a locatable name (content.artifact_naming refuses generic ones like "keyring.json")
        return self.keys_dir / f"{deployment}-custodian-keyring.json"

    @property
    def index_db(self) -> Path:
        return self.data / "founding-index.db"

    def record(self) -> dict:
        try:
            return json.loads(self.founding.read_text())
        except (OSError, ValueError):
            return {}

    def save(self, record: dict) -> None:
        tmp = self.founding.with_name(self.founding.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n")
        os.replace(tmp, self.founding)


@contextlib.contextmanager
def exported(env: dict, unset=()):
    """The manifest's exports, for the duration of a founding (the GCS/Datastore clients read them). `unset`:
    names to take OUT for that time (what a GCP placement dropped: a shell's old emulator host must not send
    a GCP founding to the emulator)."""
    old = {k: os.environ.get(k) for k in list(env) + list(unset)}
    for k in unset:
        os.environ.pop(k, None)
    os.environ.update(env)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def require_local_object_store() -> None:
    """Founding must never fall through to real Google Cloud with ambient credentials."""
    host = os.environ.get("STORAGE_EMULATOR_HOST", "")
    if urlparse(host).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise FoundError(f"STORAGE_EMULATOR_HOST must point at this machine's object store, got {host!r} — "
                         f"is the manifest's exports block intact?")


def _start_over(deployment: str, placed_store) -> str:
    if placed_store:
        return ("The chain runs on GCP, so it cannot be reset from here: retire the GCP side (arann retire "
                f"{deployment} --side gcp, A7.7), then apply and found again")
    return f"Start the chain over with: arann chain reset {deployment} --confirm {deployment}"


#: what a founding must be able to do in the placed bucket, checked BEFORE any extrinsic is signed
BUCKET_PERMISSIONS = ("storage.objects.create", "storage.objects.get", "storage.objects.list")


def require_placed_store(bucket: str, project: str) -> None:
    """A founding on GCP: only the bucket a finished `arann apply` placed (gcpplace), in its project, with no
    emulator in the way. Never ambient credentials against a bucket nobody named."""
    host = os.environ.get("STORAGE_EMULATOR_HOST")
    if host:
        raise FoundError(f"this deployment's store is on GCP (gs://{bucket}), but STORAGE_EMULATOR_HOST is set "
                         f"({host}); open a fresh shell, or run: eval \"$(arann env <deployment>)\"")
    if os.environ.get("GOOGLE_CLOUD_PROJECT") != project:
        raise FoundError(f"GOOGLE_CLOUD_PROJECT is {os.environ.get('GOOGLE_CLOUD_PROJECT')!r}, not the placed "
                         f"project {project!r}")
    from google.api_core import exceptions as gexc
    from google.auth import exceptions as gauth
    from google.cloud import storage
    try:
        b = storage.Client(project=project).get_bucket(bucket)
        granted = set(b.test_iam_permissions(list(BUCKET_PERMISSIONS)))
    except gexc.NotFound:
        raise FoundError(f"gs://{bucket} does not exist; arann apply makes it") from None
    except (gexc.Forbidden, gexc.GoogleAPICallError, gauth.DefaultCredentialsError) as e:
        raise FoundError(f"cannot reach gs://{bucket} with your application-default login ({type(e).__name__}): "
                         f"run `gcloud auth application-default login` as an owner of {project}") from None
    missing = [p for p in BUCKET_PERMISSIONS if p not in granted]
    if missing:
        raise FoundError(f"your application-default login cannot {', '.join(missing)} in gs://{bucket}; a "
                         f"founding would stop after signing. Log in as an owner of {project} "
                         f"(gcloud auth application-default login)")


def _ensure_bucket(name: str) -> None:
    from google.api_core import exceptions as gexc
    from google.cloud import storage
    try:
        storage.Client().create_bucket(name)
    except gexc.Conflict:
        pass


def preflight_vault(operator_vault: Optional[str]) -> str:
    """Before any extrinsic: the operator vault must be creatable where it is (never under a synced
    folder) — finding out after founding would leave the custodian's key nowhere."""
    from content import operator_vault as ov
    try:
        return ov.init_vault(operator_vault)
    except ov.VaultError as e:
        raise FoundError(str(e)) from None


def found(*, deployment: str, data: Path, rpc_ws: str, genesis: str, phrase: str, say: Say = print,
          operator_vault: Optional[str] = None, chain_client: Any = None, tick_url: str = "",
          placed_store: Optional[tuple[str, str]] = None, authority: str = SPLIT) -> dict:
    """Found the archive and write the vaults. Refuses to run twice, and refuses to retry a founding that
    started on chain without finishing. `placed_store` = (bucket, project) when the deployment's object store
    is placed on GCP (A7.6): the founding writes there instead of the local emulator, and never creates a
    bucket. `authority` is the chain's own (its public record): `single` founds with the custodian as sudo, and only
    on a placed store."""
    from substrateinterface import Keypair

    from bootstrap.founding import found_deployment, found_single_authority
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.cloud_store import GcsObjectStoreClient
    from content.custodian_escrow import custodian_escrow_config
    from content.keyring import KeyRing
    from content.operator_vault import identity_dirname

    places = Places(data)
    if places.founding.exists():
        raise FoundError(f"{deployment} is already founded ({places.founding}); founding runs once")
    if places.started.exists():
        raise FoundError(f"a founding of {deployment} started on chain {genesis[:18]}… and did not finish. "
                         f"It cannot be resumed (provisioning is once-only). {_start_over(deployment, placed_store)}")
    if authority not in (SPLIT, SINGLE):
        raise FoundError(f"unknown chain authority {authority!r}")
    if authority == SINGLE and not placed_store:
        raise FoundError("one key for custodian and sudo is only for an archive on Google Cloud; nothing was founded")
    if placed_store:
        require_placed_store(*placed_store)
    else:
        require_local_object_store()
    root = _normal(phrase)
    pq_phrase(root)             # a born-native founding needs a 24-word root: refused before the vault or the chain
    vault_root = preflight_vault(operator_vault)
    cust_words = child_phrase(root, "custodian")
    cust_kp = Keypair.create_from_mnemonic(cust_words, ss58_format=42)
    sudo_kp = cust_kp if authority == SINGLE else Keypair.create_from_uri(root + "//sudo", ss58_format=42)
    pq_words = pq_phrase(root)
    pq_since = _now()           # the born-native marker: this founding mints the custodian's PQ seed
    # the escrow's home grant goes v2 to the PQ seed's hybrid key (refuses a PQ seed that is the account's own)
    escrow = custodian_escrow_config(cust_kp, pq_seed=pq_words, pq_native_since=pq_since)

    if chain_client is None:
        from mnembook.client import dial_substrate
        chain_client = dial_substrate(rpc_ws)

    places.keys_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(places.keys_dir, 0o700)
    places.index_db.unlink(missing_ok=True)       # a fresh founding never inherits an old projection
    if placed_store:
        bucket = placed_store[0]                     # made by arann apply; checked above
    else:
        bucket = bucket_for(deployment)
        _ensure_bucket(bucket)
    say(f"  object store: gs://{bucket}")

    cfg = default_config("cloud", chain_url=rpc_ws, cloud_store_ref=f"gs://{bucket}",
                         index_db_path=str(places.index_db), chain_name=deployment)
    keyring_path = places.keyring(deployment)
    ident = identity_dirname("custodian", cust_kp.ss58_address)
    # build_stack keys its placeholder `inventory` handle at build time; give that literal name a throwaway
    # key and NO default, so every real book must carry its own minted key (key_for raises otherwise).
    # It is removed from every keyring copy once founding is done.
    placeholder = cfg.inventory_book_uuid
    ring = KeyRing({placeholder: os.urandom(32)})
    # two homes for every minted key from the first mint: the deployment's keyring file, and the KEY vault
    # (vault_id makes build_stack add $MNEM_VAULT/custodian/<dep>/<identity>/<dep>-keyring.json)
    stack = build_stack(cfg, chain_client=chain_client, keyring=ring,
                        keyring_paths=[str(keyring_path)], vault_id=("custodian", deployment, ident),
                        object_store_client=GcsObjectStoreClient(bucket),
                        # born post-quantum native (build plan N3b): the home grant is v2 to the PQ seed only
                        escrow=escrow, auto_sign=True)
    for who, addr in (("sudo", sudo_kp.ss58_address), ("custodian", cust_kp.ss58_address)):
        if stack.mnembook.principal_channel_of(addr):
            raise FoundError(f"the {who} {addr} already has a principal book on this chain, but no founding "
                             f"is recorded here. {_start_over(deployment, placed_store)}")

    runtime_addr = write_runtime_key(places, deployment, root) if authority == SINGLE else None
    committed_at = _now()
    places.started.write_text(json.dumps({"deployment": deployment, "genesis": genesis, "at": committed_at,
                                          "sudo": sudo_kp.ss58_address,
                                          "custodian": cust_kp.ss58_address}, indent=2) + "\n")
    say(f"  founding: sudo {sudo_kp.ss58_address}, custodian {cust_kp.ss58_address}")
    if authority == SINGLE:
        f = found_single_authority(stack, custodian=cust_kp.ss58_address, signer=cust_kp, committed_at=committed_at,
                                   chain_books=True)
    else:
        f = found_deployment(stack, sudo=sudo_kp.ss58_address, custodian=cust_kp.ss58_address,
                             sudo_signer=sudo_kp, custodian_signer=cust_kp, committed_at=committed_at,
                             sudo_fund=0, custodian_fund=CUSTODIAN_FUND)
    # RECORD FIRST: from here the chain is founded, whatever fails next
    record = {
        "deployment": deployment, "genesis": genesis, "rpc": rpc_ws, "store": f"gs://{bucket}",
        "committed_at": committed_at, "sudo_addr": sudo_kp.ss58_address,
        "custodian_addr": cust_kp.ss58_address,
        "pq_native_since": pq_since,
        "books": {who: {k: f[who][k] for k in ("inv_cid", "inv_book_uuid", "req_cid", "req_book_uuid")}
                  for who in ("sudo", "custodian") if who in f},
        # NS6: /system and /directory, made first on a namespace chain (the custodian's books sit in /system)
        "namespaces": f.get("namespaces") or [],
        "keyring": str(keyring_path),
        "keyring_locations": [str(p) for p in (f.get("keyring_locations") or [])],
        "pending_key_backups": f.get("pending_key_backups") or [],
        "escrow_pending": list(getattr(stack, "escrow_pending", []) or []),
        "placeholder": placeholder,
        # None: still to be made (`finish_directory`). An archive founded before arann made one has no such field
        "directory": None,
    }
    if authority == SINGLE:
        from mnem_core.pq_seed import derive_pq_identity
        record.update(authority=SINGLE, chain_books=f.get("chain_books") or {}, runtime_addr=runtime_addr, runtime_seated=False,
                      custodian_pq_public=derive_pq_identity(pq_words).x25519_public.hex())
    places.save(record)
    places.started.unlink(missing_ok=True)
    del sudo_kp
    if record["escrow_pending"]:
        raise FoundError(f"founded, but {len(record['escrow_pending'])} book key(s) were not escrowed, so the "
                         f"recovery words could not recover them: {record['escrow_pending']}")

    drop_placeholder(record["keyring_locations"] or [str(keyring_path)], placeholder)
    finish_vault(places, record, cust_words=cust_words, cust_kp=cust_kp, vault_root=vault_root,
                 tick_url=tick_url, pq_words=pq_words)
    if authority == SINGLE:
        try:
            _seat_runtime(places, stack.mnembook, cust_kp)
        except Exception as e:  # noqa: BLE001 — the archive is founded and recorded; this step alone is done again
            raise FoundError(f"your archive is founded and recorded, but its runtime key is not seated yet "
                             f"({type(e).__name__}). Continue with: arann begin {deployment} --existing") from None
    finish_directory(data=data, phrase=root, rpc_ws=rpc_ws, client=chain_client)
    say("  people directory: made")
    return places.record()


def needs_runtime(record: Optional[dict]) -> bool:
    """A one-key archive whose runtime key founding did not get to seat."""
    return bool(record) and record.get("authority") == SINGLE and record.get("runtime_seated") is not True


def one_key(data: Path) -> bool:
    """Was this archive made with one key for the cloud? Its chain's public record says so before it is founded."""
    from . import chain
    return SINGLE in (authority_of(chain.public_record(chain.Paths(Path(data) / "chain"))),
                      authority_of(Places(Path(data)).record()))


def runtime_address(data: Path) -> Optional[str]:
    """The address of the key a one-key archive's watcher signs its reports with, from the chain's public record or the
    founding. None for any other archive. RAISES when a one-key archive does not say it, or says two."""
    from . import chain
    if not one_key(data):
        return None
    said = {a for a in (chain.public_record(chain.Paths(Path(data) / "chain")).get("runtime"),
                        (Places(Path(data)).record() or {}).get("runtime_addr")) if a}
    if len(said) > 1:
        raise FoundError("this archive's chain record and its founding name two different runtime keys, so which one the "
                         "index should trust is not known. Nothing was deployed")
    if not said:
        raise FoundError("this archive's record does not say which key its access watcher signs with, and an index that "
                         "does not know it refuses every report. Nothing was deployed. Add it with: arann chain init "
                         "<archive> --one-key (it asks for your recovery words; no key changes)")
    return said.pop()


def _seat_runtime(places: Places, client: Any, cust_kp: Any) -> dict:
    from bootstrap.founding import seat_runtime
    record = places.record()
    b = record["books"]["custodian"]
    did = seat_runtime(client, record["runtime_addr"], channels=(int(b["inv_cid"]), int(b["req_cid"])),
                       signer=cust_kp, fund_amount=RUNTIME_FUND)
    record = places.record()
    record["runtime_seated"] = True
    places.save(record)
    return did


def finish_runtime(*, data: Path, phrase: str, rpc_ws: str, client: Any = None) -> dict:
    """Seat the runtime key of a founded one-key archive (idempotent). The words must be this archive's."""
    from substrateinterface import Keypair
    places = Places(data)
    record = places.record()
    if not record or record.get("authority") != SINGLE:
        raise FoundError("only an archive made with one key has a runtime key to seat")
    cust_kp = Keypair.create_from_mnemonic(child_phrase(phrase, "custodian"), ss58_format=42)
    if cust_kp.ss58_address != record.get("custodian_addr"):
        raise FoundError("those words are not this archive's (their custodian differs from the founded one)")
    if write_runtime_key(places, record["deployment"], _normal(phrase)) != record.get("runtime_addr"):
        raise FoundError("those words give another runtime key than the one recorded; nothing was signed")
    if client is None:
        from mnembook.client import connect
        client = connect(rpc_ws, auto_sign=True)
    return _seat_runtime(places, client, cust_kp)


def needs_directory(record: Optional[dict]) -> bool:
    """An archive whose founding did not get to make its people directory. False for one founded before arann made any (no
    `directory` in its record): it works as it always did, and its invites carry no name. On the person's own machine its toolbox
    can make one (`setup_directory`)."""
    return bool(record) and "directory" in record and not record["directory"]


def directory_file(data: Path) -> Path:
    """Where the services on this machine read which book the people directory is (the toolbox keeps it there)."""
    return Path(data) / "toolbox" / "directory.json"


def local_directory(data: Path) -> Optional[dict]:
    """{uuid, channel} from `directory_file`, or None when there is none or it does not name a book and a channel."""
    from uuid import UUID
    try:
        d = json.loads(directory_file(data).read_text())
        return {"uuid": str(UUID(d["uuid"])), "channel": d["channel"]} if type(d["channel"]) is int and d["channel"] > 0 else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def finish_directory(*, data: Path, phrase: str, rpc_ws: str, client: Any = None) -> dict:
    """Make the archive's PEOPLE DIRECTORY, the founding's last step: a data book of its own in the /directory namespace,
    where an invite that carries a name or access is kept. It is not that namespace's own book, which the founding lists
    under `namespaces`. Made before the keyring goes to the person's Secret Manager, so that copy opens it.

    SAFE TO RUN AGAIN after a stop at any point: the channel count is written down first and the channel's number as soon as
    there is one, so a try finishes the book an earlier one made, and never makes a second. Returns {book_uuid, channel_id}."""
    places = Places(data)
    record = places.record()
    if not needs_directory(record):
        return (record or {}).get("directory") or {}
    try:
        if record.get("authority") == SINGLE:
            return _make_directory(places, record, _normal(phrase), rpc_ws, client)
        # its toolbox and processor may run beside this: one of them writes at a time
        from custodian_toolbox.one_writer import one_writer
        with one_writer(str(Path(data) / "one-writer.lock"), wait=120.0):
            record = places.record()             # as it is now: another run may have finished while this one waited
            if not needs_directory(record):
                return record.get("directory") or {}
            have, at = local_directory(data), directory_file(data)
            if at.exists() and not have:
                raise FoundError(f"{at} is there but names no book. Move that file away first")
            return _make_directory(places, record, _normal(phrase), rpc_ws, client, have)
    except Exception as e:  # noqa: BLE001 — the archive is founded and recorded; this step alone is done again
        why = str(e) if isinstance(e, FoundError) else type(e).__name__
        raise FoundError(f"your archive is founded and recorded, but its people directory is not finished ({why}). "
                         f"Continue with: arann begin {record['deployment']} --existing") from None


def _make_directory(places: Places, record: dict, root: str, rpc_ws: str, client: Any, have: Optional[dict] = None) -> dict:
    """`have`: the directory its toolbox made meanwhile ({uuid, channel}). It is looked at on the chain, and never a second made."""
    from substrateinterface import Keypair

    from bootstrap.making import _bare
    from content.book_id import book_uuid
    from custodian_toolbox.context import ToolContext
    from custodian_toolbox.registry import dispatch
    cust = Keypair.create_from_mnemonic(child_phrase(root, "custodian"), ss58_format=42)
    if cust.ss58_address != record.get("custodian_addr"):
        raise FoundError("those words are not this archive's: their custodian differs from the founded one")
    stack = _founded_stack(record, root, cust, rpc_ws, client)
    chain, b, mine = stack.mnembook, record["books"]["custodian"], cust.ss58_address
    here = record.get("authority") != SINGLE     # its toolbox, processor and console run on this machine
    at = directory_file(places.data)
    begun = at.with_name(at.name + ".begun")
    if have:
        ch = have["channel"]
        if ch > int(chain.total_channels()) or have["uuid"] != book_uuid(chain.genesis_hash(), ch) \
                or chain.channel_configurator(ch) != mine:
            raise FoundError(f"{at} names a book that is not this archive's. Move that file away first")
    ns = next((int(n["channel_id"]) for n in record.get("namespaces") or [] if n["path"] == "/directory"), None)
    if type(record.get("directory_since")) is not int:
        record["directory_since"] = int(chain.total_channels())
        places.save(record)
    if here and not have:                        # from here on the toolbox makes none beside it
        begun.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        begun.touch(mode=0o600)
    # Which one an earlier try made is known by its number, written down the moment the channel is there. A stop right between
    # the two leaves a channel that nothing was done to (an admission cut off at its first step leaves one too, and that person's
    # book is then a new one: never name this channel as theirs). Any other book is somebody's: the first
    # books of people who join are made in the same namespace, and look like this one until the person is on them.
    made = have["channel"] if have else record.get("directory_channel") or next(
        (c for c in range(record["directory_since"] + 1, int(chain.total_channels()) + 1) if _bare(chain, c, mine, ns)), None)
    existing = have
    if made and not have:                        # an earlier try's: what it did not get to is done now
        existing = {"uuid": book_uuid(chain.genesis_hash(), made), "channel": made}
        if not chain.book_uuid_of(made):
            chain.set_book_uuid(made, existing["uuid"], signer=cust)
        stack.add_actant(made, mine, signer=cust)

    class Noted:                                 # what `Stack.create_book` asks to make the channel (`bootstrap.making`)
        def run(self, make: Any) -> int:
            record["directory_channel"] = int(make())
            places.save(record)
            return record["directory_channel"]
    provision = stack.provision_book
    stack.provision_book = lambda *a, **kw: provision(*a, **kw, making=Noted())
    out = dispatch("directory_create", ToolContext(signer=cust, stack=stack), {"custodian": mine, "existing": existing, "deployment": {
        "deployment_name": record["deployment"], "genesis": record["genesis"],
        "custodian_principal_book": b["inv_book_uuid"], "custodian_principal_channel": b["inv_cid"],
        "custodian_request_book": b["req_book_uuid"], "custodian_request_channel": b["req_cid"]}})
    if out.get("status") not in ("done", "exists"):
        raise FoundError(str(out.get("reason") or out.get("status")))
    did = {"book_uuid": out["directory"]["uuid"], "channel_id": int(out["directory"]["channel"])}
    ledger = stack.conversation_book(b["inv_book_uuid"], b["inv_cid"])
    ledger.base_on_anchored()
    stack.register_encryption_key(did["book_uuid"], inventory=ledger, signer=cust, committed_at=_now())
    _keep_new_keys(record)
    owed = [k for k in record.get("pending_key_backups") or [] if k.get("book_uuid") != did["book_uuid"]]
    record["pending_key_backups"] = [*owed, {
        "authority": "custodian", "book_uuid": did["book_uuid"], "credential_name": f"enckey-{did['book_uuid']}"}]
    if here:                                     # the services on this machine read it from this file
        at.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = at.with_name(at.name + ".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(json.dumps({"uuid": did["book_uuid"], "channel": did["channel_id"]}))
        os.replace(tmp, at)
        begun.unlink(missing_ok=True)
    record["directory"] = did                    # last: from here on it is finished
    record.pop("directory_since")
    record.pop("directory_channel", None)
    places.save(record)
    return did


def _founded_stack(record: dict, root: str, cust_kp: Any, rpc_ws: str, client: Any) -> Any:
    """A founded archive's stack over its own keyring files, signing as its custodian."""
    import dataclasses

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.cloud_store import GcsObjectStoreClient
    from content.custodian_escrow import custodian_escrow_config
    from content.keyring import KeyRing
    from content.operator_vault import identity_dirname
    if client is None:
        from mnembook.client import dial_substrate
        client = dial_substrate(rpc_ws)
    b, dep = record["books"]["custodian"], record["deployment"]
    cfg = dataclasses.replace(default_config("cloud", chain_url=rpc_ws, cloud_store_ref=record["store"], chain_name=dep),
                              index_db_path=None, inventory_book_uuid=b["inv_book_uuid"], inventory_channel_id=b["inv_cid"])
    return build_stack(cfg, chain_client=client, keyring=KeyRing.load(record["keyring"]), keyring_paths=[record["keyring"]],
                       vault_id=("custodian", dep, identity_dirname("custodian", cust_kp.ss58_address)),
                       object_store_client=GcsObjectStoreClient(record["store"].removeprefix("gs://").split("/", 1)[0]),
                       escrow=custodian_escrow_config(cust_kp, pq_seed=first_pq_seed(record, root),
                                                      pq_native_since=record["pq_native_since"]), auto_sign=True)


def _keep_new_keys(record: dict) -> None:
    """Copy keys made after the vault seat was written into that seat too: what goes to Google must be in both."""
    from content import operator_vault as ov
    at = (record["operator_vault"], record["deployment"], record["vault_identity"])
    ov.write_keyring(*at, merge_keyrings(ov.read_keyring(*at), json.loads(Path(record["keyring"]).read_text())))


def write_runtime_key(places: Places, deployment: str, root: str) -> str:
    """The session's low-privilege key (a child phrase of its own), written owner-only beside the keyring; returns its
    address. Written before the chain is touched, so a founded archive never lacks it. Safe to run again."""
    from substrateinterface import Keypair
    words = child_phrase(root, "session-runtime")
    path = places.runtime_key(deployment)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(words)
    os.replace(tmp, path)
    return Keypair.create_from_mnemonic(words, ss58_format=42).ss58_address


def drop_placeholder(paths: list, placeholder: str) -> None:
    """Remove the build-time `inventory` placeholder from every keyring copy, so no later tool can build a
    stack over this keyring that silently points its inventory at nothing."""
    from content.keyring import KeyRing
    for p in paths:
        ring = KeyRing.load(str(p))
        keys = {u: ring.key_for(u) for u in ring.book_uuids() if u != placeholder}
        KeyRing(keys).save(str(p))
        os.chmod(p, 0o600)


def finish_vault(places: Places, record: dict, *, cust_words: str, cust_kp: Any, vault_root: str,
                 tick_url: str = "", merge: bool = False, pq_words: Optional[str] = None) -> str:
    """Write (or repair) the vault seat and mark it in the founding record. ORDER MATTERS: the seat is
    recorded before the watchlist is written, so a watchlist on disk always means the processor can read
    its key (the watcher waits on the watchlist).

    A custodian founded post-quantum native (`pq_native_since` in the record) needs its PQ words (`pq_phrase` of the
    root): its seat is refused without them, never written with account-seed encryption keys."""
    since = record.get("pq_native_since")
    if since and not pq_words:
        raise FoundError("this archive's custodian is post-quantum native: its vault seat needs its PQ words "
                         "(re-derived from the root words)")
    if pq_words and not since:
        # a PQ seed without the born-native marker in founding.json: refused, never an account-seed seat
        raise FoundError("founding.json carries no born-native marker (pq_native_since) for a custodian given PQ "
                         "words; refusing to write its vault seat with account-seed encryption keys")
    ident = write_vaults(deployment=record["deployment"], genesis=record["genesis"], rpc_ws=record["rpc"],
                         cust_words=cust_words, cust_kp=cust_kp, keyring_path=Path(record["keyring"]),
                         books=record["books"]["custodian"], operator_vault=vault_root, merge=merge,
                         pq_words=pq_words if since else None, pq_native_since=since)
    record = places.record()
    record["vault_identity"] = ident
    record["operator_vault"] = vault_root
    places.save(record)
    write_watchlist(places, record, tick_url or PROCESSOR_TICK)
    return ident


def seat_complete(data: Path) -> bool:
    """The founding's vault step finished: seat recorded (both fields) and the watchlist written."""
    record = Places(data).record() or {}
    if record.get("authority") == SINGLE and not Places(data).runtime_key(record["deployment"]).is_file():
        return False                     # its lost key file is written again from the words (`repair_vault`)
    return bool(record.get("vault_identity") and record.get("operator_vault")
                and (Path(data) / "watchlist.json").exists())


#: The default only; `arann` passes the processor's tick URL from the manifest (`tick_url_for`).
PROCESSOR_TICK = "http://127.0.0.1:8070/tick"


def write_watchlist(places: Places, record: dict, tick_url: str = PROCESSOR_TICK) -> Path:
    """The watcher's watchlist: wake the request processor when the custodian's request book changes.
    Written whole under a temporary name and renamed, so the watcher never reads half a file."""
    path = places.data / "watchlist.json"
    tmp = path.with_name(".watchlist.json.tmp")
    tmp.write_text(json.dumps([{"channel_id": int(record["books"]["custodian"]["req_cid"]),
                                "label": f"{record['deployment']} custodian requests",
                                "webhook": tick_url}], indent=2) + "\n")
    os.replace(tmp, path)
    return path


def merge_keyrings(have: Optional[dict], new: dict) -> dict:
    """`new` with every key `have` already holds kept: a vault keyring may hold keys the Reading Room merged
    in. The same book with a DIFFERENT key is refused (one of the two is wrong; neither is dropped)."""
    def keys_of(d):
        d = d or {}
        return dict(d.get("keys") or {}) if ("keys" in d or "default" in d) else dict(d)
    old_k, new_k = keys_of(have), keys_of(new)
    clash = sorted(b for b in set(old_k) & set(new_k) if old_k[b].lower() != new_k[b].lower())
    if clash:
        raise FoundError(f"the vault already holds a DIFFERENT key for {len(clash)} book(s) ({', '.join(clash[:3])}); "
                         f"nothing was changed — the two keyrings need a look before either is trusted")
    merged = {**old_k, **new_k}
    base = dict(new) if ("keys" in new or "default" in new) else {"default": None, "single": False}
    base["keys"] = merged
    return base


def write_vaults(*, deployment: str, genesis: str, rpc_ws: str, cust_words: str, cust_kp: Any,
                 keyring_path: Path, books: dict, operator_vault: str, merge: bool = False,
                 pq_words: Optional[str] = None, pq_native_since: Optional[str] = None) -> str:
    """The custodian's seat: the KEY vault first (`$MNEM_VAULT`, the mandatory first home), then the
    operator vault — identity, keys, keyring, deployment endpoints, principal + request books, active
    identity, and a backup note.

    `merge=True` is for a MOVE onto a machine that may already hold this deployment (a restored vault, or
    a person already joined to it): the vault keyring is merged, not replaced; the active identity is set
    only when none is; and the deployment's endpoints are left alone (the switch-over writes them, once
    the new side is the archive).

    BORN POST-QUANTUM NATIVE (`pq_words` and `pq_native_since`, build plan N3b): the seat's encryption keys come from
    the PQ seed (`enc_public_hex` is its X25519 half, derivation `pq_seed.ENC_DERIVATION_PQ_SEED`), the identity is
    created with the born-native marker, and the PQ words are written to its `keys/pq-words.json` (once; a repair
    or a move that finds the same words there leaves them). Otherwise the account-seed keys, as before."""
    from content import operator_vault as ov
    from content.escrow import seed_of
    from content.keywrap import ENC_DERIVATION, derive_recipient_keypair
    from content.vault import deposit

    if bool(pq_words) != bool(pq_native_since):
        raise FoundError("a post-quantum native seat needs both its PQ words and its born-native marker")
    if pq_words:
        from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
        pq = derive_pq_identity(pq_words)
        enc_priv, enc_pub, enc_derivation = pq.x25519_private, pq.x25519_public, ENC_DERIVATION_PQ_SEED
    else:
        enc_priv, enc_pub = derive_recipient_keypair(seed_of(cust_kp))
        enc_derivation = ENC_DERIVATION
    root = operator_vault
    ident = ov.identity_dirname("custodian", cust_kp.ss58_address)
    secrets = {"name": deployment, "sr25519_address": cust_kp.ss58_address, "sr25519_mnemonic": cust_words,
               "enc_public_hex": enc_pub.hex(), "enc_private_hex": enc_priv.hex(),
               "enc_derivation": enc_derivation, "profile": {"role": "custodian", "made_by": "arann"}}
    try:
        deposit(json.dumps(secrets, indent=2), who="custodian", deployment=deployment, purpose="join-keys",
                identity=ident)
    except Exception as exc:  # noqa: BLE001 — VaultCollision: a seat is already there
        if not merge or not _same_custodian_deposit(deployment, ident, cust_kp.ss58_address):
            raise
        del exc
    ident = ov.init_identity(root, deployment, label="custodian", ss58=cust_kp.ss58_address,
                             enc_public_hex=enc_pub.hex(), profile={"role": "custodian"},
                             pq_native_since=pq_native_since)
    ov.write_join_keys(root, deployment, ident, secrets)
    if pq_words:
        held = ov.read_pq_words(root, deployment, ident)
        if held is None:
            ov.write_pq_words(root, deployment, ident, pq_words, for_address=cust_kp.ss58_address)
        elif " ".join(str(held.get("pq_mnemonic") or "").split()) != " ".join(pq_words.split()):
            raise FoundError(f"the vault seat {ident} already holds DIFFERENT PQ words; nothing replaced them")
    ring = json.loads(keyring_path.read_text())
    if merge:
        ring = merge_keyrings(ov.read_keyring(root, deployment, ident), ring)
    ov.write_keyring(root, deployment, ident, ring)
    if not merge:
        ov.project_deployment(root, deployment, {"name": deployment, "genesis": genesis, "rpc": rpc_ws},
                              derived_from="arann found")
    now = _now()
    rec = ov.read_identity(root, deployment, ident) or {}
    rec["principal_book"] = {"channel": books["inv_cid"], "uuid": books["inv_book_uuid"]}
    rec["role"] = "custodian"
    ov.write_identity(root, deployment, ident, rec)
    ov.write_book(root, deployment, ident, books["inv_book_uuid"],
                  {"channel_id": books["inv_cid"], "purpose": "principal", "role": "custodian",
                   "source": "arann found", "synced_at": now})
    ov.write_book(root, deployment, ident, books["req_book_uuid"],
                  {"channel_id": books["req_cid"], "purpose": "request", "role": "owner",
                   "source": "arann found", "synced_at": now})
    if not (ov.read_identity(root, deployment, ident) or {}).get("backed_up"):
        ov.record_backup(root, deployment, ident, where=BACKUP_NOTE)
    if not merge or ov.read_active_identity(root, deployment) is None:
        ov.write_active_identity(root, deployment, ident, set_by="arann found" if not merge else "arann move")
    return ident


def _same_custodian_deposit(deployment: str, ident: str, address: str) -> bool:
    """The key vault's join-keys for this seat are already this custodian's (a restored vault)."""
    from content.vault import vault_path
    try:
        have = json.loads(Path(vault_path(who="custodian", deployment=deployment, purpose="join-keys",
                                          ext="json", identity=ident)).read_text())
    except (OSError, ValueError):
        return False
    return have.get("sr25519_address") == address


#: Where the room's join response lives in the seat, the name a hosted join files it under.
JOIN_RESPONSE = "join-response.json"


def room_packet(record: dict, *, content_index: str, media: str) -> dict:
    """The local join response (Packet 2) for the archive's own seat: the same PUBLIC fields a hosted
    custodian's answer carries, pointing at this machine (docs/arann-local-plan.md §3, A6).

    - `rpc` is the local node. There is NO `relay_url`: the room's chain door then defaults to the node
      itself, signed with the seat's own key, so arann runs no relay.
    - `media` is the local media server. A writer there gets an index-minted signed PUT straight into the
      local bucket (the server's own push routes answer 503 on this target).
    - `status: accepted` and the principal channel, so the room treats the seat as joined.
    - NO keys, no token, no keyring: the seat's keys are already in the vault beside it."""
    books = record["books"]["custodian"]
    return {"deployment": record["deployment"], "genesis": record["genesis"], "rpc": record["rpc"],
            "content_index": content_index, "media": media, "ss58_format": 42, "status": "accepted",
            "principal_channel": int(books["inv_cid"]), "principal_book": books["inv_book_uuid"],
            "target": "local", "made_by": "arann room"}


def write_room_join(*, data: Path, content_index: str, media: str, operator_vault: Optional[str] = None) -> dict:
    """Write the local Packet 2 into the founded archive's vault seat, and the two endpoints into the
    vault's `deployment.json`, so the Reading Room joins its own archive the way it joins a hosted one
    ("Add from vault"). Public facts only; needs no words; safe to run again."""
    from content import operator_vault as ov
    record = Places(data).record()
    if not record:
        raise FoundError("this archive is not founded yet — run: arann begin")
    ident = record.get("vault_identity")
    root = operator_vault or record.get("operator_vault")
    if not (ident and root):
        raise FoundError("the vault seat is not written yet — continue with: arann begin --existing")
    if ov.read_identity_safe(root, record["deployment"], ident) is None:
        raise FoundError(f"the operator vault at {root} has no seat {ident} for {record['deployment']}")
    packet = room_packet(record, content_index=content_index, media=media)
    ov.write_state(root, record["deployment"], ident, JOIN_RESPONSE, packet)
    ov.project_deployment(root, record["deployment"],
                          {"name": record["deployment"], "genesis": record["genesis"], "rpc": record["rpc"],
                           "content_index": content_index, "media": media},
                          derived_from="arann room")
    return {"identity": ident, "operator_vault": root, "packet": packet}


def repair_vault(*, data: Path, phrase: str, operator_vault: Optional[str] = None, tick_url: str = "") -> str:
    """Founded, but the vault seat was never written (a failure after founding): write it now."""
    from substrateinterface import Keypair
    places = Places(data)
    record = places.record()
    cust_words = child_phrase(phrase, "custodian")
    cust_kp = Keypair.create_from_mnemonic(cust_words, ss58_format=42)
    if cust_kp.ss58_address != record.get("custodian_addr"):
        raise FoundError("those words are not this archive's (their custodian differs from the founded one)")
    pq_words = first_pq_seed(record, phrase) if record.get("pq_native_since") else None
    if record.get("authority") == SINGLE:
        write_runtime_key(places, record["deployment"], _normal(phrase))
    if record.get("placeholder"):
        drop_placeholder(record.get("keyring_locations") or [record["keyring"]], record["placeholder"])
    root = preflight_vault(operator_vault or record.get("operator_vault"))
    if _seat_holds_custodian(root, record):
        # The seat was written and is in use (an archive founded by an older arann records no
        # operator_vault and has no watchlist). Rewriting it would REPLACE the vault keyring (dropping keys
        # the Reading Room merged in) and reset the active identity, so only the record and the watchlist
        # are completed.
        record["operator_vault"] = root
        places.save(record)
        write_watchlist(places, record, tick_url or PROCESSOR_TICK)
        return record["vault_identity"]
    return finish_vault(places, record, cust_words=cust_words, cust_kp=cust_kp, vault_root=root,
                        tick_url=tick_url, pq_words=pq_words)


def _seat_holds_custodian(root: str, record: dict) -> bool:
    from content import operator_vault as ov
    ident = record.get("vault_identity")
    if not ident:
        return False
    try:
        keys = ov.read_join_keys(root, record["deployment"], ident) or {}
    except (ov.VaultError, OSError, ValueError):
        return False
    return bool(keys.get("sr25519_mnemonic")) and keys.get("sr25519_address") == record.get("custodian_addr")


def recovery_check(*, phrase: str, rpc_ws: str, store: str, keyring: Path, custodian: str = "",
                   pq_native: bool = False) -> dict:
    """K2 recovery drill, from the ROOT words: derive the custodian's words in memory and open every
    escrowed book key from the anchored chain, comparing each to the keyring by fingerprint. The drill is
    the existing ops/recovery-drill.py, run in process with the words on its stdin. Passes only when the
    drill compared against the keyring and opened at least one channel.

    A post-quantum native custodian (`pq_native`, its `custodian` address given) is drilled from its PQ words
    (`--pq-words`): the home grant is v2 and the drill requires it to be, so a v1 home grant fails the check."""
    pq_args: list = []
    if pq_native:
        if not custodian:
            raise FoundError("a post-quantum drill needs the custodian's address")
        words = io.StringIO(pq_phrase(_normal(phrase)) + "\n")
        pq_args = ["--pq-words", "--custodian", custodian]
    else:
        words = io.StringIO(child_phrase(phrase, "custodian") + "\n")
    out = io.StringIO()
    try:
        spec = importlib.util.spec_from_file_location("ops_recovery_drill", REPO_ROOT / "ops" / "recovery-drill.py")
        drill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drill)
        with contextlib.redirect_stdout(out):
            code = drill.main(["--rpc", rpc_ws, "--store", store.rstrip("/") + "/", "--keyring", str(keyring),
                               *pq_args], stdin=words)
    except SystemExit as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 — a network or store failure is a failed check, not a traceback
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return judge_drill(out.getvalue(), code)


def judge_drill(output: str, code: int) -> dict:
    try:
        report = json.loads(output)
    except ValueError:
        return {"ok": False, "raw": output[-2000:]}
    report["ok"] = (bool(report.get("ok")) and code == 0 and report.get("compared") is True
                    and bool(report.get("channels")))
    return report


def record_recovery(data: Path, report: dict) -> None:
    places = Places(data)
    rec = places.record()
    if rec:
        rec["recovery"] = {"ok": bool(report.get("ok")), "at": _now(),
                           "channels": len(report.get("channels") or [])}
        places.save(rec)


def _set_vault_keyrings_aside(keys_dir: Path) -> list[str]:
    """The KEY vault's copy of the keyring this founding wrote (`vault_id` in `found`): left where it is, the next
    founding refuses over a different key for the same book. Moved aside, never deleted, and only a file that holds one
    of this founding's own keys: another archive of the same name keeps its own."""
    from content.keyring import KeyRing
    from content.vault import vault_path
    done = []

    def load(p: Path) -> Any:
        try:
            return KeyRing.load(str(p))
        except Exception as exc:  # noqa: BLE001 — the reset goes on; the next founding refuses if it is one of ours
            done.append(f"{p} could not be read ({type(exc).__name__}) and was left where it is")
            return None
    for ours in sorted(keys_dir.glob("*-custodian-keyring.json")):
        deployment = ours.name.removesuffix("-custodian-keyring.json")
        mine = load(ours)
        if mine is None:
            continue
        home = Path(vault_path(who="custodian", deployment=deployment, purpose="keyring"))
        for p in sorted(home.parent.glob(f"*/{home.name}")):
            theirs = load(p)
            if theirs is None:
                continue
            shared = set(mine.book_uuids()) & set(theirs.book_uuids())
            if any(mine.key_for(b) == theirs.key_for(b) for b in shared):
                aside = p.with_name(f"{p.stem}.before-reset-{int(time.time())}.json")
                p.rename(aside)
                done.append(f"{p} -> {aside}")
    return done


def reset_founding(data: Path, chain_root: Path, chain_id: str) -> list[str]:
    """Start the chain over (for a founding that cannot finish). The chain SPEC and keys are kept — the
    spec is the person's, and the same spec gives the same genesis — but the chain's database, the
    founding state and the founding index are removed; the old keyring is moved aside, never deleted."""
    places = Places(data)
    done = []
    chain_dir = chain_root / "chains" / chain_id
    for name in ("db", "paritydb", "frontier"):
        p = chain_dir / name
        if p.exists():
            shutil.rmtree(p)
            done.append(str(p))
    for p in (places.started, places.founding, places.index_db, data / "watchlist.json"):
        if p.exists():
            p.unlink()
            done.append(str(p))
    # The A4 services' own state belongs to the old chain:
    #  - the watcher's and the processor's cursors, state and index caches;
    #  - the index's Datastore. Its path rows are content-addressed, but its ACL projection (actants, the
    #    book → channel map) carries a block-number cursor: on a chain restarted at block 0 it would stay
    #    frozen on the OLD chain until the new one passed the old height, refusing every new book. `up`
    #    makes a fresh one (the datastore service's init).
    # The object-store bucket is kept (content-addressed, and the person's bytes), and the media server's
    # folder is moved aside, never deleted: an older manifest used it as a durable store.
    for d in (data / "watcher", data / "processor", data / "datastore"):
        if d.exists():
            shutil.rmtree(d)
            done.append(str(d))
    # The people directory of the old chain, by channel number: the new chain gives that number to another book.
    at = directory_file(data)
    for p in (at, at.with_name(at.name + ".begun")):
        if p.exists():
            aside = p.with_name(f"{p.name}.before-reset-{int(time.time())}")
            p.rename(aside)
            done.append(f"{p} -> {aside}")
    media = data / "media-store"
    if media.exists() and any(media.iterdir()):
        aside = media.with_name(f"media-store.before-reset-{int(time.time())}")
        media.rename(aside)
        done.append(f"{media} -> {aside}")
    done += _set_vault_keyrings_aside(places.keys_dir)
    if places.keys_dir.exists() and any(places.keys_dir.iterdir()):
        aside = places.keys_dir.with_name(f"keys.before-reset-{int(time.time())}")
        places.keys_dir.rename(aside)
        done.append(f"{places.keys_dir} -> {aside}")
    return done

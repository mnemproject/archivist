"""LIVE (A4): the archive works end to end on the local stack.

As the custodian: create a book, mint its key (escrowed, into the archive's own keyring so later recovery
checks still compare), write a document and anchor it. Then check it from every side:
  - it reads back through the stack;
  - the chain's anchored root is the stack's root;
  - the index serves that root once the watcher has projected it into Datastore;
  - the media server serves the sealed bytes for a capability the index's key signs — through its redirect
    to the local object store — and the bytes hash to their kuri.

Runs only with ARANN_FOUNDING pointing at a founded deployment's founding.json and its stack up
(`eval "$(arann env <dep>)"`, so the emulator variables are set), and ARANN_LIVE_WRITE naming that same
deployment: it writes into the archive, so it is for throwaway deployments only.

`arann eval <dep>` runs it for any target (A7.5b): it sets ARANN_INDEX_URL, ARANN_MEDIA_URL,
ARANN_PROCESSOR_URL and ARANN_STORE_REF from the deployment AS PLACED (local, GCP or both), so the same
checks run unchanged against the emulators or against GCP.
"""
import datetime
import json
import os
import time
import urllib.request
from pathlib import Path

import pytest

FOUNDING = os.environ.get("ARANN_FOUNDING")


def _throwaway() -> str | None:
    """This test WRITES: a new book on the chain, its key into the archive's keyring and escrow. So it runs
    only against a deployment the person has named as throwaway: ARANN_LIVE_WRITE=<that deployment>."""
    if not FOUNDING or not Path(FOUNDING).is_file():
        return "set ARANN_FOUNDING to a founded deployment's founding.json"
    dep = json.loads(Path(FOUNDING).read_text()).get("deployment")
    if os.environ.get("ARANN_LIVE_WRITE") != dep:
        return (f"this test writes a book into {dep!r}; run it only on a throwaway deployment, by setting "
                f"ARANN_LIVE_WRITE={dep}")
    return None


_SKIP = _throwaway()
if _SKIP is not None and os.environ.get("ARANN_EVAL_STRICT"):
    # under `arann eval` a skip would read as a pass (pytest exits 0 when everything skips): it is an error
    raise RuntimeError(f"arann eval cannot run the checks: {_SKIP}")
pytestmark = pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")
INDEX = os.environ.get("ARANN_INDEX_URL", "http://127.0.0.1:8067").rstrip("/")
MEDIA = os.environ.get("ARANN_MEDIA_URL", "http://127.0.0.1:8066").rstrip("/")
PROCESSOR = os.environ.get("ARANN_PROCESSOR_URL", "http://127.0.0.1:8070").rstrip("/")


@pytest.fixture(scope="module")
def world():
    from substrateinterface import Keypair

    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content import operator_vault as ov
    from content.cloud_store import GcsObjectStoreClient
    from content.custodian_escrow import custodian_escrow_config
    from content.keyring import KeyRing
    from mnembook.client import dial_substrate

    rec = json.loads(Path(FOUNDING).read_text())
    # `arann env` (or `arann eval`) sets the target: the emulators, or GCP (no emulator, a GCP project)
    emulated = os.environ.get("STORAGE_EMULATOR_HOST", "").startswith("http://127.0.0.1")
    assert emulated or os.environ.get("ARANN_GCP_PROJECT"), "eval arann env first (or run arann eval)"
    store = os.environ.get("ARANN_STORE_REF") or rec["store"]
    if not emulated:
        # real GCS: only the bucket an apply placed, never the founding's local bucket NAME on real GCS
        # never the LOCAL bucket's name on real GCS (a founding made straight on GCP names its GCP bucket)
        assert os.environ.get("ARANN_STORE_REF") and store != f"gs://arann-{rec['deployment']}-content", \
            "with no storage emulator, ARANN_STORE_REF must name the placed GCP bucket (run arann eval)"
    words = ov.read_join_keys(rec["operator_vault"], rec["deployment"], rec["vault_identity"])["sr25519_mnemonic"]
    kp = Keypair.create_from_mnemonic(words, ss58_format=42)
    assert kp.ss58_address == rec["custodian_addr"]
    keyrings = rec["keyring_locations"] or [rec["keyring"]]
    ring = KeyRing.load(keyrings[0])
    held = ring.book_uuids()
    bucket = store[len("gs://"):]
    data = Path(FOUNDING).parent
    cfg = default_config("cloud", chain_url=rec["rpc"], cloud_store_ref=store,
                         index_db_path=str(data / "e2e-index.db"), chain_name=rec["deployment"],
                         inventory_book_uuid=held[0])
    chain = dial_substrate(rec["rpc"])
    genesis = chain.rpc_request("chain_getBlockHash", [0])["result"]      # unconditional: never skipped
    assert genesis == rec["genesis"], (f"the chain at {rec['rpc']} (genesis {genesis}) is not this archive's "
                                       f"(genesis {rec['genesis']}): the founding describes another chain")
    stack = build_stack(cfg, chain_client=chain, keyring=ring, keyring_paths=keyrings,
                        object_store_client=GcsObjectStoreClient(bucket),
                        # the founding's custodian (build plan N2): a born-native one would pass its PQ seed and
                        # marker here; arann's founding is not born-native until N3, so this is from_signer
                        escrow=custodian_escrow_config(kp))
    return {"rec": rec, "kp": kp, "stack": stack, "data": data}


@pytest.fixture(scope="module")
def written(world):
    stack, kp = world["stack"], world["kp"]
    cid, bk = stack.create_book(kp.ss58_address, signer=kp)
    key = stack.mint_book_key(bk)
    # a failed escrow filing does not raise (it waits in escrow_pending): it must not pass silently here
    assert not getattr(stack, "escrow_pending", None), f"the book key's escrow did not file: {stack.escrow_pending}"
    body = f"arann e2e {time.time()}".encode()
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    leaf, root, commit = stack.commit(bk, "/hello.txt", body, cid, key=key, signer=kp, committed_at=now)
    return {"cid": cid, "bk": bk, "key": key, "body": body, "leaf": leaf, "root": root}


def test_the_document_reads_back(world, written):
    got = world["stack"].retrieve(written["bk"], "/hello.txt", written["cid"], key=written["key"])
    assert got == written["body"]


def test_the_chain_anchors_the_same_root(world, written):
    assert world["stack"].mnembook.channel_custodian_metadata(written["cid"]) == written["root"]


def test_the_index_serves_the_root_once_the_watcher_projects_it(written):
    deadline = time.monotonic() + 90
    last = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{INDEX}/books/{written['bk']}/root_kuri", timeout=5) as r:
                last = json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = e.code
        if isinstance(last, dict) and written["root"] in json.dumps(last):
            return
        time.sleep(3)
    pytest.fail(f"the index never served root {written['root']} (last answer: {last})")


def test_the_media_server_serves_the_sealed_bytes(world, written):
    from content.store import blake3_kuri
    from index.capability import CapabilityMinter
    key_hex = (world["data"] / "secrets" / "capability-key").read_text().strip()
    cap = CapabilityMinter(bytes.fromhex(key_hex)).mint(written["bk"], written["leaf"], ttl_seconds=120)
    req = urllib.request.Request(f"{MEDIA}/{written['bk']}/objects/x", headers={"x-mnem-capability": cap})
    with urllib.request.urlopen(req, timeout=10) as r:          # follows the media server's redirect
        sealed = r.read()
    assert blake3_kuri(sealed) == written["leaf"]
    forged = CapabilityMinter(b"\x00" * 32).mint(written["bk"], written["leaf"], ttl_seconds=120)
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(urllib.request.Request(f"{MEDIA}/{written['bk']}/objects/x",
                                                      headers={"x-mnem-capability": forged}), timeout=10)
    assert e.value.code == 403


def test_the_processor_is_healthy():
    with urllib.request.urlopen(f"{PROCESSOR}/healthz", timeout=5) as r:
        assert json.loads(r.read())["status"] == "ok"

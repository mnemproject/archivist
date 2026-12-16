"""PROOF: on the kilai lane, a seated actant can file a governance request in ANOTHER address's name.

`ops/file-request-kilai.py` sets `requester = signer.ss58_address`, but only the honest client does that.
The actant holds the request book's content key and an actant seat, so it can stage any request leaf.
The chain ACL admits it (it is an actant), the delta anchor lands it, and the request book then lists a
`pending` grant whose `requester` (the address custodian-session's approve path grants TO) is an address
that never asked.

The one record that still names the real filer is the landed COMMIT: `build_commit` signs it with the
anchoring key, and its `documents[]` row pins the leaf's (path, kuri) with `change == "added"` — the
signed record that this commit FILED the path, in this book. That is the evidence the
custodian's REQUESTER BINDING checks before it acts for `requester` (mnem-cloud
`services/custodian-session/src/custodian_session/requester_binding.py`). So this test is also the
archivist-side pin that the evidence keeps existing: a kilai push that stopped signing its commit, or
stopped recording the leaf in `documents[]`, would leave every kilai-filed request unapprovable.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from substrateinterface import Keypair  # noqa: E402

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.commit import verify_commit_signature  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402
from physical.requests import REQUEST_YTYPE, build_request, shard_path  # noqa: E402

T1, T2 = "2026-11-26T10:00:00Z", "2026-11-26T11:00:00Z"
KEY = generate_key()
REQ_CH, REQ_BOOK = 4, "REQBK"
ATTACKER = Keypair.create_from_uri("//kilai-forgery-attacker")
VICTIM = Keypair.create_from_uri("//kilai-forgery-victim").ss58_address


def _verify(address, message, sig_hex):
    return Keypair(ss58_address=address).verify(message, bytes.fromhex(sig_hex))


def test_a_seated_actant_files_a_grant_in_another_addresses_name(tmp_path):
    chain = MetariumFake()
    chain.actants[REQ_CH] = {"cust", ATTACKER.ss58_address}
    chain.arikuris[REQ_CH], chain.locked_by[REQ_CH] = set(), None
    cfg = default_config("local", storage_dir=str(tmp_path / "origin"), index_db_path=str(tmp_path / "o.db"),
                         inventory_channel_id=REQ_CH)
    ostack = build_stack(cfg, chain_client=chain, content_key=KEY)
    reqbook = PrincipalBook(Archiver(ostack.book_store(REQ_BOOK), ostack.mnembook), channel_id=REQ_CH,
                            book_uuid=REQ_BOOK, key=KEY, repository=ostack.repository)
    reqbook.define_request_type(signer="cust", committed_at=T1)

    # The attacker's own worktree, exactly the lane `file_via_kilai` drives, minus the honest requester line.
    from content.store import CachingProxyBackend, LocalDirBackend
    factory = lambda bu: CachingProxyBackend(                              # noqa: E731
        LocalDirBackend(str(tmp_path / "cache" / bu)), ostack.book_store(bu).backend)
    lcfg = default_config("local", storage_dir=str(tmp_path / "fork"), index_db_path=str(tmp_path / "f.db"),
                          inventory_channel_id=REQ_CH)
    local = build_stack(lcfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)
    kl = KilaiLocal.clone(origin_book_uuid=REQ_BOOK, origin_channel_id=REQ_CH, origin_stack=ostack,
                          local_stack=local, key=KEY, project_path=str(tmp_path / "p.json"),
                          signer=ATTACKER, shallow=True)
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    path = shard_path(T2, forged["uuid"])
    kl.stage(path, canonical_json(forged).encode(), recorded_at=T2, ytype=REQUEST_YTYPE,
             load=_request_type_resolver())
    res = kl.push_shallow(signer=ATTACKER, committed_at=T2)

    # 1. Nothing refused it: the leaf is on origin, pending, naming the victim as the grantee.
    assert res.kind == "fast_forward"
    assert chain.custodian_metadata[REQ_CH] == res.origin_root          # the chain took the anchor
    listed = json.loads(kl.read_shallow(path, root=res.origin_root))   # origin's tree, at the anchored root
    assert listed["status"] == "pending" and listed["requester"] == VICTIM

    # 2. The landed commit still names the real filer, verifiably, and pins this leaf.
    commit = json.loads(ostack.book_store(REQ_BOOK).get(res.commit_kuri))
    assert verify_commit_signature(commit, _verify) is True
    assert commit["signer"] == ATTACKER.ss58_address != VICTIM
    (row,) = [d for d in commit.get("documents") or () if d.get("path") == path]
    # ...as the FILING of that path: `change` is inside the signed commit, and only an `added` row binds (a
    # re-file is `modified`, and the index stamp naming the filing commit is pusher-written, so untrusted).
    assert row["change"] == "added"
    # ...in THIS book: the signed uuid is a function of (book, seq), so a commit from elsewhere is told apart.
    from uuid import uuid5
    from content.commit import _COMMIT_UUID_NAMESPACE
    assert commit["uuid"] == str(uuid5(_COMMIT_UUID_NAMESPACE, f"{REQ_BOOK}:commit:{commit['seq']}"))
    # ...at the kuri of the stored leaf itself: the bytes there unseal to the forged request. This is the
    # (path, kuri) pair the binding compares against the index row and the leaf it re-reads.
    from content.archiver import _context
    from content.crypto import unseal
    sealed = bytes(ostack.book_store(REQ_BOOK).get(row["kuri"]))
    assert json.loads(unseal(sealed, KEY, context=_context(REQ_CH))) == listed


def _request_type_resolver():
    """The resolver `ops/file-request-kilai.py` hands kilai's gate (book-local `request` type)."""
    from content.schema import _load, ytype_name
    from physical.requests import REQUEST_LOCAL_TYPE
    return lambda name: REQUEST_LOCAL_TYPE if ytype_name(name) == "request" else _load(ytype_name(name))

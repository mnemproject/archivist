"""The autoapprover does not act on a kilai-forged request — end to end over the real kilai lane.

`tests/test_kilai_request_requester_forgery.py` proves a seated actant can stage a request leaf naming
ANOTHER address as `requester`. The autoapprover auto-executes `grant_read` (a grant TO the requester) and
`grant_balance` (a transfer to `target`, on the requester's policy) with no human in between, so before
this binding a forged leaf was simply carried out. These tests file the leaves the way an attacker would —
`KilaiLocal.stage` + `push_shallow` from their own worktree — and drive the real `Executor` with the real
`BookRequesterBinding` over the origin's request book and index.

  - a forged grant_read / grant_balance is ROUTED, and the granter / chain submitter is never called;
  - the same leaf filed in the filer's own name IS executed (the binding does not just refuse everything);
  - a custodian re-file of a forged leaf (status advance under the custodian's TRUSTED key) does not
    launder it: the binding reads the index row's `created_commit`, never `changed_commit`;
  - nor does RE-POINTING that stamp: index stamps are pusher-written (any channel actant can re-project the
    book with a commit of its choosing), so an attacker points `created_commit` at the custodian's re-file.
    The signed commit's own `documents[]` row says `modified`, so it is not the filing and binds nothing;
  - a genuine commit written to ANOTHER book does not attest a filing in this one.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "autoapprover"))

import pytest  # noqa: E402
from substrateinterface import Keypair  # noqa: E402

from _metarium_fake import MetariumFake  # noqa: E402

from autoapprover.execute import ExecStatus, Executor  # noqa: E402
from autoapprover.requester_binding import BookRequesterBinding, RequesterUnbound  # noqa: E402
from autoapprover.state import InMemoryStateBook  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.commit import build_commit  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from content.store import CachingProxyBackend, LocalDirBackend  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402
from physical.requests import REQUEST_YTYPE, build_request, shard_path  # noqa: E402

T1, T2, T3 = "2026-11-26T10:00:00Z", "2026-11-26T11:00:00Z", "2026-11-26T12:00:00Z"
REQ_CH, REQ_BOOK = 4, "REQBK"
CUST = Keypair.create_from_uri("//binding-custodian")
ATTACKER = Keypair.create_from_uri("//binding-attacker")
VICTIM = Keypair.create_from_uri("//binding-victim").ss58_address


def _verify(address, message, sig_hex):
    try:
        return Keypair(ss58_address=address).verify(message, bytes.fromhex(sig_hex.removeprefix("0x")))
    except Exception:  # noqa: BLE001
        return False


def _request_type_resolver():
    from content.schema import _load, ytype_name
    from physical.requests import REQUEST_LOCAL_TYPE
    return lambda name: REQUEST_LOCAL_TYPE if ytype_name(name) == "request" else _load(ytype_name(name))


SOME_CH = 77


class _Submitter:
    def __init__(self):
        self.transfers = []

    def transfer_keep_alive(self, target, amount):
        self.transfers.append((target, amount))
        return type("R", (), {"block_hash": "0xtransfer"})()


class _Granter:
    def __init__(self):
        self.grants = []

    def configured_by_service(self, book_uuid):
        return True

    # what the executor asks before any standing grant: SOMEBOOK is an ordinary book, on a channel of its own
    def _channel_for(self, book_uuid):
        return {"SOMEBOOK": SOME_CH}[book_uuid]

    def home_channels(self):
        return set()

    def own_request_books(self):
        return []

    def governs_protected(self, channel, protected):
        return None

    def founding_namespace(self, channel):
        return None

    def index_page(self, channel, book_uuid):
        return None

    def grant_on_book(self, channel, addr, *, tier):
        self.grants.append((channel, addr, tier))

    def register_key_custody(self, book_uuid, *, at):
        return None


class _World:
    """An origin request book on a fake chain, and a filer's kilai worktree pushing into it."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.key = generate_key()
        self.chain = MetariumFake()
        self.chain.actants[REQ_CH] = {CUST.ss58_address, ATTACKER.ss58_address}
        self.chain.arikuris[REQ_CH], self.chain.locked_by[REQ_CH] = set(), None
        cfg = default_config("local", storage_dir=str(tmp_path / "origin"),
                             index_db_path=str(tmp_path / "o.db"), inventory_channel_id=REQ_CH)
        self.ostack = build_stack(cfg, chain_client=self.chain, content_key=self.key)
        self.reqbook = PrincipalBook(Archiver(self.ostack.book_store(REQ_BOOK), self.ostack.mnembook),
                                     channel_id=REQ_CH, book_uuid=REQ_BOOK, key=self.key,
                                     repository=self.ostack.repository)
        self.reqbook.define_request_type(signer=CUST, committed_at=T1)
        self.reqbook.anchor(signer=CUST, committed_at=T1)
        self._n = 0

    def file_via_kilai(self, filer, request, *, at=T2):
        """Stage + push `request` from `filer`'s own worktree (the lane `ops/file-request-kilai.py` drives)."""
        self._n += 1
        tag = f"{self._n}"
        factory = lambda bu: CachingProxyBackend(                          # noqa: E731
            LocalDirBackend(str(self.tmp / f"cache{tag}" / bu)), self.ostack.book_store(bu).backend)
        lcfg = default_config("local", storage_dir=str(self.tmp / f"fork{tag}"),
                              index_db_path=str(self.tmp / f"f{tag}.db"), inventory_channel_id=REQ_CH)
        local = build_stack(lcfg, chain_client=self.chain, content_key=self.key,
                            content_backend_factory=factory)
        kl = KilaiLocal.clone(origin_book_uuid=REQ_BOOK, origin_channel_id=REQ_CH, origin_stack=self.ostack,
                              local_stack=local, key=self.key, project_path=str(self.tmp / f"p{tag}.json"),
                              signer=filer, shallow=True)
        kl.stage(shard_path(request["created_at"], request["uuid"]), canonical_json(request).encode(),
                 recorded_at=at, ytype=REQUEST_YTYPE, load=_request_type_resolver())
        res = kl.push_shallow(signer=filer, committed_at=at)
        assert res.kind == "fast_forward"
        # The lane's follow-on projection, exactly as `ops/kilai.py::_sync_projection` pushes it to the
        # master index: the landed root, with the row facts stamped from the push's own commit. This is
        # the ONLY writer that stamps a kilai-filed leaf (a reader's `load()` projects with no commit).
        from content.index_refresh import row_fact_kwargs
        repo = self.ostack.repository
        rows = kl.projection_rows(res.origin_root, commit_kuri=res.commit_kuri)
        repo.put_book(REQ_BOOK, root_kuri=res.origin_root, paths=rows["upserts"], ytypes=rows["ytypes"],
                      sizes=rows["sizes"], **row_fact_kwargs(repo, rows["ancestry"], rows["commit"]))
        self.reqbook.refresh()

    def pending(self, uuid):
        (req,) = [r for r in self.reqbook.list_requests(status="pending") if r["uuid"] == uuid]
        return req

    def binding(self, trusted=()):
        return BookRequesterBinding(
            self.reqbook, index_row=lambda path: self.ostack.repository.leaf_row(REQ_BOOK, path),
            verify=_verify, trusted_filers={CUST.ss58_address, *trusted})

    def executor(self):
        self.submitter, self.granter = _Submitter(), _Granter()
        return Executor(submitter=self.submitter, granter=self.granter, state=InMemoryStateBook(),
                        configurator_addr=CUST.ss58_address, bind_requester=self.binding(),
                        request_book=self.reqbook)


def _repoint(world, path, commit_kuri):
    """What ANY actant of the request book's channel can do to the master index: `POST
    /books/{book}/projection` is a wholesale `put_book`, which deletes rows it does not list and re-creates
    rows stamped with the commit the PUSHER names. Twice — drop the path, then bring it back stamped with
    `commit_kuri` — and the row's `created_commit` is whatever the attacker chose."""
    repo = world.ostack.repository
    root = repo.root_kuri(REQ_BOOK) if hasattr(repo, "root_kuri") else None
    rows = dict(world.reqbook._tree.leaf_map())
    repo.put_book(REQ_BOOK, root_kuri=root, paths={p: k for p, k in rows.items() if p != path})
    repo.put_book(REQ_BOOK, root_kuri=root, paths=rows, commit={"kuri": commit_kuri, "committed_at": T3})
    assert repo.leaf_row(REQ_BOOK, path)["created_commit"] == commit_kuri


@pytest.fixture
def world(tmp_path):
    return _World(tmp_path)


def test_a_forged_grant_read_is_not_executed(world):
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.file_via_kilai(ATTACKER, forged)
    req = world.pending(forged["uuid"])
    assert req["requester"] == VICTIM                                    # the forgery landed, pending

    res = world.executor().execute(req, at=T2)

    assert res.status is ExecStatus.ROUTE
    assert "filed by " + ATTACKER.ss58_address in res.reason
    assert world.granter.grants == []                                    # nothing was granted to anyone


def test_a_forged_grant_balance_is_not_executed(world):
    # The theft shape: name a victim whose policy auto-approves balance grants, point `target` at yourself.
    forged = build_request("grant_balance", ATTACKER.ss58_address, VICTIM, created_at=T2, amount=10**12)
    world.file_via_kilai(ATTACKER, forged)

    res = world.executor().execute(world.pending(forged["uuid"]), at=T2)

    assert res.status is ExecStatus.ROUTE
    assert "filed by " + ATTACKER.ss58_address in res.reason
    assert world.submitter.transfers == []


def test_a_request_filed_in_ones_own_name_is_executed(world):
    honest = build_request("grant_read", "SOMEBOOK", ATTACKER.ss58_address, created_at=T2)
    world.file_via_kilai(ATTACKER, honest)
    req = world.pending(honest["uuid"])
    assert world.binding()(req) == ATTACKER.ss58_address

    res = world.executor().execute(req, at=T2)

    assert res.status is ExecStatus.IN_PROGRESS
    assert world.granter.grants == [(SOME_CH, ATTACKER.ss58_address, "reader")]


def test_a_custodian_re_file_does_not_launder_a_forged_ask(world):
    """The custodian advances the forged leaf under its own TRUSTED key. The leaf's latest commit is now the
    custodian's (`changed_commit`); the commit that FILED it (`created_commit`) is still the attacker's. A
    binding that read the latest commit would see a trusted signer and the unchanged ask, and bind."""
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.file_via_kilai(ATTACKER, forged)
    world.reqbook.update_request_status(forged["uuid"], "in_progress", created_at=T2, signer=CUST,
                                        committed_at=T3)
    path = shard_path(T2, forged["uuid"])
    row = world.ostack.repository.leaf_row(REQ_BOOK, path)
    assert row["created_commit"] and row["changed_commit"] and row["created_commit"] != row["changed_commit"]
    (refiled,) = [r for r in world.reqbook.list_requests() if r["uuid"] == forged["uuid"]]
    assert refiled["status"] == "in_progress" and refiled["requester"] == VICTIM

    with pytest.raises(RequesterUnbound, match="filed by " + ATTACKER.ss58_address):
        world.binding()(refiled)


def test_an_ask_edited_after_filing_is_refused(world):
    """The requester files a small grant honestly; another actant then re-stages the same path with a
    bigger amount. The path's `created_commit` is the honest one — but it attests a different ask."""
    honest = build_request("grant_balance", ATTACKER.ss58_address, ATTACKER.ss58_address, created_at=T2,
                           amount=1)
    world.file_via_kilai(ATTACKER, honest)
    edited = {**honest, "amount": 10**15}
    world.file_via_kilai(CUST, edited, at=T3)      # any actant can re-stage; CUST is just a second seat

    req = world.pending(honest["uuid"])
    assert req["amount"] == 10**15
    with pytest.raises(RequesterUnbound, match="changed after filing"):
        world.binding()(req)
    assert json.loads(canonical_json(honest)) != req


def test_a_stamp_re_pointed_at_the_custodians_routed_re_file_does_not_launder(world):
    """The console-style laundering: the forged leaf is routed (re-filed under the custodian's TRUSTED key,
    ask unchanged), then the attacker re-projects the index so `created_commit` names that re-file. Signer
    trusted, path attested at the leaf's kuri, ask equal — and still refused: the signed row is `modified`."""
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.file_via_kilai(ATTACKER, forged)
    world.reqbook.update_request_status(forged["uuid"], "routed", created_at=T2, signer=CUST, committed_at=T3)
    path = shard_path(T2, forged["uuid"])
    refile_commit = world.ostack.repository.leaf_row(REQ_BOOK, path)["changed_commit"]
    _repoint(world, path, refile_commit)
    (refiled,) = [r for r in world.reqbook.list_requests() if r["uuid"] == forged["uuid"]]
    assert refiled["status"] == "routed" and refiled["requester"] == VICTIM

    with pytest.raises(RequesterUnbound, match="does not attest FILING"):
        world.binding()(refiled)


def test_a_re_staged_pending_leaf_with_a_re_pointed_stamp_is_not_executed(world):
    """The autoapprover shape of the same attack: after the custodian routes the forgery, the attacker
    re-stages it as `pending` (same ask) and re-points the stamp at the trusted re-file. The loop routes it
    to a human and grants nothing."""
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.file_via_kilai(ATTACKER, forged)
    world.reqbook.update_request_status(forged["uuid"], "routed", created_at=T2, signer=CUST, committed_at=T3)
    path = shard_path(T2, forged["uuid"])
    refile_commit = world.ostack.repository.leaf_row(REQ_BOOK, path)["changed_commit"]
    world.file_via_kilai(ATTACKER, {**forged}, at="2026-11-26T13:00:00Z")
    _repoint(world, path, refile_commit)

    res = world.executor().execute(world.pending(forged["uuid"]), at=T3)

    assert res.status is ExecStatus.ROUTE and "does not attest FILING" in res.reason
    assert world.granter.grants == []


def _trusted_filing_commit(world, path, *, book):
    """A commit the custodian (TRUSTED) really signed, filing `path` at the leaf's current kuri as `added`,
    in `book`, stored where the binding fetches commits (any actant can land arbitrary blobs there)."""
    c = build_commit(seq=1, from_root=None, to_root="blake3://" + "0" * 64, previous_commit_kuri=None,
                     documents=[{"path": path, "kuri": world.reqbook._tree.leaf_map()[path], "change": "added"}],
                     changed=[], committed_at=T3, book=book, signer=CUST)
    return world.reqbook.archiver.store.put(canonical_json(c).encode())


def test_a_commit_written_to_another_book_does_not_attest_a_filing_here(world):
    forged = build_request("grant_read", "SOMEBOOK", VICTIM, created_at=T2)
    world.file_via_kilai(ATTACKER, forged)
    path = shard_path(T2, forged["uuid"])
    _repoint(world, path, _trusted_filing_commit(world, path, book="SOMEOTHERBOOK"))

    with pytest.raises(RequesterUnbound, match="not written to this request book"):
        world.binding()(world.pending(forged["uuid"]))
    # the control: the very same commit, written to THIS book, is a trusted filing — only the book differs
    _repoint(world, path, _trusted_filing_commit(world, path, book=REQ_BOOK))
    assert world.binding()(world.pending(forged["uuid"])) == CUST.ss58_address

"""A node-less CLONE over the keyless relay — the read side of the kilai-relay path.

`RelayMnembook` was built for the ANCHOR (a push): the reads it backed were the ones an anchor makes.
A CLONE reads MORE, and every read it makes that the relay does not expose falls through `_NoNode` and
raises. Driven live against the mnembyte tenant, `ops/kilai.py clone` died there.

This drives the REAL `KilaiLocal.clone` — no method-was-called mock — with both stacks' chain surface a
`RelayMnembook` over a fake relay transport that is itself backed by the faithful `MetariumFake`: a GET
serves the fake's storage, a POST dispatches the signed call into it. So the clone's reads and its
commit-thread lock behave as they do on the chain, and the assertion is the deliverable: the local
worktree ends up holding origin's branch and its leaves.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content import navigate  # noqa: E402
from content.kilai import KilaiLocal  # noqa: E402
from mnembook.relay_client import RelayMnembook  # noqa: E402

T1 = "2026-07-06T10:00:00Z"
OP = "5OperatorAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
AUTHOR = {"address": OP, "authored_at": T1}
KEY = generate_key()
CID = 1
BOOK = "BK"


class FakeKeypair:
    ss58_address = OP

    def sign(self, payload):
        return bytes(64)


class RelayOverFake:
    """The relay's HTTP surface, served out of a `MetariumFake`. GETs mirror the endpoints
    `chain_relay.app` exposes (one handler per path — no generic query passthrough); POSTs dispatch the
    prepared call into the fake so the commit-thread lock, the CAS and the actant gate are all real."""

    def __init__(self, chain):
        self.chain = chain
        self.gets = []
        self.posts = []      # every submitted call name — so a test can assert what the clone did NOT do

    def get(self, url):
        self.gets.append(url)
        path, _, qs = url.partition("?")
        params = dict(p.split("=", 1) for p in qs.split("&") if "=" in p)
        cid = int(params.get("channel", CID))
        if path.endswith("/chain/signing-context"):
            return {"genesis": "0xGENESIS_FAKE", "spec_version": 105, "transaction_version": 1}
        if path.endswith("/chain/channel-metadata"):
            return {"channel": cid, "root_kuri": self.chain.custodian_metadata.get(cid)}
        if path.endswith("/chain/commit-policy"):
            return {"policy": {"granularity": "AdHoc", "authorized_committer": None,
                               "max_anchor_lag": None}}
        if path.endswith("/chain/commit-thread"):
            return {"channel": cid, "latest_commit_kuri": self.chain.latest_commit.get(cid),
                    "latest_commit_size": self.chain.latest_commit_size.get(cid, 0)}
        if path.endswith("/chain/functional-metadata"):
            return {"channel": cid, "functional_metadata": self.chain.functional_metadata.get(cid)}
        raise AssertionError(f"the relay serves no such endpoint: {path}")

    def post(self, url, body):
        if isinstance(body, dict) and body.get("call"):
            self.posts.append(str(body["call"]))
        if url.endswith("/chain/prepare"):
            return {"payload_hex": "0xPAYLOAD", "nonce": 0, "era": None, "tip": 0}
        if url.endswith("/chain/submit-prepared"):
            call = {"fn": body["call"], "params": dict(body.get("params") or {})}
            if body.get("sudo"):
                call = {"fn": "sudo", "params": {"call": call}}
            r = self.chain.submit_extrinsic({"call": call, "by": body["address"]})
            return {"success": bool(r.is_success), "error": r.error_message, "block_hash": "0xB",
                    "extrinsic_hash": "0xE", "block_number": 1,
                    "events": [e.value for e in r.triggered_events]}
        raise AssertionError(f"the relay serves no such endpoint: {url}")


def _stack(tmp_path, name, *, chain=None, mnembook=None, storage_dir=None):
    cfg = default_config("local", storage_dir=storage_dir or str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID,
                         inventory_book_uuid=BOOK)
    return build_stack(cfg, chain_client=chain, mnembook=mnembook, content_key=KEY)


@pytest.fixture
def origin(tmp_path):
    """An origin codebook that exists on the (fake) chain: one branch, two leaves, anchored."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op", OP}, set(), None
    chain.custodian[CID] = "op"
    store_dir = str(tmp_path / "origin-store")
    s = _stack(tmp_path, "origin", chain=chain, storage_dir=store_dir)
    s.vcs_init(BOOK, CID, key=KEY, signer="op", committed_at=T1)
    s.commit(BOOK, "/worktrees/main/docs/a.txt", b"alpha", CID, key=KEY, signer="op", committed_at=T1)
    s.commit(BOOK, "/worktrees/main/docs/b.txt", b"beta", CID, key=KEY, signer="op", committed_at=T1)
    s.vcs_commit(BOOK, CID, "main", "c1", key=KEY, signer="op", author=AUTHOR, committed_at=T1)
    return chain, store_dir


def _relay_stacks(tmp_path, chain, store_dir):
    """What a node-less operator actually holds: BOTH stacks' chain surface is the relay client. The
    origin stack's store stands in for the media gateway (the same bytes, reached without a node)."""
    fake = RelayOverFake(chain)
    relay = RelayMnembook("https://relay.test", keypair=FakeKeypair(),
                          http_get=fake.get, http_post=fake.post)
    origin_stack = _stack(tmp_path, "origin-relay", mnembook=relay, storage_dir=store_dir)
    local_stack = _stack(tmp_path, "local", mnembook=relay)
    return fake, relay, origin_stack, local_stack


def test_a_node_less_clone_completes_over_the_relay(tmp_path, origin):
    chain, store_dir = origin
    fake, relay, origin_stack, local_stack = _relay_stacks(tmp_path, chain, store_dir)

    kl = KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=local_stack, key=KEY,
                          project_path=str(tmp_path / "clone-project.json"), signer=FakeKeypair())

    # the worktree is a REAL clone: origin's anchored root, its branch, and its leaf bytes.
    assert kl.root_kuri == chain.custodian_metadata[CID]
    assert kl.branches() == ["main"]
    paths = dict(kl.book.walk())
    assert "/worktrees/main/docs/a.txt" in paths and "/worktrees/main/docs/b.txt" in paths
    assert kl.read("main", "docs/a.txt") == b"alpha"
    assert kl.read("main", "docs/b.txt") == b"beta"

    # ...and it checks out to a real source directory — the whole clone-to-build-context path, node-less.
    src = str(tmp_path / "src")
    kl.checkout("main", src)
    with open(os.path.join(src, "docs/a.txt"), "rb") as f:
        assert f.read() == b"alpha"


def test_the_clone_reaches_the_relays_functional_metadata_endpoint(tmp_path, origin):
    """REACHABILITY: the new client method is not merely defined — the clone path calls it, and it
    goes out over the relay's own endpoint."""
    chain, store_dir = origin
    fake, relay, origin_stack, local_stack = _relay_stacks(tmp_path, chain, store_dir)
    KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=origin_stack,
                     local_stack=local_stack, key=KEY,
                     project_path=str(tmp_path / "clone-project.json"), signer=FakeKeypair())
    assert any("/chain/functional-metadata" in u for u in fake.gets)


def test_an_unbacked_read_still_fails_loud(tmp_path):
    """`_NoNode` stays as it is: every read NOT added keeps naming itself instead of answering wrong."""
    from mnembook.client import ChainError

    relay = RelayMnembook("https://relay.test", keypair=FakeKeypair(),
                          http_get=lambda u: {}, http_post=lambda u, b: {})
    with pytest.raises(ChainError, match="the relay does not expose"):
        relay.channel_actants(CID)
    with pytest.raises(ChainError, match="the relay does not expose"):
        relay.list_arikuris(CID)


def test_a_clone_takes_NO_commit_lock_on_the_origin(tmp_path, origin):
    """A clone READS. It must not hold the origin's write lock while it does.

    It used to: the non-GCS fallback was `Stack.replicate_book`, which takes the channel's commit-thread
    lock "for the whole copy" by design (it exists for a deliberate freeze). So cloning a codebook BLOCKED
    WRITES to it throughout — and `replicate_book`'s own docstring notes a crash mid-copy leaves a STUCK
    lock, recoverable only with a SUDO force-release, so a timed-out clone wedged the book.

    Nothing was protected by it. A clone pins a ROOT KURI, and under a content address every object is
    immutable: a concurrent writer produces NEW objects under a NEW root and cannot alter this closure.

    Asserted through the CHAIN SURFACE, so it stays true however the transfer is implemented — the fake
    dispatches the real lock extrinsic, so a lock would show up here."""
    chain, store_dir = origin
    fake, relay, origin_stack, local_stack = _relay_stacks(tmp_path, chain, store_dir)

    # `RelayOverFake` records submitted calls itself. Two earlier versions of this failed to observe
    # anything: the first guarded on `hasattr(fake, "posts")` when the fake had only `gets`, so the
    # assertion ran over an empty list; the second wrapped `fake.post` AFTER `_relay_stacks` had already
    # passed `http_post=fake.post` into the relay, which keeps that bound method — so the wrapper was
    # never called. Both passed while the clone took the lock.
    kl = KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=local_stack, key=KEY,
                          project_path=str(tmp_path / "clone-project.json"), signer=FakeKeypair())
    assert kl.root_kuri == chain.custodian_metadata[CID], "positive control: the clone really ran"

    lock_calls = [c for c in fake.posts if "commit_thread" in c]
    assert lock_calls == [], f"the clone touched the commit-thread lock: {lock_calls}"
    # …and the lock is genuinely FREE afterwards, not merely un-mentioned: taking it must succeed.
    relay.request_commit_lock(CID, signer=FakeKeypair())
    relay.release_commit_lock(CID, signer=FakeKeypair())


def test_the_clone_PORTS_the_channel_config_blob_into_the_local_store(tmp_path, origin):
    """The port's COPY half, executed — not merely present.

    `channel_config` is an arikuri published to the channel's functional_metadata. It is NOT reachable
    from `root_kuri`, so no tree walk carries it, and a replica that cannot read it crashes on an absent
    blob at startup rather than degrading (`physical.channel_config.read_channel_config`).
    `replicate_book` threaded it into its copy set; dropping that call dropped the config with it.

    The endpoint test above only proves the clone ASKS for the pointer. In that fixture the fake chain
    publishes no functional_metadata, so the pointer comes back None and the `copy_missing` beneath it
    never runs — the copy could be reversed, or deleted, with every suite still green. This publishes a
    real blob and asserts it ARRIVES, which is the only form of the claim that means anything."""
    chain, store_dir = origin
    fake, relay, origin_stack, local_stack = _relay_stacks(tmp_path, chain, store_dir)

    # publish a config blob into the ORIGIN store and point the channel's functional_metadata at it
    config = b'{"index_endpoint":"https://index.test","media_endpoint":"https://media.test"}'
    config_kuri = origin_stack.book_store(BOOK).put(config)
    chain.functional_metadata[CID] = config_kuri

    kl = KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=origin_stack,
                          local_stack=local_stack, key=KEY,
                          project_path=str(tmp_path / "clone-project.json"), signer=FakeKeypair())
    assert kl.root_kuri == chain.custodian_metadata[CID], "positive control: the clone really ran"

    local = local_stack.book_store(BOOK)
    assert local.has(config_kuri), "the channel_config blob never reached the local store"
    assert bytes(local.get(config_kuri)) == config, "it arrived, but not as the bytes that were published"

    # …and it is genuinely OUTSIDE the tree closure, which is why no walk can be relied on to carry it
    closure = {kuri for _k, _p, kuri, *_r in navigate.tree_entries(origin_stack.book_store(BOOK),
                                                                   chain.custodian_metadata[CID])}
    assert config_kuri not in closure, "the fixture no longer exercises an out-of-closure blob"

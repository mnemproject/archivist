"""autoapprover.live.{KeyDeliverer,CapabilityDeliverer} — the two chain-facing yObj write paths.

Exercises the REAL `live.py` classes over a REAL `content.Databook` (temp store + a chain fake) — not a
hand-rolled book stub. Proves the whole public-surface delivery path: the book-local type is registered on
first delivery, the filed leaf carries `ytype_version` (base 4.0.0 / YIP-0026), and — the F2 guarantee —
the type-def leaf rides the SAME anchor's commit `documents` as the payload leaf (audit completeness),
tracked by the book's own changelog rather than a caller poking `_pending`.
"""
import json

import pytest

from autoapprover.live import CapabilityDeliverer, KeyDeliverer
from content.archiver import Archiver
from content.book_id import book_uuid as canonical_book_uuid
from content.book_local_types import local_type_path
from content.databook import Databook
from content.keywrap import generate_recipient_keypair
from content.store import ContentStore, LocalDirBackend

OPERATOR = "5Operator"
PC = 10
BOOK = "the-granted-book-uuid"
NOW = "2026-07-20T00:00:00Z"
KEY = b"k" * 32
GENESIS = "0xgenesis"
CUSTODIAN = "custodian-signer"
CH1 = 1
SEAT_REGISTRY = {"custodian_principal_book": canonical_book_uuid(GENESIS, CH1), "custodian_principal_channel": CH1}


def _principal(enc_pub_hex, *, address=OPERATOR):
    return {"ytype": "/ytypes/principal/", "principal_id": "pid-op", "enc_key": enc_pub_hex,
            "proof": [{"signed_by": address, "signature": f"sig-{address}"}]}


def _verify(addr, msg, sig):
    return sig == f"sig-{addr}"


class _ChainedMnembook:
    """The minimal arikuris + CAS + commit-head surface a Databook.anchor needs, plus the
    PrincipalChannelOf / genesis reads the deliverers resolve through."""

    def __init__(self):
        self.arikuris = {}
        self.root = None
        self.head = None
        self.size = 0
        self.locked = None

    # --- arikuris + anchor surface ---
    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        if idempotent and kuri in self.arikuris.get(channel_id, []):
            return
        self.arikuris.setdefault(channel_id, []).append(kuri)

    def list_arikuris(self, channel_id):
        return list(self.arikuris.get(channel_id, []))

    def has_arikuri(self, kuri, channel_id):
        return kuri in self.arikuris.get(channel_id, [])

    def channel_custodian_metadata(self, channel_id):
        return self.root

    def channel_commit_head(self, channel_id):
        return self.head

    def channel_commit_size(self, channel_id):
        return self.size

    def request_commit_lock(self, channel_id, *, signer):
        assert self.locked is None, "commit thread already locked"
        self.locked = signer

    def release_commit_lock(self, channel_id, *, signer):
        self.locked = None

    def update_custodian_metadata(self, channel_id, *, from_kuri, to_kuri, commit_kuri,
                                  commit_receipt=None, commit_size=0, release_lock=False, signer=None):
        assert from_kuri == (self.root or ""), "stale CAS base"
        self.root, self.head, self.size = to_kuri, commit_kuri, commit_size
        if release_lock:
            self.locked = None

    # --- principal resolution the deliverers use ---
    def principal_channel_of(self, addr):
        return PC if addr == OPERATOR else None

    def genesis_hash(self):
        return GENESIS

    # --- the ACL the seating-record check reads: the custodian configures ch1 and the operator's book, which
    #     only the operator writes ---
    def channel_configurator_of(self, channel_id):
        return CUSTODIAN

    def channel_actants(self, channel_id):
        return [OPERATOR] if channel_id == PC else [CUSTODIAN]

    def channel_listeners(self, channel_id):
        return [OPERATOR] if channel_id == PC else []


class _Ch1:
    """The custodian's ch1 principal book as the seating-record reader sees it: the operator's seat leaf."""

    def __init__(self, leaves):
        self.leaves = leaves

    def load(self, _root):
        pass

    def has_path(self, path):
        return path in self.leaves

    def retrieve(self, path):
        return json.dumps(self.leaves[path]).encode()


class _Stack:
    """A real Databook opener + the key/chain seams the deliverers call. `conversation_book` returns the
    ONE operator principal book (seeded with a principal + anchored) so a delivery loads its real root — and
    the custodian's ch1 book, holding the operator's seat (the record the delivery checks)."""

    def __init__(self, store_dir):
        from physical.app_role import MEMBERS_FOLDER, build_operator_seat, operator_seat_uuid
        from physical.inventory import _uuid_shard
        self.mnembook = _ChainedMnembook()
        self._archiver = Archiver(ContentStore(LocalDirBackend(str(store_dir))), self.mnembook)
        self.book = Databook(self._archiver, channel_id=PC, book_uuid="op-book", key=KEY)
        self.seat = build_operator_seat(OPERATOR, "writer", PC, seated_at=NOW)
        self.ch1 = _Ch1({_uuid_shard(f"{MEMBERS_FOLDER}/active", operator_seat_uuid(OPERATOR)): self.seat})

    def seed_principal(self, principal_leaf):
        # setup only (a test fixture): file the principal via the tree + anchor, so the deliverer's
        # `channel_custodian_metadata` read + `book.load(root)` resolve a real anchored book. At its FIXED path
        # — the leaf join_accept files, the only one a delivery reads.
        from custodian_toolbox.seat_record import recorded_principal_path
        self.book._tree.file(recorded_principal_path(OPERATOR),
                             json.dumps(principal_leaf, sort_keys=True).encode(),
                             key=KEY, signer="s", ytype="/ytypes/principal/")
        self.book.anchor(signer="s", committed_at=NOW)

    def key_for(self, book_uuid):
        return KEY

    def conversation_book(self, book_uuid, channel_id, *, key=None):
        return self.ch1 if channel_id == CH1 else self.book


def _latest_commit(stack):
    return json.loads(stack._archiver.store.get(stack.mnembook.head))


def _make(cls, tmp_path, enc_pub_hex, **kwargs):
    stack = _Stack(tmp_path)
    stack.seed_principal(_principal(enc_pub_hex))
    if cls is KeyDeliverer:
        kwargs.setdefault("seat_registry", SEAT_REGISTRY)
    return cls(stack, "custodian-signer", verify=_verify, **kwargs), stack


def test_key_deliverer_files_public_grants_and_typedef_rides_the_anchor(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())

    assert deliverer.try_deliver(BOOK, OPERATOR) is True

    path = f"/keyring/{BOOK}.yobj"
    grants = json.loads(stack.book.read_public(path))          # PUBLIC leaf — raw, no book-key unseal
    assert grants["ytype"] == "/ytypes/keygrants/"
    assert grants["ytype_version"] == "1.2.0"                  # the single gate stamped it (B10 bump)
    assert grants["uuid"] == BOOK and enc_pub.hex() in grants["grants"]
    assert grants["purpose"] == "content-key"                  # B10: the vault content-key vocabulary

    # F2: the type-def leaf rides the SAME anchor's commit documents as the grants leaf.
    docs = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("keygrants") in docs and path in docs

    # a second delivery must NOT re-define the type — its commit carries only the re-filed grants leaf.
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    docs2 = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("keygrants") not in docs2 and path in docs2


def test_a_delivered_key_runs_the_service_catch_up_hook_and_its_failure_changes_nothing(tmp_path):
    """Namespaces-and-services §4: when the custodian answers a key request it also catches the actant up on the
    services under that seat. The hook gets (book, requester) once the key has landed and read back; one that
    raises never turns the delivery into a failure."""
    _priv, enc_pub = generate_recipient_keypair()
    seen = []
    deliverer, _stack = _make(KeyDeliverer, tmp_path, enc_pub.hex(), after_delivered=lambda b, r: seen.append((b, r)))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True and seen == [(BOOK, OPERATOR)]

    def boom(b, r):
        raise RuntimeError("catch-up failed")
    deliverer, _stack = _make(KeyDeliverer, tmp_path / "b", enc_pub.hex(), after_delivered=boom)
    assert deliverer.try_deliver(BOOK, OPERATOR) is True


def test_a_key_that_is_not_delivered_runs_no_catch_up(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    seen = []
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex(), after_delivered=lambda b, r: seen.append(b))
    deliverer._existing_grants = lambda book, book_uuid: None       # nothing reads back: the delivery reports False
    assert deliverer.try_deliver(BOOK, OPERATOR) is False and seen == []


def test_key_deliverer_files_the_role_labelled_grouped_leaf_when_resolvers_are_wired(tmp_path):
    """B10: with `role_of` / `project_uuid_of` wired, the grants leaf is filed at the role-labelled,
    project-grouped path — and at ONLY that path, no flat twin left behind — and a re-delivery reads the
    SAME grouped leaf back to EXTEND it, proving both the write path and the read-before-extend."""
    from content.keygrants import flat_keyring_leaf_path, keyring_leaf_path

    PROJ = "d76585ea-1111-4000-8000-000000000000"
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex(),
                             role_of=lambda _b, _r: "writer", project_uuid_of=lambda _b: PROJ)

    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    grouped = keyring_leaf_path("writer", PROJ, BOOK)
    grants = json.loads(stack.book.read_public(grouped))       # PUBLIC leaf at the GROUPED path
    assert grants["ytype"] == "/ytypes/keygrants/" and grants["purpose"] == "content-key"
    assert grants["uuid"] == BOOK and enc_pub.hex() in grants["grants"]
    assert grouped in {d["path"] for d in _latest_commit(stack)["documents"]}
    # the grouped write is the ONLY home this delivery created — no flat twin (F1: two homes for one book is
    # exactly the state that used to strand a grant, so a single-writer delivery must not create one).
    assert flat_keyring_leaf_path(BOOK) not in {p for p, _k in stack.book.walk()}

    # a re-delivery reads the SAME grouped leaf back and re-files it in place — the type-def does NOT ride
    # the second commit (already registered), only the re-filed grouped leaf.
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    docs2 = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert grouped in docs2 and local_type_path("keygrants") not in docs2
    assert enc_pub.hex() in json.loads(stack.book.read_public(grouped))["grants"]


def test_a_console_hand_redelivery_after_a_key_rotation_stays_readable(tmp_path):
    """F1, THE REPRODUCTION, now the guarantee. Two writers file two homes for the same book, which is the
    live #411 idempotent-adopt ordering:

      1. the LOOP path (label resolvers wired) delivers → the GROUPED leaf, sealed to enc_key k1;
      2. the recipient's `enc_key` rotates to k2;
      3. mnem-cloud's CONSOLE hand re-delivers — `KeyDeliverer(stack, signer, verify=…)`, NO resolvers
         (services/mnem-toolbox/src/mnem_toolbox/app.py) → the FLAT leaf, sealed to k2.

    The two leaves genuinely diverge (asserted below), so under a reader that PREFERS one layout the rotated
    recipient's grant is invisible and `unwrap_content_key` raises — while step 3 returned True. Merging is
    what makes it readable: the guest recovers the content key from the pair, whichever home holds their
    entry."""
    from content.keygrants import (KEYRING_FOLDER, flat_keyring_leaf_path, keyring_leaf_path, merge_grants,
                                   select_grants_paths, unwrap_content_key)

    PROJ = "d76585ea-1111-4000-8000-000000000000"
    _k1_priv, k1_pub = generate_recipient_keypair()
    loop, stack = _make(KeyDeliverer, tmp_path, k1_pub.hex(),
                        role_of=lambda _b, _r: "writer", project_uuid_of=lambda _b: PROJ)
    assert loop.try_deliver(BOOK, OPERATOR) is True

    # the recipient rotates their enc_key, then the console hand (no resolvers) re-delivers
    k2_priv, k2_pub = generate_recipient_keypair()
    stack.seed_principal(_principal(k2_pub.hex()))
    console = KeyDeliverer(stack, "custodian-signer", verify=_verify, seat_registry=SEAT_REGISTRY)
    assert console.try_deliver(BOOK, OPERATOR) is True

    grouped, flat = keyring_leaf_path("writer", PROJ, BOOK), flat_keyring_leaf_path(BOOK)
    grouped_leaf = json.loads(stack.book.read_public(grouped))
    flat_leaf = json.loads(stack.book.read_public(flat))
    # THE DIVERGENCE IS REAL: the grouped leaf (written before the rotation) does NOT carry k2. So a reader
    # that prefers the grouped leaf sees no grant for the rotated key — the F1 failure, made observable.
    assert k2_pub.hex() not in grouped_leaf["grants"]
    assert k2_pub.hex() in flat_leaf["grants"]

    # the READERS' resolution takes both homes and merges → the rotated recipient recovers the content key.
    candidates = [p for p, _k in stack.book.walk()
                  if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
    chosen = select_grants_paths(candidates, BOOK)
    assert set(chosen) == {flat, grouped}
    merged = merge_grants([json.loads(stack.book.read_public(p)) for p in chosen], BOOK)
    assert unwrap_content_key(merged, k2_priv, k2_pub) == KEY


def test_the_extend_base_is_the_merge_of_every_leaf_not_one_of_them(tmp_path):
    """Read-before-extend must merge, because a delivery REWRITES its whole leaf: whatever the extend base
    misses is DESTROYED, not merely shadowed. Sequence (console first this time, so the flat leaf is the
    stale one):

      1. console hand, no resolvers → FLAT = {k1}
      2. rotate to k2, loop path → GROUPED = base{k1} + k2
      3. rotate to k3, loop path → GROUPED rewritten = base + k3

    At step 3 the base must be flat ∪ grouped = {k1, k2}. An extend base of just ONE leaf — e.g. the flat
    one, still {k1} — rewrites the grouped leaf as {k1, k3} and k2 is gone from the book entirely. All three
    recipients must recover the content key afterwards."""
    from content.keygrants import (KEYRING_FOLDER, merge_grants, select_grants_paths, unwrap_content_key)

    PROJ = "d76585ea-1111-4000-8000-000000000000"
    k1_priv, k1_pub = generate_recipient_keypair()
    console, stack = _make(KeyDeliverer, tmp_path, k1_pub.hex())          # no resolvers → flat
    assert console.try_deliver(BOOK, OPERATOR) is True

    loop = KeyDeliverer(stack, "custodian-signer", verify=_verify, seat_registry=SEAT_REGISTRY,
                        role_of=lambda _b, _r: "writer", project_uuid_of=lambda _b: PROJ)
    keys = [(k1_priv, k1_pub)]
    for _ in range(2):                                                   # two rotations, two loop writes
        priv, pub = generate_recipient_keypair()
        stack.seed_principal(_principal(pub.hex()))
        assert loop.try_deliver(BOOK, OPERATOR) is True
        keys.append((priv, pub))

    candidates = [p for p, _k in stack.book.walk()
                  if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
    merged = merge_grants([json.loads(stack.book.read_public(p))
                           for p in select_grants_paths(candidates, BOOK)], BOOK)
    for priv, pub in keys:            # every recipient, including the one only the middle write knew about
        assert unwrap_content_key(merged, priv, pub) == KEY


def test_a_delivery_that_does_not_read_back_reports_failure(tmp_path):
    """"A write that cannot be read back must not return True" (F1). The read-back gate re-runs the READERS'
    own resolution over the anchored tree and requires the recipient's entry; if the grant is not findable
    that way, `try_deliver` returns False so the caller queues the human seal instead of a guest who cannot
    unwrap. Simulated by breaking the read-back read only (the write itself succeeds)."""
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())

    calls = {"n": 0}
    real = deliverer._existing_grants

    def _blind_readback(book, book_uuid):
        calls["n"] += 1
        return real(book, book_uuid) if calls["n"] == 1 else None    # 1st = extend base, 2nd = read-back

    deliverer._existing_grants = _blind_readback
    assert deliverer.try_deliver(BOOK, OPERATOR) is False
    assert calls["n"] == 2
    # the leaf WAS filed — the False is about "I cannot prove the guest will find it", not a lost write.
    assert enc_pub.hex() in json.loads(stack.book.read_public(f"/keyring/{BOOK}.yobj"))["grants"]


def test_capability_deliverer_files_sealed_grant_and_typedef_rides_the_anchor(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(CapabilityDeliverer, tmp_path, enc_pub.hex())

    assert deliverer.try_deliver(BOOK, OPERATOR, "tok-abc", 1999999999) is True

    path = f"/capabilities/{BOOK}.yobj"
    grant = stack.book.read_record(path)                       # SEALED leaf — unseals with the book key
    assert grant["ytype"] == "/ytypes/stream_capability_grant/"
    assert grant["ytype_version"] == "1.1.0"   # 1.1.0: the optional `scheme` (build plan N3b)
    assert grant["uuid"] == BOOK and grant["book_uuid"] == BOOK

    docs = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("stream_capability_grant") in docs and path in docs

    assert deliverer.try_deliver(BOOK, OPERATOR, "tok-def", 1999999999) is True
    docs2 = {d["path"] for d in _latest_commit(stack)["documents"]}
    assert local_type_path("stream_capability_grant") not in docs2 and path in docs2



# ---- the seating record (restore-lane review, round 2): the pointer alone is never trusted -----------------

def test_without_a_seat_registry_nothing_is_auto_delivered(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, _stack = _make(KeyDeliverer, tmp_path, enc_pub.hex(), seat_registry=None)
    assert deliverer.try_deliver(BOOK, OPERATOR) is False


def test_no_seat_on_record_is_left_to_a_human(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    stack.ch1.leaves.clear()
    assert deliverer.try_deliver(BOOK, OPERATOR) is False


def test_a_pointer_the_record_does_not_name_is_left_to_a_human(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    stack.seat["principal_channel"] = 77                  # the record names another book
    assert deliverer.try_deliver(BOOK, OPERATOR) is False


def test_a_book_with_other_writers_is_not_a_principal_book(tmp_path):
    # the theft shape: the pointer (and even a laundered record) names the request book, which every seated
    # operator writes — where a thief can file a principal with their own enc key
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    stack.mnembook.channel_actants = lambda ch: [OPERATOR, "5Mallory", CUSTODIAN]
    assert deliverer.try_deliver(BOOK, OPERATOR) is False


def test_a_principal_off_its_fixed_path_is_not_used(tmp_path):
    # the first principal FOUND is no longer the one sealed to: only the leaf join_accept files
    _priv, enc_pub = generate_recipient_keypair()
    stack = _Stack(tmp_path)
    stack.book._tree.file("/principals/self.yobj", json.dumps(_principal(enc_pub.hex()), sort_keys=True).encode(),
                          key=KEY, signer="s", ytype="/ytypes/principal/")
    stack.book.anchor(signer="s", committed_at=NOW)
    deliverer = KeyDeliverer(stack, "custodian-signer", verify=_verify, seat_registry=SEAT_REGISTRY)
    assert deliverer.try_deliver(BOOK, OPERATOR) is False


@pytest.mark.parametrize("matches", [True, False])
def test_a_recorded_key_must_be_the_principals(tmp_path, matches):
    _priv, enc_pub = generate_recipient_keypair()
    _op, other_pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    stack.seat["enc_key"] = (enc_pub if matches else other_pub).hex()
    assert deliverer.try_deliver(BOOK, OPERATOR) is matches


# ---- has_grant: the "already holds the key" read deliver_seated_keys (O17 K1) runs before delivering ----------

def test_has_grant_reads_the_grant_a_delivery_filed(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, _stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    assert deliverer.has_grant(BOOK, OPERATOR) is False           # nothing filed yet
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    assert deliverer.has_grant(BOOK, OPERATOR) is True
    assert deliverer.has_grant("another-book", OPERATOR) is False  # a grant is per book


def test_has_grant_is_false_with_no_principal_book_and_unknown_without_a_seating_record(tmp_path):
    _priv, enc_pub = generate_recipient_keypair()
    deliverer, _stack = _make(KeyDeliverer, tmp_path, enc_pub.hex())
    assert deliverer.has_grant(BOOK, "5Nobody") is False          # no principal book: no grant can be on file
    unchecked, _ = _make(KeyDeliverer, tmp_path / "b", enc_pub.hex(), seat_registry=None)
    assert unchecked.has_grant(BOOK, OPERATOR) is None            # cannot be answered → unknown, never "no"


# ---- mnem-core 0.21.0 (PQ plan F4): the deliverer's grants are v2 by default where the reader published a hybrid key

def _hybrid_principal(seed: bytes, *, address=OPERATOR):
    """A principal whose enc_key AND hybrid `enc_keys[]` entry derive from `seed` (as the room publishes them)."""
    from content.keywrap import derive_recipient_keypair, hybrid_enc_key_entry
    _priv, pub = derive_recipient_keypair(seed)
    p = _principal(pub.hex(), address=address)
    p["enc_keys"] = [hybrid_enc_key_entry(seed, enc_key_hex=pub.hex())]
    return p


def _merged_leaves(stack):
    from content.keygrants import KEYRING_FOLDER, merge_grants, select_grants_paths
    paths = [p for p, _k in stack.book.walk() if p.startswith(f"/{KEYRING_FOLDER}/") and p.endswith(".yobj")]
    return merge_grants([json.loads(stack.book.read_public(p)) for p in select_grants_paths(paths, BOOK)], BOOK)


def test_a_reader_with_a_published_hybrid_key_is_delivered_v2_and_one_without_stays_v1(tmp_path):
    from content.keygrants import unwrap_content_key
    from content.keywrap import WRAP_SCHEME_V2, derive_recipient_keypair, derive_recipient_keypair_v2
    seed = bytes(range(32))
    deliverer, stack = _make(KeyDeliverer, tmp_path, "00" * 32)
    stack.seed_principal(_hybrid_principal(seed))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True          # read-back passes for the v2 grant too
    _x, xpub = derive_recipient_keypair(seed)
    bpriv, _b = derive_recipient_keypair_v2(seed)
    leaf = json.loads(stack.book.read_public(f"/keyring/{BOOK}.yobj"))
    assert leaf["schemes"] == {xpub.hex(): WRAP_SCHEME_V2}
    assert unwrap_content_key(leaf, bpriv, xpub) == KEY          # opens with the hybrid bundle ...
    with pytest.raises(Exception):                               # ... and NOT with the x25519 private alone
        unwrap_content_key(leaf, bpriv[:32], xpub)

    v1_priv, v1_pub = generate_recipient_keypair()               # a reader that published no hybrid key
    d2, s2 = _make(KeyDeliverer, tmp_path / "v1", v1_pub.hex())
    assert d2.try_deliver(BOOK, OPERATOR) is True
    leaf1 = json.loads(s2.book.read_public(f"/keyring/{BOOK}.yobj"))
    assert "schemes" not in leaf1 and unwrap_content_key(leaf1, v1_priv, v1_pub) == KEY


def test_a_delivery_keeps_every_earlier_grant_and_the_schemes_map_of_the_leaf(tmp_path):
    """A delivery REWRITES its leaf from the merge of every leaf. The old v1 grant must survive a v2 delivery
    still opening as v1, the v2 label must survive a LATER v1 delivery, and each opens by its own scheme."""
    from content.keygrants import unwrap_content_key
    from content.keywrap import WRAP_SCHEME_V2, derive_recipient_keypair, derive_recipient_keypair_v2
    k1_priv, k1_pub = generate_recipient_keypair()                       # 1: a v1 reader (existing grant)
    deliverer, stack = _make(KeyDeliverer, tmp_path, k1_pub.hex())
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    seed = bytes(range(32))                                              # 2: a v2 reader added
    stack.seed_principal(_hybrid_principal(seed))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    k3_priv, k3_pub = generate_recipient_keypair()                       # 3: another v1 reader added after it
    stack.seed_principal(_principal(k3_pub.hex()))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True

    _x, k2_pub = derive_recipient_keypair(seed)
    k2_priv, _b = derive_recipient_keypair_v2(seed)
    merged = _merged_leaves(stack)
    assert merged["schemes"] == {k2_pub.hex(): WRAP_SCHEME_V2}           # preserved through the v1 rewrite at step 3
    assert unwrap_content_key(merged, k1_priv, k1_pub) == KEY            # the pre-existing v1 grant, unchanged
    assert unwrap_content_key(merged, k2_priv, k2_pub) == KEY
    assert unwrap_content_key(merged, k3_priv, k3_pub) == KEY


def test_a_v1_only_reader_fails_safe_on_a_v2_grant(tmp_path):
    """The deploy-order risk: an image whose reader ignores `schemes` and calls the v1 unwrap refuses a v2 grant
    (KeyUnwrapError), never returning a wrong key. docs/design/mnem-core-0-21-deploy-order.md."""
    from content.keygrants import grant_for
    from content.keywrap import KeyUnwrapError, derive_recipient_keypair, unwrap_key
    seed = bytes(range(32))
    deliverer, stack = _make(KeyDeliverer, tmp_path, "00" * 32)
    stack.seed_principal(_hybrid_principal(seed))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    x_priv, x_pub = derive_recipient_keypair(seed)
    leaf = json.loads(stack.book.read_public(f"/keyring/{BOOK}.yobj"))
    with pytest.raises(KeyUnwrapError):
        unwrap_key(grant_for(leaf, x_pub), x_priv, context=b"mnem-content-key:" + BOOK.encode())


# ---- MNEM_KEY_DELIVERY_HYBRID: the runtime opt-out (rollback of the v2 default; the default stays ON)

def _delivered_scheme(tmp_path, monkeypatch, value):
    from content.keywrap import WRAP_SCHEME_V2
    if value is None:
        monkeypatch.delenv("MNEM_KEY_DELIVERY_HYBRID", raising=False)
    else:
        monkeypatch.setenv("MNEM_KEY_DELIVERY_HYBRID", value)
    deliverer, stack = _make(KeyDeliverer, tmp_path, "00" * 32)
    stack.seed_principal(_hybrid_principal(bytes(range(32))))
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    leaf = json.loads(stack.book.read_public(f"/keyring/{BOOK}.yobj"))
    return "v2" if leaf.get("schemes") and WRAP_SCHEME_V2 in leaf["schemes"].values() else "v1"


@pytest.mark.parametrize("value,expected", [(None, "v2"), ("", "v2"), ("1", "v2"), ("true", "v2"),
                                            ("0", "v1"), ("false", "v1"), ("OFF", "v1"), (" no ", "v1"),
                                            ("maybe", "v2"), ("O", "v2")])
def test_the_hybrid_switch_defaults_on_and_a_bad_value_keeps_it_on(tmp_path, monkeypatch, caplog, value, expected):
    assert _delivered_scheme(tmp_path, monkeypatch, value) == expected
    if value in ("maybe", "O"):
        assert "keeping hybrid (v2) delivery ON" in caplog.text


# ---- build plan N2: FAIL CLOSED for a recipient carrying a PQ-seed entry (design PD1) ---------------------------

def _pq_seed_principal(pq_seed: bytes, *, enc_key_hex=None):
    """A principal born post-quantum native: its enc_key and its ONE `enc_keys[]` entry come from its PQ seed."""
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from content.keywrap import ENC_KEY_SCHEME_HYBRID
    ident = derive_pq_identity(pq_seed)
    p = _principal(enc_key_hex or ident.x25519_public.hex())
    p["enc_keys"] = [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                      "derivation": ENC_DERIVATION_PQ_SEED}]
    return p, ident


def test_a_pq_seed_recipient_is_delivered_v2_and_opens_from_its_pq_seed(tmp_path, monkeypatch):
    from content.keygrants import scheme_for, unwrap_content_key
    from content.keywrap import WRAP_SCHEME_V2
    from mnem_core.pq_seed import bundle_from_pq_seed
    monkeypatch.delenv("MNEM_KEY_DELIVERY_HYBRID", raising=False)
    seed = bytes(range(1, 33))
    principal, ident = _pq_seed_principal(seed)
    deliverer, stack = _make(KeyDeliverer, tmp_path, "00" * 32)
    stack.seed_principal(principal)
    assert deliverer.try_deliver(BOOK, OPERATOR) is True
    leaf = _merged_leaves(stack)
    assert scheme_for(leaf, ident.x25519_public) == WRAP_SCHEME_V2
    assert unwrap_content_key(leaf, bundle_from_pq_seed(seed), ident.x25519_public) == KEY


@pytest.mark.parametrize("switch,stale", [("0", False), ("off", False), (None, True)])
def test_a_pq_seed_recipient_is_deferred_never_sealed_v1(tmp_path, monkeypatch, caplog, switch, stale):
    """The rollback switch off, or a PQ-seed entry that does not qualify (its X25519 half is not the enc_key):
    `try_deliver` returns False (the human seal queue takes it), and NOTHING is filed, never a v1 grant."""
    if switch is None:
        monkeypatch.delenv("MNEM_KEY_DELIVERY_HYBRID", raising=False)
    else:
        monkeypatch.setenv("MNEM_KEY_DELIVERY_HYBRID", switch)
    seed = bytes(range(2, 34))
    principal, _ident = _pq_seed_principal(seed, enc_key_hex=("cd" * 32) if stale else None)
    deliverer, stack = _make(KeyDeliverer, tmp_path, "00" * 32)
    stack.seed_principal(principal)
    before = stack.mnembook.head
    assert deliverer.try_deliver(BOOK, OPERATOR) is False
    assert stack.mnembook.head == before                               # no anchor: nothing was filed
    assert _merged_leaves(stack) is None
    assert "never sealed v1" in caplog.text or "refused" in caplog.text


def test_a_key_is_wrapped_for_a_designs_reply_and_written_nowhere(tmp_path):
    """`wrap_for` seals exactly as a delivery does and files nothing; what stops a delivery stops it, loudly."""
    from content.keydelivery import KeyDeliveryError
    from content.keygrants import unwrap_content_key
    priv, pub = generate_recipient_keypair()
    deliverer, stack = _make(KeyDeliverer, tmp_path, pub.hex())
    head = stack.mnembook.head
    assert deliverer.wrap_refusal(OPERATOR) is None
    env = deliverer.wrap_for(BOOK, OPERATOR)
    assert env["book_uuid"] == BOOK and list(env["grants"]) == [pub.hex()]
    assert unwrap_content_key(env, priv, pub) == KEY
    assert stack.mnembook.head == head

    unproved, _stack2 = _make(KeyDeliverer, tmp_path / "b", pub.hex(), seat_registry=None)
    assert "seating records" in unproved.wrap_refusal(OPERATOR)
    with pytest.raises(KeyDeliveryError):
        unproved.wrap_for(BOOK, OPERATOR)

"""Slice I-Authz: authorized-resolve — composes the chain read-ACL (listener set) + resolution +
capability minting into one index entrypoint. A listener with an existing path gets a (kuri,
capability); a non-listener, a missing path, or an unmapped book gets None (no leak)."""
from index.authz import AuthorizingResolver, Grant
from index.capability import CapabilityMinter
from index.repository import InMemoryRepository
from index.resolver import Resolver

BOOK, CHANNEL = "BK", 7
ROOT = "blake3://" + "ab" * 32
KURI = "blake3://" + "11" * 32
PATHS = {"/": ROOT, "/docs/a.txt": KURI}
KEY = b"0" * 32


class FakeMnembook:
    def __init__(self, listeners):
        self._listeners = listeners  # {channel_id: set(addr)}

    def is_listener(self, channel_id, address):
        return address in self._listeners.get(channel_id, set())


def _authorizer(listeners, *, url_minter=None, resolve_principal=None):
    repo = InMemoryRepository()
    repo.put_book(BOOK, root_kuri=ROOT, paths=PATHS)
    return AuthorizingResolver(
        Resolver(repo),
        CapabilityMinter(KEY, clock=lambda: 1000.0),
        FakeMnembook(listeners),
        channel_of={BOOK: CHANNEL}.get,
        url_minter=url_minter,
        resolve_principal=resolve_principal,
    )


def test_listener_gets_kuri_and_valid_capability():
    az = _authorizer({CHANNEL: {"5Alice"}})
    grant = az.authorize_read(BOOK, "/docs/a.txt", "5Alice")
    assert isinstance(grant, Grant) and grant.kuri == KURI
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(grant.capability, now=1030.0)
    assert cap is not None and cap.book_uuid == BOOK and cap.kuri == KURI   # the token is real + scoped


def test_no_url_minter_means_no_redirect_url():
    az = _authorizer({CHANNEL: {"5Alice"}})
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Alice").redirect_url is None  # gateway serves it


def test_url_minter_attaches_a_signed_redirect_url():
    # private cloud backend: the index mints a signed url for the resolved (book, kuri) — book-aware because
    # GCS objects are namespaced per book (<prefix><book_uuid>/<schema>/...), so the kuri alone can't locate it
    az = _authorizer({CHANNEL: {"5Alice"}},
                     url_minter=lambda book, kuri: f"https://signed/{book}/{kuri}?sig=x")
    grant = az.authorize_read(BOOK, "/docs/a.txt", "5Alice")
    assert grant.redirect_url == f"https://signed/{BOOK}/{KURI}?sig=x" and grant.kuri == KURI


def test_non_listener_denied():
    az = _authorizer({CHANNEL: {"5Alice"}})
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Carol") is None        # not in the read ACL


def test_listener_missing_path_denied():
    az = _authorizer({CHANNEL: {"5Alice"}})
    assert az.authorize_read(BOOK, "/nope.txt", "5Alice") is None


def test_unmapped_book_denied():
    az = _authorizer({CHANNEL: {"5Alice"}})
    assert az.authorize_read("OTHER", "/docs/a.txt", "5Alice") is None     # channel_of -> None


def test_non_listener_cannot_probe_path_existence():
    # same None whether the path exists or not -> the denial leaks nothing about the tree
    az = _authorizer({CHANNEL: {"5Alice"}})
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Carol") is None
    assert az.authorize_read(BOOK, "/secret/hidden.txt", "5Carol") is None


# --- Phase 2c: the read-ACL resolves a multi-key PRINCIPAL, not just a bare address ---

def test_multikey_principal_admitted_via_a_co_controlled_listener_key():
    # 5Alice is NOT a listener, but her principal also controls 5AliceCtl, which IS — so 5Alice reads.
    principals = {"5Alice": ["5Alice", "5AliceCtl"], "5AliceCtl": ["5Alice", "5AliceCtl"]}
    az = _authorizer({CHANNEL: {"5AliceCtl"}}, resolve_principal=principals.get)
    grant = az.authorize_read(BOOK, "/docs/a.txt", "5Alice")
    assert isinstance(grant, Grant) and grant.kuri == KURI


def test_principal_with_no_listener_key_denied():
    principals = {"5Carol": ["5Carol", "5CarolAlt"]}            # neither key is a listener
    az = _authorizer({CHANNEL: {"5Alice"}}, resolve_principal=principals.get)
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Carol") is None


def test_unresolved_principal_falls_back_to_the_bare_requester():
    # resolver returns [] (inventory not bootstrapped) -> the requester's own address is still checked
    az = _authorizer({CHANNEL: {"5Alice"}}, resolve_principal=lambda _a: [])
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Alice").kuri == KURI    # bare 5Alice still admitted
    assert az.authorize_read(BOOK, "/docs/a.txt", "5Carol") is None


# ---- R3 durable-write authorize (the push mirror of authorize_request) ----------------------------------

def _write_authorizer(actants, *, write_url_minter=None):
    """An AuthorizingResolver wired for the R3 WRITE path: an ed25519 stand-in chain-key verifier +
    channel_actants — so we exercise authorize_write_request end-to-end without substrate."""
    from index.capability import CapabilityMinter
    from index.repository import InMemoryRepository
    from index.resolver import Resolver
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    def chain_verify(addr, msg, sig):
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    class MB:
        def is_listener(self, ch, a):
            return False
        def channel_actants(self, ch):
            return list(actants)

    repo = InMemoryRepository(); repo.put_book(BOOK, root_kuri=ROOT, paths=PATHS)
    az = AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0), MB(),
                             channel_of={BOOK: CHANNEL}.get, chain_verify=chain_verify,
                             write_url_minter=write_url_minter, clock=lambda: 1000.0)
    return az


def _signed_write(addr_priv, book, kuri):
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(addr_priv), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: addr_priv.sign(m).hex())
    tok = reqauth.sign_request(device, book, kuri, 1000, "nonce-1")
    return tok, deleg


def _pub(priv):
    return priv.public_key().public_bytes_raw().hex()


def test_authorize_write_request_actant_gets_signed_put_url():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _write_authorizer([_pub(actant)], write_url_minter=lambda b, k: f"https://bucket/{b}/{k}")
    tok, deleg = _signed_write(actant, BOOK, KURI)
    grant = az.authorize_write_request(tok, deleg)
    assert grant is not None and grant.redirect_url == f"https://bucket/{BOOK}/{KURI}"


def test_authorize_write_request_non_actant_denied():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    stranger = Ed25519PrivateKey.generate()
    az = _write_authorizer(["some-other-actant"], write_url_minter=lambda b, k: "https://bucket/x")
    tok, deleg = _signed_write(stranger, BOOK, KURI)
    assert az.authorize_write_request(tok, deleg) is None      # signed, but not an actant → no write


def test_authorize_write_request_none_without_a_cloud_bucket():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _write_authorizer([_pub(actant)], write_url_minter=None)   # no private bucket wired
    tok, deleg = _signed_write(actant, BOOK, KURI)
    assert az.authorize_write_request(tok, deleg) is None          # nothing durable to PUT to


# ---- authorize_batch: one gate, many mints -------------------------------------------------------------
#
# The batch exists because every check behind `authorize_request` is a per-BOOK fact — the device signature,
# the chain-key delegation, the on-chain READ ACL — while only the capability is per-kuri. Measured against
# live mnembyte, paying the whole gate per object cost ~1.0s of authorize on top of each fetch, ~90 objects
# to open one book. Batching it is only sound if the ONE signature binds the WHOLE set; otherwise a token
# signed for one kuri authorizes mints for anything a caller appends, and the gate is gone.

def _read_authorizer(readers):
    """An AuthorizingResolver wired for the R3 READ path: ed25519 stand-in chain verifier + a listener set."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from index.capability import CapabilityMinter
    from index.repository import InMemoryRepository
    from index.resolver import Resolver

    def chain_verify(addr, msg, sig):
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    class MB:
        def is_listener(self, ch, a):
            return a in readers

    repo = InMemoryRepository(); repo.put_book(BOOK, root_kuri=ROOT, paths=PATHS)
    return AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0), MB(),
                               channel_of={BOOK: CHANNEL}.get, chain_verify=chain_verify,
                               url_minter=lambda b, k: f"https://signed/{b}/{k}", clock=lambda: 1000.0)


def _signed_batch(priv, book, kuris, *, scope_over=None):
    """A batch token. `scope_over` lets a test sign for a DIFFERENT set than it sends — the attack."""
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(priv), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, book, reqauth.batch_scope(scope_over or kuris), 1000, "nonce-b")
    return tok, deleg


def _kuris(n):
    return [f"blake3://{i:02x}" + "cd" * 31 for i in range(n)]


def test_authorize_batch_mints_one_grant_per_kuri_for_a_reader():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    ks = _kuris(4)
    tok, deleg = _signed_batch(reader, BOOK, ks)

    grants = az.authorize_batch(tok, deleg, ks)

    assert [g.kuri for g in grants] == ks, "grants must come back in the requested order, one per kuri"
    minter = CapabilityMinter(KEY, clock=lambda: 1000.0)
    for g, k in zip(grants, ks):
        cap = minter.verify(g.capability, now=1030.0)
        assert cap is not None and cap.book_uuid == BOOK and cap.kuri == k, "capability not scoped to its kuri"
        assert g.redirect_url == f"https://signed/{BOOK}/{k}"


def test_a_batch_token_does_NOT_authorize_kuris_it_did_not_sign_for():
    """THE attack the scope digest exists to stop. Sign for two objects, send five. Without the binding the
    caller is handed capabilities for three objects nobody ever authorized — one valid signature turned into
    an open mint. Refused outright rather than partially served: a partial answer would tell the caller
    which of its extras were real."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    signed_for, sent = _kuris(2), _kuris(5)
    tok, deleg = _signed_batch(reader, BOOK, sent, scope_over=signed_for)

    assert az.authorize_batch(tok, deleg, sent) is None


def test_the_scope_is_order_and_duplicate_independent():
    """The client batches in listing order and may repeat a kuri; the server sorts and dedupes. If the two
    disagreed, every real batch would be refused — the binding has to be over the SET."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    ks = _kuris(3)
    tok, deleg = _signed_batch(reader, BOOK, list(reversed(ks)) + [ks[0]])

    assert [g.kuri for g in az.authorize_batch(tok, deleg, ks)] == ks


def test_a_non_reader_gets_nothing_however_many_kuris_it_asks_for():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    stranger = Ed25519PrivateKey.generate()
    az = _read_authorizer({"someone-else"})
    ks = _kuris(3)
    tok, deleg = _signed_batch(stranger, BOOK, ks)

    assert az.authorize_batch(tok, deleg, ks) is None      # signed, fresh, correctly scoped — not a reader


def test_an_oversized_or_empty_batch_is_refused():
    """One verification must not license unbounded minting: each grant is a real pre-signed URL, so an
    unbounded list turns one ACL check into arbitrary signing work. An EMPTY batch is refused too — a
    caller must not be able to sign for nothing and be handed anything."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})

    too_many = _kuris(AuthorizingResolver.MAX_BATCH + 1)
    tok, deleg = _signed_batch(reader, BOOK, too_many)
    assert az.authorize_batch(tok, deleg, too_many) is None

    tok0, deleg0 = _signed_batch(reader, BOOK, [])
    assert az.authorize_batch(tok0, deleg0, []) is None


def test_a_batch_grant_is_the_same_thing_authorize_request_would_have_minted():
    """The batch is a round-trip optimization, not a different authorization. What comes back must be
    indistinguishable from N single mints — otherwise the media server is being handed a capability of a
    shape it was never taught to accept."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    k = _kuris(1)[0]

    batched = az.authorize_batch(*_signed_batch(reader, BOOK, [k]), [k])[0]
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(reader), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: reader.sign(m).hex())
    single = az.authorize_request(reqauth.sign_request(device, BOOK, k, 1000, "n2"), deleg)

    assert batched.kuri == single.kuri
    assert batched.capability == single.capability
    assert batched.redirect_url == single.redirect_url


def test_the_scope_digest_DETERMINES_the_set(tmp_path=None):
    """A digest that binds a set must be injective over sets. Joining on a separator is not: `["a\\nb"]`
    and `["a", "b"]` hashed identically, and so did `[]` and `[""]` — which made the empty-batch claim in
    the docstring false. Length-prefixed now."""
    from content.reqauth import batch_scope
    assert batch_scope(["a\nb"]) != batch_scope(["a", "b"])
    assert batch_scope([]) != batch_scope([""])
    # and the properties a real client depends on still hold
    assert batch_scope(["b", "a"]) == batch_scope(["a", "b"]) == batch_scope(["a", "a", "b"])


def test_a_batch_of_DUPLICATES_mints_once_per_distinct_object():
    """`batch_scope` dedupes, so a token signed for {K} validates against [K]*N. Each duplicate would cost
    its own signed-URL mint — two IAM round trips apiece on the token-only credential path — so one
    signature could turn into N times the signing work for one object."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    k = _kuris(1)[0]
    tok, deleg = _signed_batch(reader, BOOK, [k])

    grants = az.authorize_batch(tok, deleg, [k] * 64)
    assert [g.kuri for g in grants] == [k]


def test_every_grant_states_when_it_EXPIRES():
    """A caching client must not have to guess a TTL. One did — it assumed an hour from the delegation
    expiry while the capability's own TTL is 300s, so its reuse window equalled the lifetime exactly."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    ks = _kuris(2)
    grants = az.authorize_batch(*_signed_batch(reader, BOOK, ks), ks)

    from index.authz import DEFAULT_TTL_SECONDS
    assert all(g.expires_at == 1000 + DEFAULT_TTL_SECONDS for g in grants)


def test_the_batch_ceiling_is_enforced_BEFORE_any_acl_work():
    """The limit exists to stop one verification licensing unbounded minting; checking it after the ACL
    read would still do the expensive part for a request that is refused anyway."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from index.authz import MAX_BATCH_KURIS
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    looked_up = []
    inner = az._channel_of
    az._channel_of = lambda b: (looked_up.append(b), inner(b))[1]

    too_many = _kuris(MAX_BATCH_KURIS + 1)
    assert az.authorize_batch(*_signed_batch(reader, BOOK, too_many), too_many) is None
    assert looked_up == [], "the channel/ACL lookup ran for a batch that was over the ceiling"


# ---- authorize_write_batch + presence_batch: the WRITE half of the same argument ------------------------
#
# The read path got `/authorize-batch`; the write path got parallelism only. So a 321-file push over the
# media gateway paid a FULL per-book gate verification per blob — signature, delegation, on-chain actant
# read — measured at ~0.63s each against the live tenant index, ~200s of a push spent proving one fact 321
# times. And `exists()` has no HEAD route, so the same push GOT every object it already had, in full, to
# discover it need not send it. These pin both halves: one gate, and one negotiation.

OTHER_BOOK, OTHER_CHANNEL = "other-book-uuid", 77


def _counting_write_authorizer(actants, *, listeners=(), write_url_minter=None, presence_probe=None,
                               verifies=None, other_actants=(), no_chain_verify=False):
    """`_write_authorizer` with the chain-key verifications COUNTED into `verifies` — the count IS the
    defect, so it is what the tests assert on."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from index.capability import CapabilityMinter
    from index.repository import InMemoryRepository
    from index.resolver import Resolver

    def chain_verify(addr, msg, sig):
        if verifies is not None:
            verifies.append(addr)
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(addr)).verify(bytes.fromhex(sig), msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    class MB:
        def is_listener(self, ch, a):
            return a in listeners

        def channel_actants(self, ch):
            # CHANNEL-AWARE, so "an actant of ANOTHER book" is modelled rather than assumed (#735 gate):
            # the actants are actants of CHANNEL; OTHER_CHANNEL's actant set is `other_actants`.
            return list(actants) if ch == CHANNEL else list(other_actants)

    repo = InMemoryRepository(); repo.put_book(BOOK, root_kuri=ROOT, paths=PATHS)
    return AuthorizingResolver(Resolver(repo), CapabilityMinter(KEY, clock=lambda: 1000.0), MB(),
                               channel_of={BOOK: CHANNEL, OTHER_BOOK: OTHER_CHANNEL}.get,
                               chain_verify=chain_verify if not no_chain_verify else None,
                               write_url_minter=write_url_minter, presence_probe=presence_probe,
                               clock=lambda: 1000.0)


def test_write_batch_verifies_the_gate_ONCE_for_many_kuris():
    """THE DEFECT, pinned as a count: N blobs used to cost N full gate verifications. One batch, one."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    verifies: list = []
    az = _counting_write_authorizer([_pub(actant)], write_url_minter=lambda b, k: f"https://put/{b}/{k}",
                                    verifies=verifies)
    ks = _kuris(32)
    grants = az.authorize_write_batch(*_signed_batch(actant, BOOK, ks), ks)

    assert [g.kuri for g in grants] == ks, "one signed PUT URL per requested kuri, in order"
    assert [g.redirect_url for g in grants] == [f"https://put/{BOOK}/{k}" for k in ks]
    assert len(verifies) == 1, f"32 kuris cost {len(verifies)} gate verifications — that is the defect"


def test_write_batch_still_gates_on_the_ACTANT_set_not_the_listener_set():
    """Batching may not relax the gate. A LISTENER — admitted by every read batch on the same spine — must
    still get nothing from the write batch, in bulk exactly as they get nothing one at a time. (A stranger
    who is neither would be refused by an actant check and a read check alike, so they cannot tell the two
    apart; the listener is the case that can.)"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer(["some-other-actant"], listeners={_pub(reader)},
                                    write_url_minter=lambda b, k: "https://put/x",
                                    presence_probe=lambda b, ks: set(ks))
    ks = _kuris(4)
    assert az.authorize_write_batch(*_signed_batch(reader, BOOK, ks), ks) is None
    # …and the same principal IS admitted to the read-gated negotiation, so the denial above is the ACTANT
    # check doing its job, not a broken signature or an unwired gate.
    assert az.presence_batch(*_signed_batch(reader, BOOK, ks), ks) == ks


def test_write_batch_refuses_a_token_signed_for_a_DIFFERENT_set():
    """The hole batching would open without a set-binding signature: sign for one kuri, send fifty, and one
    valid signature authorizes fifty writes. `batch_scope` is recomputed from what was actually sent."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([_pub(actant)], write_url_minter=lambda b, k: "https://put/x")
    ks = _kuris(8)
    tok, deleg = _signed_batch(actant, BOOK, ks[:1], scope_over=ks[:1])   # signed for ONE
    assert az.authorize_write_batch(tok, deleg, ks) is None               # sent EIGHT → refused


def test_write_batch_needs_a_cloud_bucket_and_respects_the_ceiling():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from index.authz import MAX_BATCH_KURIS
    actant = Ed25519PrivateKey.generate()
    ks = _kuris(4)
    no_bucket = _counting_write_authorizer([_pub(actant)], write_url_minter=None)
    assert no_bucket.authorize_write_batch(*_signed_batch(actant, BOOK, ks), ks) is None

    az = _counting_write_authorizer([_pub(actant)], write_url_minter=lambda b, k: "https://put/x")
    too_many = _kuris(MAX_BATCH_KURIS + 1)
    assert az.authorize_write_batch(*_signed_batch(actant, BOOK, too_many), too_many) is None


def test_presence_batch_answers_only_what_was_ASKED_FOR():
    """The negotiation seeds a cache the pusher then trusts to SKIP uploads, so a probe naming kuris nobody
    requested must not get into it — the read batch filters its grants the same way."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    ks = _kuris(4)
    az = _counting_write_authorizer(
        [_pub(actant)], presence_probe=lambda b, kuris: set(ks[:2]) | {"blake3://never-asked-for"})
    assert az.presence_batch(*_signed_batch(actant, BOOK, ks), ks) == ks[:2]


def test_presence_batch_verifies_the_gate_ONCE_and_is_None_without_a_probe():
    """One question, one gate. And an index with no probe must say `None` (→ 403 → the client probes per
    object), never an empty list — "I hold none of these" would make a pusher re-upload the world."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    ks = _kuris(64)
    verifies: list = []
    az = _counting_write_authorizer([_pub(actant)], presence_probe=lambda b, kuris: set(kuris),
                                    verifies=verifies)
    assert az.presence_batch(*_signed_batch(actant, BOOK, ks), ks) == ks
    assert len(verifies) == 1, "the negotiation must cost ONE gate verification, not one per kuri"

    unwired = _counting_write_authorizer([_pub(actant)], presence_probe=None)
    assert unwired.presence_batch(*_signed_batch(actant, BOOK, ks), ks) is None


# ---- authorize_prefix: ONE capability for a whole book -------------------------------------------------
#
# The batch reduced the negotiation to one round trip per CHUNK; a clone still failed, because those grants
# went STALE during a long transfer and the reads fell back to per-object mints. A book grant makes the
# negotiation count independent of the object count. It is only sound because the chain ACL is BOOK-granular
# — so this hands back authority the caller already had — and only safe if the signature binds the request
# KIND, or a token signed to read one object is replayable for the whole book.

def _signed_book(priv, book, *, scope_over=None):
    """A book-grant token. `scope_over` signs a DIFFERENT scope than the route expects — the attack."""
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(priv), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, book, scope_over or reqauth.book_scope(book), 1000, "nonce-p")
    return tok, deleg


def test_authorize_prefix_mints_ONE_capability_covering_every_kuri_in_the_book():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    tok, deleg = _signed_book(reader, BOOK)

    grant = az.authorize_prefix(tok, deleg)

    assert grant is not None
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(grant.capability, now=1030.0)
    assert cap is not None and cap.book_uuid == BOOK and cap.book_scoped
    for k in _kuris(5):
        assert cap.covers(k), "a book grant must cover every kuri in its book"
    # no signed URL: a signed URL is per-object by construction, so there is nothing book-scoped to give
    assert grant.redirect_url is None
    assert grant.expires_at == 1000 + az._ttl, "the client must not have to guess the TTL"


def test_a_NON_READER_gets_no_book_grant():
    """The gate is not relaxed by being run once. The ACL is the whole point."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    stranger = Ed25519PrivateKey.generate()
    az = _read_authorizer({"5SomeoneElse"})          # the stranger is NOT a listener
    tok, deleg = _signed_book(stranger, BOOK)
    assert az.authorize_prefix(tok, deleg) is None

    # positive control: the SAME request from a reader is admitted, so the refusal is the ACL and not the
    # request being malformed.
    reader = Ed25519PrivateKey.generate()
    tok2, deleg2 = _signed_book(reader, BOOK)
    assert _read_authorizer({_pub(reader)}).authorize_prefix(tok2, deleg2) is not None


def test_a_token_signed_to_read_ONE_OBJECT_cannot_be_replayed_for_the_whole_book():
    """THE substitution attack, and the reason `book_scope` exists.

    A prefix request names no kuris, so there is no set to bind — if the signature bound nothing, then any
    valid read token would come back from this route as a grant over the entire book. The token must bind
    the request KIND."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    one = _kuris(1)[0]

    # a perfectly valid PER-OBJECT token from a genuine reader…
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(reader), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: reader.sign(m).hex())
    per_object = reqauth.sign_request(device, BOOK, one, 1000, "nonce-1")
    assert az.authorize_prefix(per_object, deleg) is None, "a per-object token bought a whole-book grant"

    # …and a BATCH token is refused here too: three request kinds, never interchangeable
    batch_tok, batch_deleg = _signed_batch(reader, BOOK, _kuris(3))
    assert az.authorize_prefix(batch_tok, batch_deleg) is None


def test_a_book_grant_token_for_ONE_book_cannot_be_replayed_for_ANOTHER():
    """`book_scope` binds the book, so the scope of a grant request is not the caller's to move."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    # signed for a DIFFERENT book than the token names
    tok, deleg = _signed_book(reader, BOOK, scope_over="book:SOME-OTHER-BOOK")
    assert az.authorize_prefix(tok, deleg) is None


def test_a_book_grant_confers_no_LIST_authority():
    """Stated in the design and asserted here: the grant is a read capability and nothing else.

    An object capability is inert without knowing the kuri, which is what keeps a book grant from being a
    disclosure change — readers learn their kuris by walking the tree. So the Grant must carry no listing
    surface: no paths, no kuri enumeration, nothing but the token and its expiry."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})
    tok, deleg = _signed_book(reader, BOOK)
    grant = az.authorize_prefix(tok, deleg)

    assert grant.kuri == "*", "the grant names the scope sentinel, never a real object"
    # the only fields are the token, its scope, its expiry, and the (absent) redirect — no path listing
    assert set(vars(grant)) <= {"kuri", "capability", "expires_at", "redirect_url"}, vars(grant)
    assert all(p not in str(vars(grant)) for p in PATHS), "the grant leaked the book's paths"


def test_requesting_the_SENTINEL_as_a_kuri_is_a_REFUSAL_not_a_crash():
    """`mint` refuses the sentinel — correctly, it is the last line — but by RAISING, and the requested
    kuri is client-controlled with no handler for that exception. So an admitted reader who signed for
    kuri `*` got a 500 out of the per-object and batch routes: failing closed, but advertising an internal
    error any caller could trigger at will. It must be an ordinary refusal."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from content import reqauth
    reader = Ed25519PrivateKey.generate()
    az = _read_authorizer({_pub(reader)})

    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(reader), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: reader.sign(m).hex())

    # per-object route, asking for the sentinel
    tok = reqauth.sign_request(device, BOOK, "*", 1000, "nonce-s")
    assert az.authorize_request(tok, deleg) is None

    # batch route, with the sentinel smuggled into the set (the signature binds it, so it is well-formed)
    ks = _kuris(2) + ["*"]
    btok, bdeleg = _signed_batch(reader, BOOK, ks)
    assert az.authorize_batch(btok, bdeleg, ks) is None

    # positive control: the same reader, same routes, real kuris — admitted. So the refusal is the
    # sentinel and not the request being malformed.
    ok = _kuris(2)
    otok, odeleg = _signed_batch(reader, BOOK, ok)
    assert az.authorize_batch(otok, odeleg, ok) is not None



# ---- authorize_write_prefix: ONE WRITE capability for a whole book, on the ACTANT gate -------------------

def _signed_book_write(priv, book, *, scope_over=None):
    from content import reqauth
    device = reqauth.new_device_key()
    deleg = reqauth.make_delegation(_pub(priv), reqauth.device_pub_hex(device), 1000 + 3600,
                                    chain_sign=lambda m: priv.sign(m).hex())
    tok = reqauth.sign_request(device, book, scope_over or reqauth.book_write_scope(book), 1000, "nonce-w")
    return tok, deleg


def test_authorize_write_prefix_mints_a_book_WRITE_capability_for_an_ACTANT():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([_pub(actant)])
    grant = az.authorize_write_prefix(*_signed_book_write(actant, BOOK))
    assert grant is not None and grant.redirect_url is None
    cap = CapabilityMinter(KEY, clock=lambda: 1000.0).verify(grant.capability, now=1030.0)
    assert cap is not None and cap.book_uuid == BOOK and cap.book_scoped and cap.allows_write
    assert grant.expires_at == 1000 + az._ttl


def test_a_LISTENER_gets_no_book_write_capability():
    """The whole security argument: the write gate is the ACTANT set, never the listener set — a reader
    of the book is exactly who must not be able to push into it."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    listener = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([], listeners=(_pub(listener),))
    assert az.authorize_write_prefix(*_signed_book_write(listener, BOOK)) is None
    assert az.authorize_prefix(*_signed_book(listener, BOOK)) is not None, \
        "control: the same listener IS a reader, so the refusal is the write gate"


def test_a_READ_prefix_token_cannot_be_replayed_as_a_WRITE_grant_nor_one_book_for_another():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([_pub(actant)])
    assert az.authorize_write_prefix(*_signed_book(actant, BOOK)) is None, "a read-prefix token bought a write grant"
    assert az.authorize_prefix(*_signed_book_write(actant, BOOK)) is None, "a write-prefix token bought a read grant"
    assert az.authorize_write_prefix(*_signed_book_write(actant, BOOK, scope_over="book-write:OTHER")) is None
    one = _kuris(1)[0]
    assert az.authorize_write_prefix(*_signed_book_write(actant, BOOK, scope_over=one)) is None, \
        "a per-object token bought a whole-book write grant"



def test_an_actant_of_ANOTHER_book_gets_no_write_grant_for_this_one():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    elsewhere = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([], other_actants=[_pub(elsewhere)])
    assert az.authorize_write_prefix(*_signed_book_write(elsewhere, BOOK)) is None
    assert az.authorize_write_prefix(*_signed_book_write(elsewhere, OTHER_BOOK)) is not None, \
        "control: the same key IS an actant of its own book"


def test_no_chain_verifier_means_no_write_grant_rather_than_an_error():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    actant = Ed25519PrivateKey.generate()
    az = _counting_write_authorizer([_pub(actant)], no_chain_verify=True)
    assert az.authorize_write_prefix(*_signed_book_write(actant, BOOK)) is None

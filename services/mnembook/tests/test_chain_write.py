"""Chain-write primitive: the split compose / sign / submit surface that powers the keyless relay +
remote-signer path ("sign locally, post through the index/relay"), plus the stale-websocket reconnect
fix (`_ensure_live`) that heals the `compose_call` internal-read hazard which surfaced as BrokenPipe.

Duck-typed over a fake substrate client. The live SCALE encoding / node round-trip is verified against
a real chain when the relay is stood up; here we pin the WIRING (sudo-wrap, nonce/era passthrough,
receipt normalization, reconnect-before-compose)."""
import pytest

from mnembook.client import MnembookClient, _ReconnectingSubstrate


class _Hex:
    def __init__(self, hexstr):
        self._h = hexstr

    def to_hex(self):
        return self._h


class _Composed:
    """A composed call/extrinsic with a `.data.to_hex()` like scalecodec's GenericCall/GenericExtrinsic."""
    def __init__(self, tag, hexstr):
        self.tag = tag
        self.data = _Hex(hexstr)

    def decode(self):
        return self


class _Receipt:
    def __init__(self, *, is_success=True, error=None):
        self.is_success = is_success
        self.error_message = error
        self.block_hash = "0xblock"
        self.extrinsic_hash = "0xext"
        self.block_number = 42
        self.triggered_events = []


class WriteFakeChain:
    """Extended fake covering the reads/encode calls the chain-write primitive uses."""

    def __init__(self, *, nonce=7, submit_success=True):
        self.head_reads = 0
        self.composed = []          # (module, fn, params)
        self.signed = []            # dict of create_signed_extrinsic kwargs
        self.submitted = []         # extrinsics handed to submit_extrinsic
        self.payloads = []          # generate_signature_payload args
        self._nonce = nonce
        self._submit_success = submit_success

    # -- reads --
    def get_chain_head(self):
        self.head_reads += 1
        return "0xhead"

    def get_block_hash(self, n):
        return "0xGENESIS" if n == 0 else "0xhead"

    def get_account_nonce(self, address):
        return self._nonce

    def get_block_runtime_version(self, block_hash):
        return {"specVersion": 105, "transactionVersion": 1}

    def rpc_request(self, method, params):
        if method == "system_accountNextIndex":      # the pool-aware nonce (counts pending txs)
            return {"result": self._nonce}
        assert method == "state_getMetadata"
        return {"result": "0xMETA"}

    # -- encode / sign / submit --
    def compose_call(self, call_module, call_function, call_params):
        self.composed.append((call_module, call_function, call_params))
        return _Composed(f"{call_module}.{call_function}", "0xCALL")

    def generate_signature_payload(self, call, era=None, nonce=0, tip=0, tip_asset_id=None,
                                   include_call_length=False):
        self.payloads.append({"call": call, "era": era, "nonce": nonce, "tip": tip})
        return _Hex("0xPAYLOAD")

    def create_signed_extrinsic(self, call, keypair, era=None, nonce=None, tip=0, tip_asset_id=None,
                                signature=None):
        self.signed.append({"call": call, "keypair": keypair, "era": era, "nonce": nonce, "tip": tip,
                            "signature": signature})
        return _Composed("signed-ext", "0xSIGNED")

    def create_scale_object(self, type_string, data=None, block_hash=None, **kwargs):
        return _Composed(type_string, "0xDECODED")

    def submit_extrinsic(self, extrinsic, wait_for_inclusion=False, wait_for_finalization=False):
        self.submitted.append(extrinsic)
        return _Receipt(is_success=self._submit_success,
                        error=None if self._submit_success else "1010: Invalid Transaction")


ADDR = "5F2JUABHiUUP8niNqjnz7cGyX8q3f6DKEfho9hoxVDEkoPhv"


# ---- the reconnect fix -------------------------------------------------------------------------

def test_ensure_live_probes_before_compose():
    chain = WriteFakeChain()
    MnembookClient(chain).build_signed_extrinsic("Metarium", "set_principal_channel",
                                                 {"channel_id": 7}, keypair="kp")
    assert chain.head_reads >= 1        # _ensure_live ran a liveness read before compose


def test_ensure_live_noop_without_get_chain_head():
    # a bare fake with no get_chain_head must not raise (existing callers/tests unaffected)
    hexstr = MnembookClient(WriteFakeChainNoHead()).build_signed_extrinsic(
        "Metarium", "x", {}, keypair="kp")
    assert hexstr == "0xSIGNED"


def test_reconnecting_substrate_heals_stale_socket_then_composes():
    # The exact bug: a stale ws makes the first get_chain_head raise; _ReconnectingSubstrate must
    # rebuild the inner and the following build succeeds on the fresh client.
    fresh = WriteFakeChain()

    class StaleOnce:
        def __init__(self):
            self.calls = 0

        def get_chain_head(self):
            self.calls += 1
            raise OSError(32, "Broken pipe")     # the stale-socket signature

        def __getattr__(self, name):             # everything else would also fail on a real stale ws
            raise OSError(32, "Broken pipe")

    built = {"n": 0}

    def factory():
        # first build → the stale client; after a reconnect → the fresh client
        built["n"] += 1
        return StaleOnce() if built["n"] == 1 else fresh

    wrapper = _ReconnectingSubstrate(factory)
    client = MnembookClient(wrapper)
    # _ensure_live's wrapped get_chain_head raises on the stale inner → wrapper reconnects → fresh
    hexstr = client.build_signed_extrinsic("Metarium", "set_principal_channel", {"channel_id": 7},
                                           keypair="kp")
    assert hexstr == "0xSIGNED"
    assert built["n"] == 2                        # reconnected exactly once
    assert fresh.head_reads == 1                  # the post-reconnect liveness read landed on the fresh inner


# ---- build (compose+sign, no submit) -----------------------------------------------------------

def test_build_signed_extrinsic_plain():
    chain = WriteFakeChain()
    out = MnembookClient(chain).build_signed_extrinsic("Metarium", "set_principal_channel",
                                                       {"channel_id": 7}, keypair="kp", nonce=9)
    assert out == "0xSIGNED"
    assert chain.composed == [("Metarium", "set_principal_channel", {"channel_id": 7})]
    assert chain.signed[0]["nonce"] == 9 and chain.signed[0]["keypair"] == "kp"


def test_build_signed_extrinsic_sudo_wraps():
    chain = WriteFakeChain()
    MnembookClient(chain).build_signed_extrinsic("Metarium", "force_add_node_to_scribe_set",
                                                 {"node": ADDR}, keypair="sudo", sudo=True)
    # inner call composed first, then wrapped as Sudo.sudo
    assert chain.composed[0] == ("Metarium", "force_add_node_to_scribe_set", {"node": ADDR})
    assert chain.composed[1][0] == "Sudo" and chain.composed[1][1] == "sudo"


def test_build_signed_extrinsic_omits_unset_kwargs():
    chain = WriteFakeChain()
    MnembookClient(chain).build_signed_extrinsic("Metarium", "x", {}, keypair="kp")
    s = chain.signed[0]
    assert s["nonce"] is None and s["era"] is None and s["tip"] == 0


# ---- nonce + signing context -------------------------------------------------------------------

def test_account_next_index_passthrough():
    assert MnembookClient(WriteFakeChain(nonce=11)).account_next_index(ADDR) == 11


def test_signing_context_shape():
    ctx = MnembookClient(WriteFakeChain()).signing_context()
    assert ctx == {"genesis": "0xGENESIS", "spec_version": 105,
                   "transaction_version": 1, "metadata_hex": "0xMETA"}


def test_signing_context_without_metadata():
    ctx = MnembookClient(WriteFakeChain()).signing_context(include_metadata=False)
    assert "metadata_hex" not in ctx and ctx["spec_version"] == 105


# ---- opaque submit -----------------------------------------------------------------------------

def test_submit_signed_extrinsic_opaque():
    chain = WriteFakeChain()
    out = MnembookClient(chain).submit_signed_extrinsic("0xdeadbeef")
    assert out["success"] is True and out["block_hash"] == "0xblock"
    assert out["extrinsic_hash"] == "0xext" and out["block_number"] == 42 and out["error"] is None
    assert len(chain.submitted) == 1


def test_receipt_dict_extracts_events():
    # the brain's SignerCloudChain reads ChannelCreated's channel id from receipt["events"]
    class _Ev:
        value = {"event_id": "ChannelCreated", "attributes": [42]}

    class _Rcpt:
        is_success = True
        block_hash = "0xB"
        extrinsic_hash = "0xE"
        block_number = 1
        triggered_events = [_Ev()]

    out = MnembookClient(WriteFakeChain())._receipt_dict(_Rcpt())
    assert out["events"] == [{"event_id": "ChannelCreated", "attributes": [42]}]
    assert out["success"] is True


def test_submit_signed_extrinsic_failure_maps_error():
    chain = WriteFakeChain(submit_success=False)
    out = MnembookClient(chain).submit_signed_extrinsic("0xdeadbeef")
    assert out["success"] is False and "1010" in out["error"]


# ---- prepare / submit_prepared (external-signature path) ---------------------------------------

def test_prepare_signing_payload_auto_nonce():
    chain = WriteFakeChain(nonce=5)
    p = MnembookClient(chain).prepare_signing_payload("Metarium", "set_principal_channel",
                                                      {"channel_id": 7}, ADDR)
    # returns the payload to sign + the reserved nonce; NO call_hex (the spec is re-composed on submit)
    assert p["payload_hex"] == "0xPAYLOAD" and p["nonce"] == 5 and "call_hex" not in p
    assert "extension_unavailable" in p                  # this fake carries no metadata
    assert chain.payloads[0]["nonce"] == 5


def test_submit_prepared_recomposes_from_spec_and_assembles_external_signature():
    chain = WriteFakeChain()
    out = MnembookClient(chain).submit_prepared("Metarium", "set_principal_channel", {"channel_id": 7},
                                                ADDR, "0xabcdef01", nonce=5)
    assert out["success"] is True
    # the call is RE-COMPOSED from the spec (not decoded from hex → no V14 re-encode NotImplementedError)
    assert chain.composed == [("Metarium", "set_principal_channel", {"channel_id": 7})]
    assert chain.signed[0]["signature"] == "0xabcdef01" and chain.signed[0]["nonce"] == 5


class WriteFakeChainNoHead(WriteFakeChain):
    """Fake with no get_chain_head — proves _ensure_live is a no-op for a bare/legacy client."""
    def __getattribute__(self, name):
        if name == "get_chain_head":
            raise AttributeError(name)
        return super().__getattribute__(name)


def test_dial_substrate_is_the_reconnect_wrapped_dial(monkeypatch):
    """`dial_substrate` exists because the custodian toolbox dialed a BARE SubstrateInterface and one
    idle-dropped websocket wedged the warm Cloud Run instance permanently — every read raised
    BrokenPipeError, nothing reconnected, and every retry kept the instance warm enough to never recycle
    (mnembyte join_project, 2026-08-07). Any long-lived holder must dial through the armor, so the armor
    has to be reachable without taking a whole MnembookClient."""
    import mnembook.client as mc

    made = []

    class _Fake:
        def __init__(self, url, ws_options=None):
            made.append(url)
            self.dead = len(made) == 1          # the FIRST connection is the one that idle-drops

        def query(self, *a, **k):
            if self.dead:
                raise BrokenPipeError(32, "Broken pipe")
            return "value"

    # sys.modules injection, not setattr on the real module: `substrateinterface` is a live-only extra
    # that the shared tests venv deliberately lacks, and `dial_substrate` imports it lazily at call time.
    import sys, types
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=_Fake))
    client = mc.dial_substrate("ws://node:9944")
    assert isinstance(client, mc._ReconnectingSubstrate)
    # the wedge scenario: the warm socket is dead; ONE read must reconnect and answer
    assert client.query("Module", "Storage", []) == "value"
    assert len(made) == 2, "the dead socket was never replaced"


def test_connect_dials_through_the_same_armor(monkeypatch):
    """`connect()` and `dial_substrate` must be ONE dial — a second hand-rolled dial path is how the
    toolbox got its unarmored client in the first place."""
    import mnembook.client as mc

    class _Fake:
        def __init__(self, url, ws_options=None):
            self.url = url

    import sys, types
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=_Fake))
    c = mc.connect("ws://node:9944", auto_sign=True)
    assert isinstance(c._client, mc._ReconnectingSubstrate)


def test_reconnect_closes_the_orphaned_inner(monkeypatch):
    """A reconnect must CLOSE the handle it replaces. `SubstrateInterface.__init__` sets
    `self.extensions = ExtensionInterface(self)` — a reference cycle — so a dropped handle is not
    refcount-collectable and its websocket fd lives on until a gen-2 cyclic GC pass; a process-lifetime
    holder that reconnects repeatedly would accumulate live ws fds. The close is best-effort and happens
    AFTER the swap, so a broken close can never cost us the fresh connection."""
    import mnembook.client as mc

    closed, made = [], []

    class _Fake:
        def __init__(self, url, ws_options=None):
            self.url = url
            self.dead = len(made) == 0        # only the FIRST connection is the idle-dropped one
            made.append(self)

        def close(self):
            closed.append(self)

        def query(self, *a, **k):
            if self.dead:
                raise BrokenPipeError(32, "Broken pipe")
            return "value"

    import sys, types
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=_Fake))
    client = mc.dial_substrate("ws://node:9944")
    assert client.query("Module", "Storage", []) == "value"
    assert closed == [made[0]], "the orphaned inner was leaked instead of closed"
    assert client._inner is made[1] and made[1] not in closed, "the FRESH inner must stay open"


def test_reconnect_keeps_the_old_inner_when_the_redial_fails(monkeypatch):
    """If the redial itself fails there is no replacement — the old handle must be kept (and NOT closed),
    so the retry surfaces the real chain error rather than a 'closed connection' of our own making."""
    import mnembook.client as mc

    closed = []

    class _Fake:
        def __init__(self, url, ws_options=None):
            self.calls = 0

        def close(self):
            closed.append(self)

        def query(self, *a, **k):
            self.calls += 1
            raise BrokenPipeError(32, "Broken pipe")

    import sys, types
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(SubstrateInterface=_Fake))
    client = mc.dial_substrate("ws://node:9944")
    first = client._inner

    def _boom():
        raise OSError("node is down")

    monkeypatch.setattr(client, "_factory", _boom)
    with pytest.raises(BrokenPipeError):
        client.query("Module", "Storage", [])
    assert client._inner is first
    assert closed == [], "the surviving handle must not be closed"


# ---- a submit's own round trips -----------------------------------------------------------------

class _CountingChain(WriteFakeChain):
    """`WriteFakeChain` whose runtime lookups, genesis lookups and receipt decoding are COUNTED, the way
    substrate-interface makes them: `create_signed_extrinsic` asks for the genesis hash, and reading
    `is_success` loads the inclusion block's runtime to decode its events."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.metadata = object()
        self.inits, self.genesis_reads = [], 0

    def init_runtime(self, block_hash=None, block_id=None):
        self.inits.append(block_hash)

    def get_block_hash(self, n):
        if n == 0:
            self.genesis_reads += 1
        return super().get_block_hash(n)

    def create_signed_extrinsic(self, call, keypair, **kw):
        self.init_runtime()
        self.get_block_hash(0)
        return super().create_signed_extrinsic(call, keypair, **kw)

    def submit_extrinsic(self, extrinsic, wait_for_inclusion=False, wait_for_finalization=False):
        chain = self
        base = super().submit_extrinsic(extrinsic, wait_for_inclusion, wait_for_finalization)

        class _Lazy(_Receipt):
            @property
            def is_success(self):
                chain.init_runtime(block_hash=self.block_hash)      # decoding the block's events
                return base.is_success

            @is_success.setter
            def is_success(self, v):
                pass
        return _Lazy(is_success=base.is_success, error=base.error_message)


def test_a_submit_asks_for_the_genesis_hash_ONCE_per_connection():
    chain = _CountingChain()
    c = MnembookClient(chain)
    c._submit("channel_added", {"configurator": ADDR}, "kp")
    c._submit("channel_added", {"configurator": ADDR}, "kp")
    assert chain.genesis_reads == 1, f"{chain.genesis_reads} genesis lookups for two signatures"


def test_the_receipt_decodes_under_the_pinned_runtime_and_ONLY_its_own_block_is_trusted():
    """The extrinsic was signed with the pinned spec version and included; that block ran the pinned
    runtime, so its events need no header + runtime-version fetch. Any OTHER named block still does."""
    chain = _CountingChain()
    c = MnembookClient(chain)
    c._submit("channel_added", {"configurator": ADDR}, "kp")
    assert "0xblock" not in chain.inits, "the inclusion block's runtime was re-fetched"
    with c.pinned_runtime():
        chain.init_runtime(block_hash="0xblock")          # a later pin: no longer trusted
        chain.init_runtime(block_hash="0xother")
    assert chain.inits.count("0xblock") == 1 and "0xother" in chain.inits


def test_a_failed_extrinsic_still_raises_with_its_reason():
    import pytest
    from mnembook.client import ChainError
    with pytest.raises(ChainError, match="Invalid Transaction"):
        MnembookClient(_CountingChain(submit_success=False))._submit("channel_added",
                                                                     {"configurator": ADDR}, "kp")


def test_the_pin_does_not_make_OTHER_threads_wait_out_a_submit():
    """The pin's lock guards entry and exit only. Held across the body, a read on another thread would
    wait for a whole inclusion — the serial call this work removes."""
    import threading
    c = MnembookClient(_CountingChain())
    inside, release, done = threading.Event(), threading.Event(), threading.Event()

    def long_submit():
        with c.pinned_runtime():
            inside.set()
            release.wait(5)

    def a_read():
        with c.pinned_runtime():
            pass
        done.set()
    t1 = threading.Thread(target=long_submit); t1.start()
    assert inside.wait(5)
    t2 = threading.Thread(target=a_read); t2.start()
    finished = done.wait(2)
    release.set(); t1.join(); t2.join()
    assert finished, "a second thread's pin waited for the first thread's to end"
    assert "init_runtime" not in vars(c._client), "the patch outlived the last pin"


# ---- the same payload for a browser extension's signPayload --------------------------------------

class _Meta:
    def __init__(self, names):
        self._names = names

    def get_signed_extensions(self):
        return {n: {} for n in self._names}


STD = ["CheckNonZeroSender", "CheckSpecVersion", "CheckTxVersion", "CheckGenesis", "CheckMortality",
       "CheckNonce", "CheckWeight", "ChargeTransactionPayment"]


def test_prepare_offers_the_payload_in_the_shape_an_extension_signs():
    chain = WriteFakeChain(nonce=5)
    chain.metadata = _Meta(STD)
    p = MnembookClient(chain).prepare_signing_payload("Metarium", "set_principal_channel", {"channel_id": 7}, ADDR)
    e = p["extension"]
    assert e == {"address": ADDR, "blockHash": "0xGENESIS", "blockNumber": "0x00000000", "era": "0x00",
                 "genesisHash": "0xGENESIS", "method": "0xCALL", "nonce": "0x00000005", "signedExtensions": STD,
                 "specVersion": "0x00000069", "tip": "0x" + "0" * 32, "transactionVersion": "0x00000001",
                 "version": 4}


def test_a_runtime_with_a_metadata_hash_extension_says_mode_0():
    chain = WriteFakeChain()
    chain.metadata = _Meta(STD + ["CheckMetadataHash"])
    e = MnembookClient(chain).prepare_signing_payload("Metarium", "x", {}, ADDR)["extension"]
    assert e["mode"] == 0


@pytest.mark.parametrize("names,era,why", [
    (STD + ["SomeCustomExtension"], None, "may not know"),
    (STD, {"period": 64, "current": 10}, "mortal era"),
])
def test_an_extension_payload_is_not_offered_when_it_could_be_wrong(names, era, why):
    chain = WriteFakeChain()
    chain.metadata = _Meta(names)
    p = MnembookClient(chain).prepare_signing_payload("Metarium", "x", {}, ADDR, era=era)
    assert "extension" not in p and why in p["extension_unavailable"]


# ---- an identity held in a browser extension: signPayload, never raw signing ---------------------------

class _ExtensionSigner:
    def __init__(self):
        self.ss58_address = ADDR
        self.asked = []

    def sign(self, data):                                # must never be used for an extrinsic
        raise AssertionError("an extrinsic was signed raw")

    def sign_payload(self, payload_bytes, fields, what=""):
        self.asked.append((payload_bytes, fields, what))
        return b"\x07" * 64


class _Payload:
    def to_hex(self):
        return "0xabcd"


def test_an_extension_signer_signs_the_extrinsic_from_its_fields():
    chain = WriteFakeChain(nonce=9)
    chain.metadata = _Meta(STD)
    chain.generate_signature_payload = lambda call, era=None, nonce=0, tip=0, **k: _Payload()
    signer = _ExtensionSigner()
    client = MnembookClient(chain)
    call = chain.compose_call("Metarium", "set_principal_channel", {"channel_id": 7})
    client._extension_signed(call, signer, None, "set_principal_channel")
    raw, fields, what = signer.asked[0]
    assert raw == bytes.fromhex("abcd") and fields["nonce"] == "0x00000009" and fields["method"] == "0xCALL"
    assert what == "set_principal_channel"
    assert chain.signed[-1]["signature"] == "0x" + "07" * 64 and chain.signed[-1]["nonce"] == 9



def test_an_extension_signer_cannot_be_used_for_an_opaque_extrinsic():
    from mnembook.client import ChainError
    chain = WriteFakeChain()
    with pytest.raises(ChainError, match="browser extension"):
        MnembookClient(chain).build_signed_extrinsic("Metarium", "x", {}, _ExtensionSigner())


def test_an_unknown_signed_extension_is_a_chain_error_before_any_popup():
    from mnembook.client import ChainError
    chain = WriteFakeChain()
    chain.metadata = _Meta(STD + ["WeightReclaim"])
    signer = _ExtensionSigner()
    call = chain.compose_call("Metarium", "x", {})
    with pytest.raises(ChainError):
        MnembookClient(chain)._extension_signed(call, signer, 1, "x")
    assert signer.asked == []


# ---- zero-size extensions a newer runtime adds (found by the A12 end-to-end run, 2026-12-05) ------------------

class _Registry:
    def __init__(self, types):
        self.value = {"types": [{"id": i, "type": {"def": d}} for i, d in types.items()]}


class _TypedMeta(_Meta):
    """Signed extensions with their types, as a live Metarium node (polkadot-sdk 2025) reports them."""

    TYPES = {44: {"tuple": []}, 232: {"composite": {"fields": []}}, 244: {"composite": {"fields": []}},
             250: {"composite": {"fields": [{"type": 4}]}}, 4: {"primitive": "u32"}}

    def __init__(self, ext):
        super().__init__(list(ext))
        self._ext = ext
        self.portable_registry = _Registry(self.TYPES)

    def get_signed_extensions(self):
        return self._ext


def _typed(extra):
    ext = {n: {"extrinsic": "scale_info::44", "additional_signed": "scale_info::44"} for n in STD}
    ext.update(extra)
    return _TypedMeta(ext)


def test_zero_size_extensions_of_a_newer_runtime_are_offered_to_a_wallet():
    chain = WriteFakeChain()
    chain.metadata = _typed({"AuthorizeCall": {"extrinsic": "scale_info::232", "additional_signed": "scale_info::44"},
                             "WeightReclaim": {"extrinsic": "scale_info::244", "additional_signed": "scale_info::44"}})
    p = MnembookClient(chain).prepare_signing_payload("Metarium", "x", {}, ADDR)
    assert "extension" in p, p.get("extension_unavailable")
    assert p["extension"]["signedExtensions"][-2:] == ["AuthorizeCall", "WeightReclaim"]


@pytest.mark.parametrize("extra", [
    {"CarriesData": {"extrinsic": "scale_info::250", "additional_signed": "scale_info::44"}},   # a field in extra
    {"CarriesData": {"extrinsic": "scale_info::44", "additional_signed": "scale_info::4"}},     # signed data
    {"CarriesData": {"extrinsic": "scale_info::999", "additional_signed": "scale_info::44"}},   # unknown type
    {"CarriesData": {}},                                                                         # no types at all
])
def test_an_extension_that_is_not_proven_empty_is_still_refused(extra):
    chain = WriteFakeChain()
    chain.metadata = _typed(extra)
    p = MnembookClient(chain).prepare_signing_payload("Metarium", "x", {}, ADDR)
    assert "extension" not in p and "CarriesData" in p["extension_unavailable"]

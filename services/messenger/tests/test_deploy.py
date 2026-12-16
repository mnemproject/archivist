"""messenger.deploy — the cold-start seam that binds the app to a deployment Stack.

The security-critical assertion is make_anchor's `done ⟺ landed`: a write counts only when the anchor
landed AND the live chain root matches the book root."""
from dataclasses import dataclass

from messenger import deploy


@dataclass
class FakeAnchorResult:
    landed: bool
    halted: bool = False
    root_kuri: str = None


class FakeMnembook:
    def __init__(self, chain_root, *, actants=(), listeners=(), whitelist=(), chan_of=None):
        self.chain_root, self.actants, self.listeners = chain_root, list(actants), list(listeners)
        self.whitelist, self.chan_of = set(whitelist), chan_of or {}

    def channel_custodian_metadata(self, cid):
        return self.chain_root

    def channel_actants(self, cid):
        return self.actants

    def channel_listeners(self, cid):
        return self.listeners

    def is_node_in_scribe_set(self, addr):
        return addr in self.whitelist

    def principal_channel_of(self, addr):
        return self.chan_of.get(addr)


class FakeInventory:
    def read_principal(self, cid):
        return None


class FakeStack:
    def __init__(self, mnembook, landed=True, halted=False):
        self.mnembook, self.inventory = mnembook, FakeInventory()
        self._landed, self._halted = landed, halted
        self.bases = []                      # every from_root the anchor was PINNED to (the audit)

    def anchor_book(self, book_uuid, channel_id, *, signer, committed_at, from_root=None):
        self.bases.append(from_root)
        return FakeAnchorResult(self._landed, self._halted,
                                self.mnembook.chain_root if self._landed else None)


class FakeBook:
    def __init__(self, root="ROOT_KURI"):
        self.root_kuri = root
        self.loaded = []                     # every root the book was rebased to (the HALT recovery)

    def load(self, root):
        self.loaded.append(root)
        self.root_kuri = root


def _verify(_a, _m, _s):
    return True


def test_make_anchor_requires_landed_and_matching_chain_root():
    # landed + chain root matches book root -> True; the CAS base is PINNED to the tree's known root
    st = FakeStack(FakeMnembook("ROOT_KURI"), landed=True)
    assert deploy.make_anchor(st, FakeBook(), "b", 7, "signer")("2026-07-06T10:00:00Z") is True
    assert st.bases == ["ROOT_KURI"]         # pinned at build time — never read at anchor time
    # landed but chain root diverged -> False (another writer, or anchor raced)
    st2 = FakeStack(FakeMnembook("OTHER_ROOT"), landed=True)
    assert deploy.make_anchor(st2, FakeBook(), "b", 7, "signer")("2026-07-06T10:00:00Z") is False
    # not landed -> False regardless
    st3 = FakeStack(FakeMnembook("ROOT_KURI"), landed=False)
    assert deploy.make_anchor(st3, FakeBook(), "b", 7, "signer")("2026-07-06T10:00:00Z") is False


def test_make_anchor_halt_rebases_to_the_drains_root_and_the_retry_converges():
    """The second-writer race (a relay drain on the same mailbox book): the pinned anchor HALTs — never
    clobbers — the book is reloaded to the drain's root, the 503 retry re-deposits on the fresh tree,
    and the next anchor lands pinned to the ADVANCED base. Both writes survive."""
    book = FakeBook("ROOT_KURI")
    mb = FakeMnembook("DRAIN_ROOT")          # the drain moved the chain past our base
    st = FakeStack(mb, landed=False, halted=True)
    anchor = deploy.make_anchor(st, book, "b", 7, "signer")

    assert anchor("t0") is False             # refused, not clobbered
    assert st.bases == ["ROOT_KURI"]         # the anchor was pinned to OUR base…
    assert book.loaded == ["DRAIN_ROOT"]     # …and the book rebased to the DRAIN's root for the retry

    # the client retries (idempotent re-deposit onto the fresh tree) — now the anchor lands
    st._landed, st._halted = True, False
    mb.chain_root = "MERGED_ROOT"
    book.root_kuri = "MERGED_ROOT"           # the re-deposit cascaded off DRAIN_ROOT
    assert anchor("t1") is True
    assert st.bases == ["ROOT_KURI", "DRAIN_ROOT"]   # the retry pinned the ADVANCED base


def test_resolve_enc_key_none_when_no_principal():
    mb = FakeMnembook("ROOT", chan_of={})       # no channel for the address -> find_principal returns None
    resolve = deploy.make_resolve_enc_key(principal_channel_of=mb.principal_channel_of,
                                          read_principal=FakeInventory().read_principal, verify=_verify)
    assert resolve("5NoSuchPrincipal") is None


def test_build_app_selects_roster_from_spec():
    st = FakeStack(FakeMnembook("ROOT", actants=["5A"], listeners=["5L"], whitelist={"5W"}))
    app = deploy.build_app(st, book=FakeBook(), key=b"k", book_uuid="b", channel_id=7, signer="op",
                           roster_spec="channel_members:7", verify=_verify)
    from starlette.testclient import TestClient
    assert TestClient(app).get("/healthz").json()["roster"] == "channel_members"


def test_the_deployed_assembly_offers_no_hook_registration_without_a_deliverer():
    """THE SEAM: `create_app` has always accepted `notify`, and this assembly — the only thing that
    assembles the service — never passed it and had no parameter to pass it through. So every real
    deployment mounted `POST /hooks`, answered `201 {"registered": …}`, and could not deliver a single
    notice. With no deliverer the route must not be there at all."""
    st = FakeStack(FakeMnembook("ROOT", actants=["5A"]))
    app = deploy.build_app(st, book=FakeBook(), key=b"k", book_uuid="b", channel_id=7, signer="op",
                           roster_spec="open", verify=_verify)
    assert "/hooks" not in {r.path for r in app.routes}


def test_a_wired_deliverer_reaches_the_app_through_build_app():
    """…and the passthrough is real: hand `build_app` a deliverer and the registration surface appears.
    Pinned on the ROUTE TABLE, so a passthrough that stops halfway (accepted here, dropped before
    `create_app`) cannot pass — which is exactly the shape of the defect this is about."""
    st = FakeStack(FakeMnembook("ROOT", actants=["5A"]))
    app = deploy.build_app(st, book=FakeBook(), key=b"k", book_uuid="b", channel_id=7, signer="op",
                           roster_spec="open", verify=_verify, notify=lambda url, secret, payload: None)
    assert "/hooks" in {r.path for r in app.routes}


class _Stop(Exception):
    """Ends live_app at the assertion point — nothing past build_stack is under test here."""


def test_live_app_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    """THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `live_app` dialed a bare
    `SubstrateInterface(url=rpc)` and handed it to `build_stack`; substrate-interface holds a long-lived
    websocket and does NOT auto-reconnect, so in a warm Cloud Run instance one idle-dropped socket turned
    every later chain read into an uncaught BrokenPipeError — permanently, because each failed retry kept
    the instance warm enough that it never recycled.

    Asserted STRUCTURALLY — on the IDENTITY of the object handed to `build_stack` — never on source text:
    a text pin is satisfied by a comment mentioning `dial_substrate`, and pinning one spelling of the old
    dial lets `SubstrateInterface(rpc)` restore the bug untouched. Every import in `live_app` is call-time
    lazy, so the whole tree is faked here (`mnembook`/`bootstrap` are not on this suite's path, and
    `substrateinterface` is a live-only extra the shared venv lacks)."""
    import sys
    import types

    import pytest

    sentinel = object()
    seen = {}

    def _build_stack(config, **kw):
        seen.update(kw)
        raise _Stop

    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))
    monkeypatch.setitem(sys.modules, "substrateinterface", types.SimpleNamespace(
        Keypair=types.SimpleNamespace(
            create_from_mnemonic=lambda *a, **k: types.SimpleNamespace(ss58_address="5Operator"))))
    monkeypatch.setitem(sys.modules, "bootstrap.stack", types.SimpleNamespace(build_stack=_build_stack))
    monkeypatch.setitem(sys.modules, "bootstrap.plan",
                        types.SimpleNamespace(default_config=lambda *a, **k: object()))
    monkeypatch.setenv("MNEM_RPC", "ws://node:9944")
    monkeypatch.setenv("MNEM_OPERATOR_MNEMONIC", "//Alice")
    monkeypatch.setenv("MESSENGER_BOOK_UUID", "messages-book-uuid")
    monkeypatch.setenv("MESSENGER_CHANNEL_ID", "6")
    monkeypatch.setenv("MNEM_CONTENT_KEY_HEX", "aa" * 32)
    monkeypatch.delenv("MNEM_CLOUD_STORE_REF", raising=False)
    monkeypatch.delenv("MNEM_KEYRING_PATH", raising=False)

    with pytest.raises(_Stop):
        deploy.live_app()
    assert seen["chain_client"] is sentinel, \
        "messenger no longer dials the chain through the reconnect armor"

"""The on-node push-watcher's PROJECTION scope (services/index/ops/push-watcher.py).

Incident 2026-08-31: the watcher POSTed a projection-event for EVERY rooted book on the tenant chain,
including b0273ce6 (channel 23) — a book the mnembyte custodian only GOVERNS (channel `custodian`) but
does not AUTHOR (not an actant), whose bytes live in another principal's content plane and are never in
this index's store. Each event enqueued an adopt that could only ack `unserved`.

The scope is the channels a CONTENT-AUTHOR (the deployment CUSTODIAN) is an ACTANT on. Two ways to get
the identity wrong, both pinned here because the first shipped and was caught live (`served_channels=2`):
  - filter on the push SIGNER (`_KP`, a narrow runtime key on ch1/ch2 only) → drops every other authored
    channel;
  - filter on the channel `custodian` field → one custodian owns all channels → excludes nothing.
"""
import importlib.util
import os

os.environ.setdefault("INDEX_URL", "https://index.test")
os.environ.setdefault("MNEM_PUSH_MNEMONIC",
                      "bottom drive obey lake curtain smoke basket hold race lonely fit walk")

_HERE = os.path.dirname(__file__)
_WATCHER = os.path.normpath(os.path.join(_HERE, "..", "ops", "push-watcher.py"))


def _load():
    spec = importlib.util.spec_from_file_location("push_watcher_mod", _WATCHER)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


CUST = "5FqQU9xLkx2zucY8ygjwYNZpWFWHBYcsz4Jq4ugKYUJjWppi"     # the CONTENT AUTHOR / custodian
SIGNER = "5E25wr8Yb13DqriqdRzGrELannFUSKPzx4o3ZfWTKsXZAHkB"   # the push runtime key — ch1/ch2 actant only
FOREIGN = "5DWxCWZgQsVorueReGtUVbtXq18ykPvmU5UnzzEviqf9jYLC"   # ch23's sole actant, home elsewhere

# The real tenant shape, minimised. CUST is an actant on every authored channel (1,2,3); SIGNER only on
# 1,2; ch23 has CUST as custodian but FOREIGN as the sole actant; ch16 is rooted-but-actant-less.
CHANNELS = {
    1:  {"actants": [CUST, SIGNER], "custodian": CUST},
    2:  {"actants": [CUST, SIGNER, FOREIGN], "listeners": [], "custodian": CUST},
    3:  {"actants": [CUST, "5F74YzjGWSGkvaHz3CFHbQwNcPC9D8gFTv5NrkD9bKn2wEnx"], "custodian": CUST},
    23: {"actants": [FOREIGN], "listeners": [FOREIGN], "custodian": CUST},   # the b0273ce6 case
    16: {"actants": [], "custodian": CUST},
}


def test_scope_is_the_custodian_not_the_signer():
    m = _load()
    # correct: the CUSTODIAN's authored channels — includes ch3 and the governed ch23
    assert m._served_channels(CHANNELS, [CUST]) == {1, 2, 3, 16, 23}
    assert 23 in m._served_channels(CHANNELS, [CUST])   # governed-only books are served now; the adopt acks them

    # WRONG #1 (the bug that shipped): filtering on the push signer drops authored ch3 — a strict,
    # lossy subset. This is exactly the live `served_channels=2` regression.
    assert m._served_channels(CHANNELS, [SIGNER]) == {1, 2}
    assert m._served_channels(CHANNELS, [SIGNER]) < m._served_channels(CHANNELS, [CUST])

    # (2026-12-12: the custodian field now serves too — a provisioned book seats only its person — so ch23
    # is served; the adopt acks a book the index does not hold. The signer mistake above stays pinned.)
    assert all(v["custodian"] == CUST for v in CHANNELS.values())


def test_events_skip_the_unserved_channel_even_on_a_root_change():
    m = _load()
    chans = {**CHANNELS, 99: {"actants": [FOREIGN], "listeners": [], "custodian": FOREIGN}}
    books = {"book-ch3": 3, "other-custodian": 99}
    served = m._served_channels(chans, [CUST])
    roots = {3: "blake3://aaa", 99: "blake3://zzz"}    # BOTH roots are new (last_roots empty)
    events = m._events_to_push(books, served, lambda c: roots.get(c), {})
    assert ("book-ch3", 3, "blake3://aaa") in events   # authored + changed → pushed
    assert all(cid != 99 for _, cid, _ in events)      # another custodian's book skipped DESPITE its root changing

    # positive control: with filtering disabled the SAME ch23 root-change WOULD push.
    all_events = m._events_to_push(books, None, lambda c: roots.get(c), {})
    assert any(cid == 99 for _, cid, _ in all_events)


def test_refactor_preserves_event_driven_and_empty_root_skips():
    m = _load()
    books = {"book-ch3": 3}
    served = {3}
    assert m._events_to_push(books, served, lambda c: "blake3://aaa", {3: "blake3://aaa"}) == []
    assert m._events_to_push(books, served, lambda c: None, {}) == []


def test_loop_scopes_by_CUSTODIANS_not_the_signer():
    """Wiring pin for the exact regression: the projection loop must pass CUSTODIANS (the content
    authors) into _served_channels, never `_KP.ss58_address` (the narrow push signer)."""
    src = open(_WATCHER).read()
    served_line = next(l for l in src.splitlines() if "_served_channels(client.channels_snapshot" in l)
    assert "CUSTODIANS" in served_line
    assert "_KP.ss58_address" not in served_line


def test_a_book_the_custodian_made_for_a_person_is_served():
    m = _load()
    person = "5GVuGR8zQZrwVmAJi7NYhJ6B2dtbgYVxkhv7EQDoQRmgfLoM"   # the only actant of a provisioned book
    chans = {**CHANNELS, 48: {"actants": [person], "listeners": [], "custodian": CUST}}
    assert 48 in m._served_channels(chans, [CUST])
    # the actant rule still serves a channel whose custodian field names someone else
    other = {7: {"actants": [CUST], "custodian": FOREIGN}}
    assert m._served_channels(other, [CUST]) == {7}
    # the field is not a free pass for another custodian's scope
    assert m._served_channels(chans, [FOREIGN]) == {2, 23}


# ---- the commit head: an unreadable one WAITS, it is never pushed unstamped -------------------------

class _HeadClient:
    def __init__(self, head=None, fail=False):
        self.head, self.fail = head, fail

    def channel_commit_head(self, cid):
        if self.fail:
            raise TimeoutError("read timed out")
        return self.head


def test_the_change_carries_the_commit_head_so_the_adopt_stamps_rows():
    m = _load()
    assert m._change_for(_HeadClient(head="blake3://c2"), "bk", 3, "blake3://r2") == {
        "channel_id": 3, "book_uuid": "bk", "to_root": "blake3://r2", "commit_kuri": "blake3://c2"}


def test_a_channel_with_no_commit_yet_is_pushed_without_one():
    m = _load()
    assert m._change_for(_HeadClient(head=None), "bk", 3, "blake3://r2") == {
        "channel_id": 3, "book_uuid": "bk", "to_root": "blake3://r2"}


def test_an_unreadable_head_waits_instead_of_pushing_unstamped():
    """mnembyte 614fc34f (2026-12-02): pushed without its commit, the filing's row never got its
    `created_commit`, and the custodian console could not decide the request. None = skip this cycle;
    `last_roots` is not advanced, so the next cycle pushes it again, with its head."""
    m = _load()
    assert m._change_for(_HeadClient(fail=True), "bk", 3, "blake3://r2") is None


def test_the_loop_skips_a_waiting_event_and_does_not_mark_its_root_seen():
    import inspect
    src = inspect.getsource(_load()._run_loop)
    wait = src.index("if change is None:")
    assert src.index("continue", wait) < src.index("last_roots[int(cid)] = root"), \
        "a waiting event must skip before last_roots advances"

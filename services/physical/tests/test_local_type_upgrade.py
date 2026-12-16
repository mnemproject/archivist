"""Register-or-UPGRADE for book-local yTypes (#411 F1) — `Inventory._ensure_record_type` /
`ensure_book_registration_type` over a REAL persisted inventory book.

The write paths used to register a book-local type if-absent-only, so a book provisioned by an older build
never learned a new property — and `Databook.file_record` validates `strict=True`
(`additionalProperties: False`) against THAT BOOK's own `/.ytypes/<name>.ytype`, so the first record carrying
the new field was rejected on every pre-existing ledger. These tests pin the version comparison, the no-op
on a current book, and the never-downgrade rule against real leaves.
"""
import copy

import pytest
from _invkit import ChainedMnembook, make_book

from content.book_local_types import (TYPE_ABSENT, TYPE_AHEAD, TYPE_CURRENT, TYPE_MAJOR_MISMATCH,
                                      TYPE_STALE, local_type_state, read_local_type)
from physical.app_registry import BOOK_REGISTRATION_LOCAL_TYPE, build_book_registration

NOW = "2026-07-28T00:00:00Z"


def _pre_411() -> dict:
    """The `book_registration` doc as live ledgers carry it: v1.0.0, no `origin_request` property."""
    doc = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    doc["$version"] = "1.0.0"
    doc["schema"]["properties"].pop("origin_request")
    return doc


def _inv(tmp_path):
    return make_book(tmp_path / "content", mnembook=ChainedMnembook())


def _doc(inv):
    return read_local_type(inv._tree, "book_registration", key=inv.key)


def test_the_shipped_type_doc_declares_the_field_and_a_bumped_version():
    # the bump is load-bearing, not decoration: `local_type_state` is version-driven, so shipping the new
    # property at the OLD $version would leave every existing ledger un-upgraded and rejecting it.
    assert "origin_request" in BOOK_REGISTRATION_LOCAL_TYPE["schema"]["properties"]
    assert BOOK_REGISTRATION_LOCAL_TYPE["$version"] != "1.0.0"


def test_local_type_state_reads_the_books_own_copy(tmp_path):
    inv = _inv(tmp_path)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_ABSENT
    inv.define_type(_pre_411(), signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_STALE
    inv.ensure_book_registration_type(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_CURRENT
    # a MINOR-ahead book (still an ADDITIVE superset of this build's doc) is left alone: TYPE_AHEAD. This
    # pins never-downgrade for the additive case; the MAJOR case gets its own verdict (D1, below).
    ahead = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    ahead["$version"] = "1.9.0"
    inv.define_type(ahead, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_AHEAD


def test_a_major_version_gap_is_its_own_verdict_both_directions(tmp_path):
    # D1 / #411-gate N1: `local_type_state` used to fold a MAJOR gap into STALE (older book) or AHEAD
    # (newer book) — the additive-superset assumption those verdicts rest on. A MAJOR bump is explicitly
    # NON-additive (property REMOVAL), so it gets TYPE_MAJOR_MISMATCH in BOTH directions and NO
    # auto-reconcile. Pinned both ways: reverting to a plain tuple compare (STALE/AHEAD) fails here.

    # direction 1 — the book is a MAJOR AHEAD (2.0.0 vs this build's 1.1.0): not a guaranteed superset,
    # so NOT the additive TYPE_AHEAD.
    inv = _inv(tmp_path)
    book_ahead = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    book_ahead["$version"] = "2.0.0"
    inv.define_type(book_ahead, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_MAJOR_MISMATCH
    # and the write path leaves the book's copy ALONE — no auto-upgrade over a non-additive boundary.
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is None
    assert _doc(inv)["$version"] == "2.0.0"

    # direction 2 — this build is a MAJOR AHEAD of the book (build 2.0.0 vs book 1.0.0): NOT the additive
    # TYPE_STALE (an auto-upgrade would strip the book's records' properties). Same verdict, hands off.
    inv2 = _inv(tmp_path / "two")
    inv2.define_type(_pre_411(), signer="cust", if_absent=False)   # book at 1.0.0
    inv2.anchor(signer="cust", committed_at=NOW)
    build_major = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    build_major["$version"] = "2.0.0"
    assert local_type_state(inv2._tree, build_major, key=inv2.key) == TYPE_MAJOR_MISMATCH


def test_ensure_upgrades_a_stale_ledger_and_the_new_field_then_files(tmp_path):
    inv = _inv(tmp_path)
    inv.define_type(_pre_411(), signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)

    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is not None
    assert _doc(inv)["$version"] == BOOK_REGISTRATION_LOCAL_TYPE["$version"]
    assert "origin_request" in _doc(inv)["schema"]["properties"]

    # the strict-validated write that the stale doc would have refused
    inv.file_book_registration(
        build_book_registration("b-1", 11, "loops", purpose="notes", origin_request="req-1"),
        signer="cust", committed_at=NOW)
    (reg,) = inv.list_book_registrations()
    assert reg["origin_request"] == "req-1"


def test_ensure_is_a_no_op_on_a_current_ledger(tmp_path):
    inv = _inv(tmp_path)
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is not None   # absent → files
    before = inv._tree.resolve("/.ytypes/book_registration.ytype")
    # no leaf, no anchor: this is the common path (every registration on an up-to-date tenant).
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is None
    assert inv.pending == ()
    assert inv._tree.resolve("/.ytypes/book_registration.ytype") == before


def test_ensure_never_downgrades_a_ledger_that_is_ahead(tmp_path):
    # writing our older doc back would strip properties the newer build's already-filed records depend on;
    # refusing outright would hard-break exactly the deployments that are ahead. Leave it, keep going.
    inv = _inv(tmp_path)
    ahead = copy.deepcopy(BOOK_REGISTRATION_LOCAL_TYPE)
    ahead["$version"] = "1.9.0"
    ahead["schema"]["properties"]["future_field"] = {"type": "string"}
    inv.define_type(ahead, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)

    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is None
    assert _doc(inv)["$version"] == "1.9.0"
    assert "future_field" in _doc(inv)["schema"]["properties"]
    # our own records still validate against the newer superset doc
    inv.file_book_registration(
        build_book_registration("b-1", 11, "loops", purpose="notes", origin_request="req-1"),
        signer="cust", committed_at=NOW)
    (reg,) = inv.list_book_registrations()
    assert reg["origin_request"] == "req-1"


def _drifted(doc: dict, drop: tuple) -> dict:
    """`doc` as a pre-drift book carries it: frozen at 1.0.0, without the properties it later gained."""
    out = copy.deepcopy(doc)
    out["$version"] = "1.0.0"
    for prop in drop:
        out["schema"]["properties"].pop(prop, None)
    out["schema"]["required"] = [r for r in out["schema"].get("required", []) if r not in drop]
    return out


@pytest.mark.parametrize("module,const,type_name,drop,build,file_method", [
    # `agent` — define_agent_type had no production caller at all.
    ("physical.agents", "AGENT_LOCAL_TYPE", "agent", ("skill_source", "reads_channels", "trigger"),
     lambda m: m.build_agent("custodian-loop", "mnem-request-loop", run_as_loop=True,
                             reads_channels=[2], trigger="chain_watch"),
     "file_agent"),
    # `cloudrun_service` — commission.py registered it if-absent-only (`try resolve / except NotInTree`).
    ("physical.cloudrun", "CLOUDRUN_LOCAL_TYPE", "cloudrun_service", ("mcp", "durability", "shared"),
     lambda m: m.build_cloudrun_service("worker", "svc-1", mcp=True, durability="ephemeral", shared=False),
     "file_cloudrun_service"),
    # `watch_subscription` — define_subscription_type had NO caller anywhere in the tree.
    ("physical.subscriptions", "WATCH_SUBSCRIPTION_LOCAL_TYPE", "watch_subscription",
     ("watcher_kind", "hmac_key_env"),
     lambda m: m.build_subscription(2, hook_kind="command", command=["true"], created_at=NOW,
                                    watcher_kind="agent", hmac_key_env="HMAC"),
     "file_subscription"),
])
def test_every_bumped_doc_reaches_a_version_aware_write_path(tmp_path, module, const, type_name, drop,
                                                             build, file_method):
    """gate F1 on #422, generalised: a `$version` bump is only worth anything if a WRITE path consults
    `local_type_state`. Five of the ten bumped docs reached no such path, so the bump was INERT — worse than
    no bump, because it looks fixed. Each `file_*` now ensures its own type; this drives that from a
    PRE-DRIFT book per doc (`request` has its own suite; `live_stream_card` is pinned in the content suite).

    Reverting any `ensure_*_type` call in `Inventory.file_*` turns the corresponding case RED with
    `YObjValidationError <type>: Additional properties are not allowed`."""
    import importlib

    mod = importlib.import_module(module)
    doc = getattr(mod, const)
    inv = _inv(tmp_path)
    inv.define_type(_drifted(doc, drop), signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, doc, key=inv.key) == TYPE_STALE

    getattr(inv, file_method)(build(mod), signer="cust", committed_at=NOW)   # would raise pre-fix
    stored = read_local_type(inv._tree, type_name, key=inv.key)
    assert stored["$version"] == doc["$version"]
    for prop in drop:
        assert prop in stored["schema"]["properties"], prop


def test_an_unparseable_stored_version_upgrades_rather_than_pinning_at_major_mismatch(tmp_path):
    # gate F4 on #422: the MAJOR gate must test PARSEABILITY, not non-emptiness. `_semver` sorts an
    # unparseable `$version` as the OLDEST (its documented contract), so a stored `"v1.1.0"` must read as
    # STALE and get UPGRADED. Gating on non-blankness instead made it `(0,1,0)` → major 0 ≠ our 1 →
    # TYPE_MAJOR_MISMATCH, i.e. pinned forever, hands-off, with the next record write hard-failing.
    inv = _inv(tmp_path)
    malformed = _pre_411()
    malformed["$version"] = "v1.1.0"                    # a real-world typo shape: the leading "v"
    inv.define_type(malformed, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)

    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_STALE
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is not None
    assert _doc(inv)["$version"] == BOOK_REGISTRATION_LOCAL_TYPE["$version"]
    assert "origin_request" in _doc(inv)["schema"]["properties"]


def test_app_runtime_is_pinned_at_a_major_version_and_hands_off(tmp_path):
    """gate F2 on #422 — `app_runtime` is the one doc whose drift was MIXED (ADDED `environments` +
    `runtime_class`, REMOVED seven top-level properties into the per-environment shape) at a frozen 1.0.0.
    It IS on the version-aware path (`bootstrap.app_install._ensure_local_type`), where 1.0.0 == 1.0.0 read
    as TYPE_CURRENT → no upgrade → a pre-restructure custodian ledger REJECTS every current record. 2.0.0
    turns that into TYPE_MAJOR_MISMATCH: hands off + a loud warning, which is the right answer for a removal
    (a MINOR bump would auto-upgrade and STRIP the seven). Pinned in both directions."""
    from physical.app_runtime import APP_RUNTIME_LOCAL_TYPE

    assert APP_RUNTIME_LOCAL_TYPE["$version"] == "2.0.0"
    assert APP_RUNTIME_LOCAL_TYPE["schema"]["properties"].keys() >= {"environments", "runtime_class"}
    assert "environments" in APP_RUNTIME_LOCAL_TYPE["schema"]["required"]

    pre_restructure = copy.deepcopy(APP_RUNTIME_LOCAL_TYPE)
    pre_restructure["$version"] = "1.0.0"
    for added in ("environments", "runtime_class"):
        pre_restructure["schema"]["properties"].pop(added)
    pre_restructure["schema"]["required"] = [r for r in pre_restructure["schema"]["required"]
                                             if r != "environments"]
    for removed in ("cloudrun_ref", "data_books", "endpoint", "ingress", "public_host", "request_book",
                    "status"):
        pre_restructure["schema"]["properties"][removed] = {"type": "string"}

    inv = _inv(tmp_path)
    inv.define_type(pre_restructure, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, APP_RUNTIME_LOCAL_TYPE, key=inv.key) == TYPE_MAJOR_MISMATCH
    # the version-aware register path leaves the ledger ALONE — no auto-strip of the seven
    assert inv.define_type(APP_RUNTIME_LOCAL_TYPE, signer="cust", if_absent=True) is None
    assert read_local_type(inv._tree, "app_runtime", key=inv.key)["$version"] == "1.0.0"

    # a FRESH book is unaffected: ABSENT still files the current doc outright.
    fresh = _inv(tmp_path / "fresh")
    assert local_type_state(fresh._tree, APP_RUNTIME_LOCAL_TYPE, key=fresh.key) == TYPE_ABSENT
    fresh.define_app_runtime_type(signer="cust", committed_at=NOW)
    assert read_local_type(fresh._tree, "app_runtime", key=fresh.key)["$version"] == "2.0.0"


def test_a_missing_version_sorts_oldest_and_upgrades(tmp_path):
    # a pre-versioning doc (no `$version` at all) must be treated as the OLDEST, not as equal-or-newer.
    inv = _inv(tmp_path)
    unversioned = _pre_411()
    unversioned.pop("$version")
    inv.define_type(unversioned, signer="cust", if_absent=False)
    inv.anchor(signer="cust", committed_at=NOW)
    assert local_type_state(inv._tree, BOOK_REGISTRATION_LOCAL_TYPE, key=inv.key) == TYPE_STALE
    assert inv.ensure_book_registration_type(signer="cust", committed_at=NOW) is not None
    assert "origin_request" in _doc(inv)["schema"]["properties"]

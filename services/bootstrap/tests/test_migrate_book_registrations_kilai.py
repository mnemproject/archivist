"""ops/migrate-book-registrations.py — the KILAI (shallow, node-less) write path of the flat→grouped
book_registration migration (PR 4 of docs/book-registration-project-shard-plan.md).

The DIRECT (node-attached) path is covered by `services/physical/tests/test_migrate_book_registrations.py`.
This file proves the path the LIVE tenant run actually takes: `plan_migration` (chain-free) →
`migrate_via_kilai` (shallow clone, N stages, ONE `push_shallow`) over the faithful chain double.

Reuses the shallow harness from `test_kilai_local.py` (the CachingProxyBackend LOCAL store over an ORIGIN
store that `ops/kilai.py --shallow` installs, and its cold ORIGIN-SIDE reader at the live chain root) —
the origin book here is a real persisted `physical.inventory.PrincipalBook` holding OLD flat
`/book_registrations/<reg_uuid>.yobj` leaves. Asserted:
  1. every migrated book is readable at its GROUPED path by a COLD origin-side reader at the live root
     (the closure crossed — not just a root flip);
  2. N records cost EXACTLY ONE chain root advance (the whole reason for the rewrite: the direct path
     submits one `add_arikuri` extrinsic per record);
  3. a re-plan against the NEW origin root is a no-op (idempotent);
  4. a PRE-#255 legacy (app_id-only) record lands under the NEW-seed `project_uuid(project_id)` the
     readers query — NOT the legacy `app_uuid` seed (the #397 gate finding, preserved through kilai);
  5. the kilai-staged leaf is BYTE-IDENTICAL to the one `file_book_registration` writes directly;
  6. (F2, #400) `plan_migration`'s validation gate is the BOOK'S OWN type registry — the same gate
     `Databook.file_record` runs — so the kilai path can no longer accept what the direct path rejects;
  7. (F6, #400) one invalid record does not abort the plan, and the CLI FAILS CLOSED rather than
     half-migrating around it.
"""
import importlib.util
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

import pytest  # noqa: E402

from _metarium_fake import MetariumFake  # noqa: E402

from content.schema import validate_yobj  # noqa: E402
from content.tree import canonical_json  # noqa: E402
from physical.app_registry import (BOOK_REGISTRATION_LOCAL_TYPE,  # noqa: E402
                                   BOOK_REGISTRATION_YTYPE, app_uuid, build_book_registration,
                                   normalize_project, project_uuid)
from physical.inventory import _TAXONOMY  # noqa: E402

# THE shallow harness — reused wholesale (same chain double, same CachingProxyBackend wiring, same cold
# origin-side reader, same KEY/CID/timestamps) rather than re-derived here.
from test_kilai_local import (CID, KEY, T1, T2, _origin_read_data,  # noqa: E402
                              _shallow_local, _stack)

BOOK = "BK"                     # `_origin_read_data` reads book "BK" — keep the harness's book uuid
SIGNER = "op"

_CLI = os.path.join(_REPO, "ops", "migrate-book-registrations.py")
_spec = importlib.util.spec_from_file_location("migrate_book_registrations_cli_kilai", _CLI)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


# THE pre-#255 `book_registration` type doc a not-yet-updated tenant book still carries in its own
# `/.ytypes/`: app_id/app_uuid only, NO project_id/project_uuid. The closure comes from
# `validate_yobj(strict=True)`, which merges `additionalProperties: False` into the RESOLVED schema
# (`schema.py:158`) — so the re-keyed record's `project_id`/`project_uuid` are "additional properties"
# against THIS registry and are rejected: exactly what the #400 gate saw.
# NB don't bother declaring `additionalProperties` in the doc below. `_resolve` (`schema.py:57-71`) copies
# only `properties` and `required` out of each type doc, so a locally-declared value is DISCARDED — inert,
# neither helping nor (as an earlier revision of this comment claimed) rejecting base.ytype's own fields.
# Relying on `strict=True` is what both gates actually do.
PRE_255_BOOK_REGISTRATION_TYPE: dict = {
    **BOOK_REGISTRATION_LOCAL_TYPE,
    "description": "PRE-#255 book_registration: owning app named by app_id/app_uuid; no project_* fields.",
    "schema": {"type": "object",
               "properties": {"book_uuid": {"type": "string"}, "channel_id": {"type": "integer"},
                              "app_id": {"type": "string"}, "app_uuid": {"type": "string"},
                              "purpose": {"type": "string"}, "status": {"type": "string"}},
               "required": ["book_uuid", "channel_id", "app_id", "app_uuid", "status"]},
}


def _legacy_flat_reg(book_uuid, channel_id, app_id, *, purpose="pre-rename"):
    """A PRE-#255 flat registration leaf: app_id/app_uuid, NO project_id/project_uuid."""
    return {"ytype": BOOK_REGISTRATION_YTYPE, "ytype_label": "Book Registration",
            "name": book_uuid, "label": f"{app_id}:{book_uuid}", "description": "pre-rename", "graph": [],
            "uuid": f"u-{book_uuid}", "book_uuid": book_uuid, "channel_id": channel_id,
            "app_id": app_id, "app_uuid": app_uuid(app_id),
            "purpose": purpose, "status": "active"}


def _planned_shape(rec):
    """What `plan_migration` hands the writers: `normalize_project` then RE-KEY project_uuid to the NEW
    seed. Reproduced here so a test can feed the SAME record to `file_book_registration` directly."""
    norm = normalize_project(rec)
    norm["project_uuid"] = project_uuid(norm["project_id"])
    return norm


def _inventory_origin(tmp_path, name="origin", type_doc=None):
    """An ORIGIN deployment whose book "BK" is a real persisted `PrincipalBook` with the book-local
    `book_registration` type defined and anchored — the tenant inventory the migration runs over.
    `type_doc` overrides the CURRENT type with an older one (a tenant book that predates #255); it goes
    through `_define_record_type` — the very path `define_book_registration_type` uses."""
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {SIGNER}, set(), None
    stack = _stack(chain, tmp_path, name)
    inv = mig.open_inventory(stack, BOOK, CID, KEY)
    if type_doc is None:
        inv.define_book_registration_type(signer=SIGNER, committed_at=T1)
    else:
        inv._define_record_type(type_doc, signer=SIGNER, committed_at=T1)
    return stack, chain, inv


def _file_flat(inv, reg):
    """File a reg at the OLD flat path (`/book_registrations/<reg_uuid>.yobj`) — a pre-migration leaf.
    Same helper the physical-side migrator test uses."""
    return inv._file_record(reg, f"/book_registrations/{reg['uuid']}.yobj",
                            BOOK_REGISTRATION_YTYPE, signer=SIGNER, committed_at=T1)


def _run_kilai(tmp_path, origin_stack, chain, inv, *, now=T2):
    """PLAN (chain-free) then the kilai SHALLOW write: clone O(1), stage every action, ONE push_shallow."""
    local_stack, _cache = _shallow_local(chain, tmp_path, origin_stack)
    actions, counts = mig.plan_migration(inv)
    dep_dir = str(tmp_path / "wt")
    os.makedirs(dep_dir, exist_ok=True)
    kl, res = mig.migrate_via_kilai(book_uuid=BOOK, channel=CID, actions=actions,
                                    origin_stack=origin_stack, local_stack=local_stack, key=KEY,
                                    signer=SIGNER, dep_dir=dep_dir, now=now)
    return actions, counts, kl, res


def _cold_grouped(origin_stack, chain, project_id, book_uuid):
    """A COLD ORIGIN-SIDE read of one grouped leaf at the LIVE chain root — the harness's
    `_origin_read_data` (fresh stack over origin's OWN store, `book.load(live root)`), parsed."""
    path = _TAXONOMY.grouped_path("book_registrations", group_key=project_uuid(project_id),
                                  leaf_key=book_uuid)
    return json.loads(_origin_read_data(origin_stack, chain, path))


def _cold_inventory(origin_stack):
    """A FRESH `PrincipalBook` over origin (no repository — exactly what the CLI's `open_inventory`
    builds), so `_ensure_current` loads the LIVE on-chain root rather than a warm in-memory tree."""
    return mig.open_inventory(origin_stack, BOOK, CID, KEY)


def _advances(chain) -> int:
    """How many times the channel's custodian metadata (the book root) actually advanced on-chain —
    MetariumFake's `cas_history` records every SUCCESSFUL CAS in block order."""
    return len(chain.cas_history.get(CID, []))


def test_kilai_migration_lands_grouped_on_origin_in_one_root_advance(tmp_path):
    """(1) + (2): three flat regs across two projects migrate through the shallow path; each is readable
    at its GROUPED path by a COLD origin-side reader at the live chain root, and the whole batch cost
    EXACTLY ONE root advance (the direct path would have taken one add_arikuri extrinsic per record)."""
    origin_stack, chain, inv = _inventory_origin(tmp_path)
    _file_flat(inv, build_book_registration("b-p1", 11, "loops", purpose="one"))
    _file_flat(inv, build_book_registration("b-p2", 12, "loops", purpose="two"))
    _file_flat(inv, build_book_registration("b-q1", 21, "kodi", purpose="three"))

    before_root = chain.custodian_metadata[CID]
    before_advances = _advances(chain)
    # the counter is live, not a stub: seeding (define type + one anchored file per flat leaf) already
    # advanced the root once per write — which is exactly the per-record cost the kilai path removes.
    assert before_advances >= 4

    actions, counts, kl, res = _run_kilai(tmp_path, origin_stack, chain, inv)
    assert counts["migrated"] == 3 and counts["skipped"] == 0 and counts["flat_left"] == 3
    assert counts["invalid"] == 0
    assert len(actions) == 3

    # the push LANDED and the origin root advanced…
    assert res.kind == "fast_forward"
    assert chain.custodian_metadata[CID] == res.origin_root != before_root
    assert kl.origin.known_root == res.origin_root
    # …EXACTLY ONCE for all three records — the entire point of the rewrite
    assert _advances(chain) - before_advances == 1

    # (1) THE CORE PROOF: a COLD origin-side reader at the live chain root resolves every grouped leaf,
    # so the closure crossed into origin's own store (not just a root flip on a local worktree).
    p1 = _cold_grouped(origin_stack, chain, "loops", "b-p1")
    assert p1["book_uuid"] == "b-p1" and p1["purpose"] == "one" and p1["channel_id"] == 11
    assert p1["project_id"] == "loops" and p1["project_uuid"] == project_uuid("loops")
    assert _cold_grouped(origin_stack, chain, "loops", "b-p2")["purpose"] == "two"
    assert _cold_grouped(origin_stack, chain, "kodi", "b-q1")["purpose"] == "three"

    # …and the per-project GROUPED read (the O(project) API, no flat fallback) sees them from a cold book
    cold = _cold_inventory(origin_stack)
    assert {r["book_uuid"] for r in cold._read_grouped_registrations(project_uuid("loops"))} == {"b-p1",
                                                                                                "b-p2"}
    assert {r["book_uuid"] for r in cold._read_grouped_registrations(project_uuid("kodi"))} == {"b-q1"}


def test_re_plan_against_the_new_origin_root_is_a_no_op(tmp_path):
    """(3) idempotent: re-open the inventory against the NEW origin root and re-plan — ZERO actions, the
    already-grouped books all counted `skipped`, the flat leaves still in place for the dual read."""
    origin_stack, chain, inv = _inventory_origin(tmp_path)
    _file_flat(inv, build_book_registration("b-p1", 11, "loops"))
    _file_flat(inv, build_book_registration("b-p2", 12, "loops"))
    _file_flat(inv, build_book_registration("b-q1", 21, "kodi"))

    _actions, counts, _kl, res = _run_kilai(tmp_path, origin_stack, chain, inv)
    assert counts["migrated"] == 3 and counts["invalid"] == 0 and res.kind == "fast_forward"
    advances_after_first = _advances(chain)

    cold = _cold_inventory(origin_stack)                      # re-opened at the NEW on-chain root
    actions2, counts2 = mig.plan_migration(cold)
    assert actions2 == []
    assert counts2["migrated"] == 0
    assert counts2["skipped"] == 3 and counts2["invalid"] == 0   # already grouped → all skipped
    assert counts2["flat_left"] == 3                          # old flat leaves LEFT in place (dual-read)
    assert _advances(chain) == advances_after_first           # planning is chain-free: no new advance


def test_legacy_app_id_only_reg_lands_under_the_new_seed_via_kilai(tmp_path, monkeypatch):
    """(4) the #397 gate finding, preserved through the kilai path. A PRE-#255 registration has
    app_id/app_uuid and NO project_id/project_uuid; `normalize_project` surfaces a LEGACY-seed
    project_uuid (app_uuid), so the planner RE-KEYS to `project_uuid(project_id)` — the seed the
    per-project READERS query. Filed under the legacy seed it would be unreachable once PR 5 drops the
    flat fallback (silent decommission data loss). It exists on-chain read-only, so inject it into the
    flat list exactly as the physical-side test does."""
    origin_stack, chain, inv = _inventory_origin(tmp_path)
    _file_flat(inv, build_book_registration("b-p1", 11, "loops", purpose="current"))
    legacy = {"ytype": BOOK_REGISTRATION_YTYPE, "ytype_label": "Book Registration",
              "name": "b-legacy", "label": "loops:b-legacy", "description": "pre-rename", "graph": [],
              "uuid": "u-legacy", "book_uuid": "b-legacy", "channel_id": 50,
              "app_id": "loops", "app_uuid": app_uuid("loops"),   # legacy mirror; NO project_id/uuid
              "purpose": "pre-rename", "status": "active"}
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [legacy]))

    _actions, counts, _kl, res = _run_kilai(tmp_path, origin_stack, chain, inv)
    assert counts["migrated"] == 1 and counts["flat_left"] == 1 and counts["invalid"] == 0
    assert res.kind == "fast_forward"

    # REACHABILITY: readable at the NEW-seed group key by a cold origin-side reader at the live root…
    got = _cold_grouped(origin_stack, chain, "loops", "b-legacy")
    assert got["book_uuid"] == "b-legacy" and got["project_id"] == "loops"
    assert got["purpose"] == "pre-rename"
    assert got["project_uuid"] == project_uuid("loops")

    cold = _cold_inventory(origin_stack)
    # `_read_grouped_registrations` reads ONLY the grouped layout (no flat fallback) — the
    # "flat fallback disabled" reachability proof PR 5 relies on.
    assert [r["book_uuid"] for r in cold._read_grouped_registrations(project_uuid("loops"))] == ["b-legacy"]
    # …and NOT under the LEGACY seed (the exact mis-key the gate caught)
    assert cold._read_grouped_registrations(app_uuid("loops")) == []


def test_kilai_staged_leaf_is_byte_identical_to_the_directly_filed_one(tmp_path, monkeypatch):
    """(5) byte-compatibility with the direct path — the claim `ops/refile-whoami.py:96-97` documents,
    asserted here for registrations.

    WHAT THIS PROVES: `plan_migration` + `kl.stage(canonical_json(record))` store exactly the plaintext
    leaf bytes `Databook.file_record` stores for the same input, at the same grouped path — including
    the `ytype_version` the validation gate stamps IN PLACE.
    WHAT IT DOES NOT PROVE: which type registry the gate consulted. Byte-identity holds for any resolver
    that stamps the same `$version`; the gate's SOURCE (the book's own `/.ytypes/`, not a repo constant)
    is finding F2 and is proved by `test_plan_gate_matches_file_book_registration_on_a_pre_255_book`.

    The input here is deliberately UNSTAMPED — a flat leaf read off the tree is already stamped, which
    made the earlier version of this test tautological (`validate=False` would have produced identical
    bytes, so the validation step contributed nothing to the comparison). Feeding an unstamped record
    forces the stamp to come from the gate, and the `validate=False` control below shows the difference.
    """
    origin_stack, chain, inv = _inventory_origin(tmp_path)
    unstamped = build_book_registration("b-p1", 11, "loops", purpose="one")
    assert "ytype_version" not in unstamped        # only the validation gate can put it there
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [dict(unstamped)]))

    # CONTROL: with the gate OFF the planned record is NOT stamped — so the gate demonstrably shapes the
    # bytes the kilai path stages (this is what makes the byte comparison below non-vacuous).
    unvalidated, _c = mig.plan_migration(inv, validate=False)
    assert "ytype_version" not in unvalidated[0][1]

    actions, counts, _kl, res = _run_kilai(tmp_path, origin_stack, chain, inv)
    assert counts["migrated"] == 1 and counts["invalid"] == 0 and res.kind == "fast_forward"
    path, record = actions[0]
    assert record["ytype_version"] == BOOK_REGISTRATION_LOCAL_TYPE["$version"]   # stamped by the gate

    # the DIRECT path, on an independent origin: file the very same planned record through the normal
    # typed writer, then compare what each book actually stores at the grouped path.
    _ref_stack, _ref_chain, ref_inv = _inventory_origin(tmp_path, name="ref-origin")
    ref_kuri, ref_path = ref_inv.file_book_registration(dict(record), signer=SIGNER, committed_at=T2)
    assert ref_path == path                                     # same grouped placement
    assert ref_kuri

    kilai_bytes = _origin_read_data(origin_stack, chain, path)  # cold, at origin's live root
    assert kilai_bytes == ref_inv.retrieve(path)                # BYTE-identical plaintext leaf
    # …and the gate's contribution is real: the un-gated record serializes to DIFFERENT bytes
    assert kilai_bytes != canonical_json(unvalidated[0][1]).encode()

    # …and both read back through the normal reader with the same field values
    cold = _cold_inventory(origin_stack)
    via_kilai = cold._read_grouped_registrations(project_uuid("loops"))
    via_direct = ref_inv._read_grouped_registrations(project_uuid("loops"))
    assert len(via_kilai) == len(via_direct) == 1
    for field in ("book_uuid", "channel_id", "purpose", "project_id", "project_uuid", "ytype_version"):
        assert via_kilai[0][field] == via_direct[0][field]
    assert via_kilai[0] == via_direct[0]


# ---- F2 / F6 (#400 gate) ---------------------------------------------------------------------------

def test_plan_gate_matches_file_book_registration_on_a_pre_255_book(tmp_path, monkeypatch):
    """(6) THE F2 REGRESSION. `plan_migration` must validate against the BOOK'S OWN type registry — the
    same `book_local_resolver(inv._tree, key=inv.key)` gate `Databook.file_record` runs — never a repo
    constant. On a tenant book still carrying the PRE-#255 `book_registration` type doc (app_id/app_uuid,
    no project_*), the planner's RE-KEYED record carries `project_id`/`project_uuid`, which that registry
    rejects under `strict=True`. The old constant-based resolver accepted it, so kilai would have silently
    staged leaves the book's own registry considers invalid — a divergence the direct path never had.

    Asserted three ways: the repo CONSTANT still accepts the record (so the two resolvers really do
    disagree — the test would be vacuous otherwise), the DIRECT path rejects it, and the PLAN now agrees
    with the direct path (invalid, no action) instead of planning a write."""
    origin_stack, _chain, inv = _inventory_origin(tmp_path, type_doc=PRE_255_BOOK_REGISTRATION_TYPE)
    legacy = _legacy_flat_reg("b-legacy", 50, "loops")
    # it files FINE at the old flat path — it matches the book's own (pre-#255) registry as-is…
    _file_flat(inv, legacy)
    planned = _planned_shape(legacy)   # …but the MIGRATION re-keys it, adding the project_* fields

    # (a) the two resolvers genuinely disagree: the repo constant (the OLD gate) accepts the record.
    def _constant_resolver(name):
        from content.schema import _load, ytype_name
        if ytype_name(name) == "book_registration":
            return BOOK_REGISTRATION_LOCAL_TYPE
        return _load(ytype_name(name))

    validate_yobj(dict(planned), strict=True, require_schema=True, load=_constant_resolver)   # no raise

    # (b) the DIRECT path rejects it — the book's own registry has no project_id/project_uuid.
    with pytest.raises(Exception) as direct_err:
        inv.file_book_registration(dict(planned), signer=SIGNER, committed_at=T2)
    assert "project_id" in str(direct_err.value) or "Additional properties" in str(direct_err.value)

    # (c) …and the PLAN now agrees with it: counted invalid, NO action planned (was: planned a write).
    actions, counts = mig.plan_migration(inv)
    assert actions == []
    assert counts["invalid"] == 1 and counts["migrated"] == 0
    assert counts["flat_left"] == 1
    # nothing to push, and nothing staged — the book is untouched
    assert _cold_inventory(origin_stack)._read_grouped_registrations(project_uuid("loops")) == []


def test_one_invalid_record_does_not_abort_the_plan_and_the_cli_fails_closed(tmp_path, monkeypatch):
    """(7) F6. A malformed flat record must not abort a whole tenant's plan with a bare traceback: it is
    named, counted in `counts["invalid"]`, and planning CONTINUES for the rest. The CLI then FAILS CLOSED
    — `main()` returns 2 and never reaches `migrate_via_kilai` — unless `--skip-invalid` is passed, which
    pushes the valid records only. Driven through the real `main()` with the env-dependent stack builder
    and inventory opener stubbed to this harness's offline stacks (nothing else is patched)."""
    origin_stack, chain, inv = _inventory_origin(tmp_path)
    good = build_book_registration("b-good", 11, "loops", purpose="fine")
    _file_flat(inv, good)
    # A record the book's own registry rejects (channel_id must be an integer). It exists as read-only
    # on-chain data, so it is injected into the flat list — the same technique the legacy-record tests use.
    bad = {**build_book_registration("b-bad", 12, "loops", purpose="broken"), "channel_id": "twelve"}
    flat = [dict(good), dict(bad)]
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [dict(r) for r in flat]))

    # the plan CONTINUES past the bad record: exactly one action, one invalid
    actions, counts = mig.plan_migration(inv)
    assert len(actions) == 1 and actions[0][1]["book_uuid"] == "b-good"
    assert counts["migrated"] == 1 and counts["invalid"] == 1 and counts["flat_left"] == 2

    local_stack, _cache = _shallow_local(chain, tmp_path, origin_stack)
    real_open_inventory = mig.open_inventory        # kept for the cold post-push read (patched below)
    monkeypatch.setattr(mig, "build_stacks_from_env",
                        lambda dep_dir, book_uuid, channel: (origin_stack, local_stack, KEY, SIGNER))
    monkeypatch.setattr(mig, "open_inventory", lambda stack, book_uuid, channel, key, **_kw: inv)
    pushed: list = []
    real_migrate = mig.migrate_via_kilai
    monkeypatch.setattr(mig, "migrate_via_kilai",
                        lambda **kw: (pushed.append(kw["actions"]), real_migrate(**kw))[1])
    argv = ["--book-uuid", BOOK, "--channel", str(CID), "--as", str(tmp_path / "wt")]

    # FAIL CLOSED by default: exit 2, no clone, no stage, no push, root unmoved.
    root_before, advances_before = chain.custodian_metadata[CID], _advances(chain)
    assert mig.main(argv) == 2
    assert pushed == []
    assert chain.custodian_metadata[CID] == root_before and _advances(chain) == advances_before

    # …and --skip-invalid is the deliberate opt-in: the ONE valid record lands, the invalid one does not.
    assert mig.main([*argv, "--skip-invalid"]) == 0
    assert len(pushed) == 1 and [r["book_uuid"] for _p, r in pushed[0]] == ["b-good"]
    assert _advances(chain) == advances_before + 1        # still exactly one root advance
    assert _cold_grouped(origin_stack, chain, "loops", "b-good")["purpose"] == "fine"
    cold = real_open_inventory(origin_stack, BOOK, CID, KEY)     # a FRESH book at the new on-chain root
    assert {r["book_uuid"] for r in cold._read_grouped_registrations(project_uuid("loops"))} == {"b-good"}


def test_direct_path_also_fails_closed_on_an_invalid_record(tmp_path, monkeypatch):
    """(8) F6, the OTHER caller. `plan_migration` catching a schema-rejected record (so one bad leaf can't
    abort a whole tenant with a traceback) must NOT quietly turn the DIRECT path into a partial migrator:
    before the catch existed, `migrate_book_registrations` propagated the raise and landed NOTHING. The
    refusal is therefore restored explicitly in that function — otherwise the documented offline path
    silently migrates the valid remainder AND ANCHORS, a behaviour regression the CLI guard doesn't cover
    (it guards `main()`, not the exported function). Caught by the #400 gate probing the function directly.

    The fixture must be genuinely MIXED — one valid record, one invalid — or the test is vacuous: with no
    valid remainder the buggy revision also filed and anchored nothing, so every "nothing landed"
    assertion would pass against it too and only `DID NOT RAISE` would pin the bug. (An earlier revision
    of this test made exactly that mistake, on two legacy records; the #400 delta gate caught it.) Here
    `b-good` is valid and `b-bad` violates the book's own registry (`channel_id` a string), so the
    root-unmoved assertions are load-bearing: the old code WOULD have landed `b-good` and moved the root."""
    origin_stack, chain, inv = _inventory_origin(tmp_path)          # the CURRENT registry
    good = build_book_registration("b-good", 11, "loops", purpose="fine")
    bad = {**build_book_registration("b-bad", 12, "loops"), "channel_id": "twelve"}   # type violation
    monkeypatch.setattr(inv, "_split_book_registrations", lambda: ([], [dict(good), dict(bad)]))

    root_before, advances_before = chain.custodian_metadata[CID], _advances(chain)
    with pytest.raises(ValueError, match="refusing to migrate|schema gate"):
        mig.migrate_book_registrations(inv, SIGNER, committed_at=T2)
    # NOTHING landed — LOAD-BEARING: at the buggy revision `b-good` was filed and anchored right here.
    assert chain.custodian_metadata[CID] == root_before and _advances(chain) == advances_before
    assert _cold_inventory(origin_stack)._read_grouped_registrations(project_uuid("loops")) == []

    # skip_invalid=True is the deliberate opt-in — the same escape hatch the CLI exposes as
    # --skip-invalid — and it migrates the valid remainder, exactly once.
    counts = mig.migrate_book_registrations(inv, SIGNER, committed_at=T2, skip_invalid=True)
    assert counts["migrated"] == 1 and counts["invalid"] == 1
    assert _advances(chain) == advances_before + 1
    landed = _cold_inventory(origin_stack)._read_grouped_registrations(project_uuid("loops"))
    assert {r["book_uuid"] for r in landed} == {"b-good"}

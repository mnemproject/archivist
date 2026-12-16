"""`ops/file-request-kilai.py` — the seated-actant filing lane, and its ADVISORY over a settled leaf.

WHY AN ADVISORY AND NOT A GATE. The operator holds this request book's CONTENT KEY and an actant seat, so
they can write any bytes at any path in it — verified on a live vault. Nothing client-side could stop a
determined one, and nothing server-side can either: the chain relay forwards a fully-signed extrinsic (it
sees a root transition, not which leaf changed), and the gateway's `/authorize-write` mints a signed PUT for
content-addressed SEALED bytes against the on-chain ACTANT set (it holds no book key and authorizes a kuri,
not a path). The request book's integrity model is mutual trust among its actants.

What this catches is the HONEST mistake, which is the one that actually happened (mnembyte, 2026-08-07): an
identical re-ask lands on the SAME leaf because `build_request`'s uuid is deterministic, so re-running the
command over a decided request overwrites the custodian's decision with a fresh `pending`, and the console
then shows a clean request with the decline nowhere in it.
"""
import importlib.util as _ilu
import pathlib as _pl

import pytest

_ROOT = _pl.Path(__file__).resolve().parents[1]
_spec = _ilu.spec_from_file_location("frk", _ROOT / "ops" / "file-request-kilai.py")
frk = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(frk)


class _Kl:
    """A kilai shallow clone whose origin holds `leaf` at `path` (or raises, for the absent case)."""

    def __init__(self, leaf=None, raises=None):
        self.leaf = leaf
        self.raises = raises
        self.staged = []

    def read_shallow(self, path):
        import json
        if self.raises:
            raise self.raises
        return json.dumps(self.leaf).encode()

    def stage(self, path, data, *, recorded_at, ytype, load=None):
        # `load` MIRRORS THE REAL `KilaiLocal.stage`, which grew a type-resolver keyword. A double
        # that is narrower than the thing it stands in for does not fail where the real one would —
        # it fails where NOTHING would, on a TypeError, and takes the whole caller's test with it.
        # Keeping the signature in step is the cheapest half of keeping the double honest.
        self.staged.append(path)
        self.staged_load = load


@pytest.mark.parametrize("status", ["done", "rejected", "closed", "failed", "answered", "in_progress"])
def test_a_leaf_the_custodian_has_ACTED_on_is_reported(status):
    """`in_progress` counts: approved-and-running is not settled, but overwriting it back to `pending`
    still discards the authority's progress — which is what `ingest_filer` refuses on the ingress lane."""
    assert frk._decided_prior(_Kl({"status": status}), "/requests/2026-08/06/r.yobj") == status


def test_only_a_still_PENDING_leaf_is_unreported():
    """A re-file over a still-pending request is idempotent and legitimate — same leaf, same content.
    Everything else means the authority has touched it."""
    assert frk._decided_prior(_Kl({"status": "pending"}), "/x") is None


def test_ROUTED_counts_as_acted_on():
    """The one an earlier hand-written list omitted. A routed request carries `routed_to`/`routed_at`, so a
    same-day re-file over it wipes the custodian's routing and reaches the role-holder as an unrouted new
    request — which is precisely what the ingress lane refuses."""
    assert frk._decided_prior(_Kl({"status": "routed"}), "/x") == "routed"


def test_an_absent_or_unreadable_leaf_never_blocks_a_FIRST_filing():
    """Best-effort by construction: the common case is a path that is not there yet, and a first ask must
    never be refused because the advisory could not read something."""
    from content.kilai import NotInTree

    assert frk._decided_prior(_Kl(raises=NotInTree("empty")), "/x") is None
    assert frk._decided_prior(_Kl(raises=KeyError("no key")), "/x") is None
    assert frk._decided_prior(_Kl(leaf=["not", "a", "dict"]), "/x") is None
    assert frk._decided_prior(_Kl(leaf={}), "/x") is None


def test_the_vocabulary_is_DERIVED_from_the_ingress_lane_not_re_listed():
    """A hand-written list is how the lanes drifted: the first cut omitted `routed`, and the test that was
    supposed to catch it asserted the constant equalled its own literal. Derived from REQUEST_STATUSES,
    every status the ingress refuses is one this lane advises on — including any added later."""
    from physical.requests import REQUEST_STATUSES

    assert set(frk.DECIDED_STATUSES) == set(REQUEST_STATUSES) - {"pending"}
    assert "pending" not in frk.DECIDED_STATUSES
    assert "routed" in frk.DECIDED_STATUSES


# ── the refusal itself, and --supersede ─────────────────────────────────────────────────────────────────
# Both were untested: deleting the whole `if prior and not force` block passed, and so did ignoring `force`
# — which would refuse EVERY settled re-file while advertising an escape hatch that did nothing.

def _patch_clone(monkeypatch, kl):
    """`file_via_kilai` imports KilaiLocal LAZILY inside the call, so the patch has to land on
    `content.kilai` — patching the ops module does nothing, because the name never lives there."""
    import content.kilai as _kilai

    monkeypatch.setattr(_kilai, "KilaiLocal", type("K", (), {"clone": staticmethod(lambda **kw: kl)}))


def _file(kl, *, force=False, request=None):
    return frk.file_via_kilai(
        book_uuid="B", channel=2, request=request or {"uuid": "req-1", "kind": "connect_book"},
        path="/requests/2026-08/06/req-1.yobj", origin_stack=None, local_stack=None,
        key=b"k" * 32, signer=object(), dep_dir="/tmp", now="2026-08-06T10:00:00Z", force=force)


def test_the_refusal_FIRES_and_stages_nothing(monkeypatch):
    kl = _Kl({"status": "rejected"})
    kl.push_shallow = lambda **kw: None
    _patch_clone(monkeypatch, kl)
    with pytest.raises(SystemExit) as e:
        _file(kl)
    assert "already 'rejected'" in str(e.value)
    assert "--in-reply-to req-1" in str(e.value), "the pattern must be named, with the actual uuid"
    assert "--supersede" in str(e.value)
    assert kl.staged == [], "it staged the overwrite anyway"


def test_supersede_really_reaches_the_write(monkeypatch):
    """Otherwise the message advertises an escape hatch that does nothing."""
    kl = _Kl({"status": "rejected"})
    kl.push_shallow = lambda **kw: "pushed"
    _patch_clone(monkeypatch, kl)
    _kl, res = _file(kl, force=True)
    assert kl.staged == ["/requests/2026-08/06/req-1.yobj"]
    assert res == "pushed"


def test_a_first_filing_is_never_refused(monkeypatch):
    from content.kilai import NotInTree

    kl = _Kl(raises=NotInTree("empty"))
    kl.push_shallow = lambda **kw: "pushed"
    _patch_clone(monkeypatch, kl)
    _kl, res = _file(kl)
    assert kl.staged and res == "pushed"


# --- NS1a: `--namespace` folds into params -----------------------------------------------------------------

def test_namespace_flag_sets_params_namespace():
    assert frk.with_namespace({"project_id": "p"}, "/team", "new_project") == \
        {"project_id": "p", "namespace": "/team"}
    assert frk.with_namespace(None, "/team", "create_book") == {"namespace": "/team"}
    assert frk.with_namespace({"a": "b"}, None, "create_book") == {"a": "b"}


@pytest.mark.parametrize("kind", ["create_namespace", "message", "join_project", "grant_write"])
def test_namespace_flag_is_refused_for_any_other_kind(kind):
    with pytest.raises(SystemExit, match="only for new_project and create_book"):
        frk.with_namespace({}, "/x", kind)


def test_namespace_flag_is_refused_on_disagreement():
    with pytest.raises(SystemExit, match="disagree"):
        frk.with_namespace({"namespace": "/a"}, "/b", "new_project")

"""How far a design has come, through REAL ledger books: only forward, one job at a time, one write each."""
import pytest

from _invkit import ChainedMnembook, make_book

from content.databook import ChangedOnBothSides
from physical.design_mark import OVER, STAGES, MarkRefused, build_design_mark, design_mark_uuid, stage_of
from physical.inventory import NON_INFRA_TOP

NOW = "2026-12-23T00:00:00Z"
W = {"signer": "custodian", "committed_at": NOW}
REQ = ("bk", "r-1", "2026-12-22T00:00:00Z")
FORWARD = {None: {"building", "undoing"}, "building": {"answering", "done", "undoing"}, "answering": {"done", "undoing"},
           "undoing": {"undone"}, "done": set(), "undone": set()}


def _mark(stage, job="j", req=REQ, **kw):
    return build_design_mark(**{**dict(request_book=req[0], request_uuid=req[1], request_at=req[2], job=job, plan_digest="d",
                                       baseline=3, sealed_ok=False, stage=stage, at=NOW), **kw})


def _at(tmp_path, stage, name="c"):
    chain = ChainedMnembook()
    inv = make_book(tmp_path / name, mnembook=chain)
    for s in {None: (), "building": ("building",), "answering": ("building", "answering"), "done": ("building", "done"),
              "undoing": ("undoing",), "undone": ("undoing", "undone")}[stage]:
        assert inv.file_design_mark(_mark(s), **W)
    return inv, chain


@pytest.mark.parametrize("was", [None, *STAGES])
def test_a_mark_only_goes_forward(tmp_path, was):
    assert "design_marks" in NON_INFRA_TOP
    for n, new in enumerate(STAGES):
        inv, _ = _at(tmp_path, was, f"c{n}")
        if new == was:
            assert inv.file_design_mark(_mark(new), **W) is False
        elif new in FORWARD[was]:
            assert inv.file_design_mark(_mark(new), **W) is True
        else:
            with pytest.raises(MarkRefused):
                inv.file_design_mark(_mark(new), **W)
        now = inv.get_design_mark(*REQ)
        assert (now or {}).get("stage") == (new if new in FORWARD[was] else was)


@pytest.mark.parametrize("was", STAGES)
def test_another_job_begins_only_when_the_first_is_over(tmp_path, was):
    inv, _ = _at(tmp_path, was)
    if was in OVER:
        assert inv.file_design_mark(_mark("building", job="k"), **W)
        with pytest.raises(MarkRefused):                       # and the first one is out for good
            inv.file_design_mark(_mark("undoing"), **W)
        assert inv.file_design_mark(_mark("undoing", job="k"), **W) and inv.file_design_mark(_mark("undone", job="k"), **W)
        with pytest.raises(MarkRefused):                       # also after the second one is over
            inv.file_design_mark(_mark("building"), **W)
        assert stage_of(inv.get_design_mark(*REQ), "j") == was
    else:
        with pytest.raises(MarkRefused, match="another job"):
            inv.file_design_mark(_mark("building", job="k"), **W)
    assert inv.file_design_mark(_mark("building", req=("bk", "r-2", REQ[2])), **W)     # another request is another matter


@pytest.mark.parametrize("change", [{"plan_digest": "e"}, {"baseline": 0}, {"sealed_ok": True}])
def test_a_mark_is_bound_to_what_was_approved(tmp_path, change):
    inv, _ = _at(tmp_path, "building")
    with pytest.raises(MarkRefused, match="another plan"):
        inv.file_design_mark(_mark("undoing", **change), **W)


def test_a_mark_an_undo_opened_says_that_nothing_began(tmp_path):
    for n, (first, began) in enumerate((("undoing", False), ("building", True))):
        inv, _ = _at(tmp_path, None, f"b{n}")
        for s in dict.fromkeys((first, "undoing", "undone")):
            inv.file_design_mark(_mark(s), **W)
            assert inv.get_design_mark(*REQ)["began"] is began


def test_two_sessions_never_both_open_a_design(tmp_path, monkeypatch):
    chain = ChainedMnembook()
    inv, other = (make_book(tmp_path / "c", mnembook=chain) for _ in range(2))
    real, raced = inv.anchor, []

    def anchor(**k):
        if not raced:
            raced.append(1)
            other.file_design_mark(_mark("building", job="k"), **W)
        return real(**k)
    monkeypatch.setattr(inv, "anchor", anchor)
    with pytest.raises((ChangedOnBothSides, AssertionError)):       # the chain double says "stale CAS base"
        inv.file_design_mark(_mark("building"), **W)
    fresh = make_book(tmp_path / "c", mnembook=chain)
    fresh.base_on_anchored()
    assert fresh.get_design_mark(*REQ)["job"] == "k"


def test_no_two_requests_share_a_mark():
    assert design_mark_uuid("a", "b|1:c", "d") != design_mark_uuid("a", "b", "c|1:d")
    assert len({design_mark_uuid(*r) for r in (REQ, ("bk", "r-1", "2026-12-23"), ("b", "k|r-1", REQ[2]))}) == 3

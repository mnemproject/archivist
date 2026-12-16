"""`retire_domain` — the hand that reaches `physical.publish.fulfil_retire_domain`, a governed, NON-delegable
kind whose 131-line fulfilment had no non-test caller and no tool anywhere in either repo.

EVERY TEST GOES THROUGH `dispatch`, not through the tool function. That is the property this suite exists
to hold: the fulfilment was already tested, already green, and already unreachable, so a suite that called
`retire_domain(ctx, ...)` directly would prove exactly what was already true before the wiring. The registry
lookup is the wiring.

And the REAL `fulfil_retire_domain` runs for every non-gate test, over a fake book and a fake zone. Stubbing
it would leave the two things only a caller supplies — that the OWNER CHECK is reached at all, and that
`custodian_override` can never arrive from the ask — asserted against a recorder rather than against the
composition that decides them.
"""
import pathlib as _pl
import sys as _sys

import pytest

for _sib in ("physical", "content", "index", "bootstrap"):
    _sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / _sib))

import custodian_toolbox.registry  # noqa: F401,E402 — import registers the @tool side effects
from custodian_toolbox import ToolContext  # noqa: E402
from custodian_toolbox.registry import TOOLS, dispatch  # noqa: E402
from custodian_toolbox.tools import deploy, governance  # noqa: E402
from physical.domain_mapping import build_domain_mapping  # noqa: E402

NOW = "2026-08-11T00:00:00Z"
CREATED = "2026-08-01T00:00:00Z"
APEX = "acme.net"
HOST = "family-site.acme.net"
ALICE = "5Alice"
MALLORY = "5Mallory"
CUSTODIAN = "5Custodian"
UUID = "req-retire-1"


class FakeSigner:
    ss58_address = CUSTODIAN


class FakeZone:
    """The two things `fulfil_retire_domain` asks of a zone. `deleted` is a LIST, not a flag: the assertion
    that matters most here is that a REFUSED retire deleted NOTHING, and a boolean cannot tell "not called"
    from "called and returned False"."""

    def __init__(self):
        self.deleted = []

    def delete_cname(self, record_id):
        self.deleted.append(record_id)
        return True


class FakeInventory:
    """The `domain_mapping` surface of a `PrincipalBook`. `file_domain_mapping` records the whole call —
    including `custodian_override`, because a tool that silently passed the override through to the
    OCCUPANCY gate while the owner check refused it would be the same hole one layer down."""

    def __init__(self, mappings=()):
        self.mappings = [dict(m) for m in mappings]
        self.filed = []

    def list_domain_mappings(self, *, include_retired=False):
        return [dict(m) for m in self.mappings
                if include_retired or m.get("status") != "retired"]

    def held_domains(self, default_domain=None):
        return {APEX}

    def file_domain_mapping(self, rec, *, signer, committed_at, held_domains=None,
                            custodian_override=False):
        self.filed.append({"record": dict(rec), "custodian_override": custodian_override})
        self.mappings = [m for m in self.mappings if m.get("host") != rec.get("host")] + [dict(rec)]
        return ("kuri:mapping", "/domain_mappings/x.yobj")


class FakeRequestBook:
    """A request book with a REAL live leaf: `get_request` returns what is stored, so a test can make the
    stored leaf differ from the copy posted to the tool — the state a rejected-after-approval ask is in."""

    def __init__(self, leaf=None, raises=None):
        self.leaf = dict(leaf) if leaf else None
        self.raises = raises
        self.statuses = []

    def get_request(self, uuid, *, created_at):
        if self.raises == "read":
            raise KeyError("no such shard")
        return dict(self.leaf) if self.leaf else None

    def update_request_status(self, uuid, status, *, created_at, signer, committed_at, result=None, expect_status=None):
        if self.raises == "approve" and status == "in_progress":
            raise RuntimeError("chain says no")
        self.statuses.append((uuid, status, result))
        if self.leaf:
            self.leaf["status"] = status


class FakeStack:
    def __init__(self, book):
        self.raw = self
        self.book = book


def _mapping(**kw):
    fields = dict(host=HOST, resource_id="svc-alice", root_domain=APEX, owner=ALICE,
                  tier="testnet", status="active", mapping_kind="proxied_cname",
                  dns_record_id="cf-rec-1", target="alice.run.app", created_at=CREATED)
    fields.update(kw)
    return build_domain_mapping(fields.pop("host"), fields.pop("resource_id"),
                                fields.pop("root_domain"), **fields)


def _leaf(*, requester=ALICE, kind="retire_domain", status="pending", target=HOST, params=None):
    return {"uuid": UUID, "created_at": CREATED, "kind": kind, "status": status,
            "target": target, "requester": requester, "params": params or {}}


def _wire(monkeypatch, *, inventory, zone, book):
    """Point the two live seams at the fakes. They are monkeypatched ON `tools.deploy`, because the tool
    imports them from there at CALL time — patching the governance module would patch nothing."""
    monkeypatch.setattr(deploy, "live_cloudflare", lambda cfg: zone)
    monkeypatch.setattr(deploy, "open_inventory_book", lambda cfg, ctx, purpose="": inventory)
    monkeypatch.setattr(governance, "_live_request_book", lambda stack, uuid, channel: book)
    return ToolContext(chain=None, signer=FakeSigner(), stack=FakeStack(book))


def _run(monkeypatch, *, leaf, mappings=None, zone=None, book=None, **params):
    inv = FakeInventory(mappings if mappings is not None else [_mapping()])
    zone = zone if zone is not None else FakeZone()
    book = book if book is not None else FakeRequestBook(leaf)
    ctx = _wire(monkeypatch, inventory=inv, zone=zone, book=book)
    body = {"request": {"uuid": UUID, "created_at": CREATED},
            "request_book": "rb-uuid", "request_channel": 4, "committed_at": NOW}
    body.update(params)
    return dispatch("retire_domain", ctx, body), inv, zone, book


# ---- the wiring itself -------------------------------------------------------------------


def test_the_tool_is_registered_under_the_request_kind():
    # The kind an approved request carries IS the tool name — the lookup `dispatch` performs. A tool
    # registered under any other name is a tool the request loop can never find.
    assert "retire_domain" in TOOLS


def test_dispatch_retires_the_record_and_deletes_the_cname(monkeypatch):
    out, inv, zone, book = _run(monkeypatch, leaf=_leaf())
    assert out["status"] == "done"
    # the record was re-filed retired…
    (filed,) = inv.filed
    assert filed["record"]["status"] == "retired" and filed["record"]["host"] == HOST
    # …and the OWNER was carried forward, so the occupancy gate still reads the right principal
    assert filed["record"]["owner"] == ALICE
    # …and only THEN was the CNAME deleted, by the id the record carried
    assert zone.deleted == ["cf-rec-1"]
    assert out["result"]["dns_deleted"] is True
    # the leaf went in_progress → done, carrying the fulfilment's result
    assert [s for _u, s, _r in book.statuses] == ["in_progress", "done"]
    assert book.statuses[-1][2]["host"] == HOST


def test_the_zone_is_required_so_a_record_only_retire_can_never_report_done(monkeypatch):
    # A retire that flips the record and leaves the CNAME resolving releases the host to the next publish
    # while the old service still answers on it. `fulfil_retire_domain` allows `cloudflare=None`; the TOOL
    # does not, and the refusal must land before the leaf is touched.
    inv, book = FakeInventory([_mapping()]), FakeRequestBook(_leaf())

    def _no_zone(cfg):
        raise NotImplementedError("expose_service driver unavailable: no Cloudflare API token")

    ctx = _wire(monkeypatch, inventory=inv, zone=None, book=book)
    monkeypatch.setattr(deploy, "live_cloudflare", _no_zone)
    with pytest.raises(NotImplementedError):
        dispatch("retire_domain", ctx, {"request": {"uuid": UUID, "created_at": CREATED},
                                        "request_book": "rb-uuid", "request_channel": 4})
    assert book.statuses == [] and inv.filed == []


# ---- the owner check, REACHED (the guard the fulfilment carries and nothing called) -------


def test_a_stranger_cannot_retire_alices_host(monkeypatch):
    # The scenario `_check_retire_authorized` was written for, driven end to end through dispatch: retiring
    # deletes the CNAME and releases the host, so a stranger's retire is a takeover in two steps.
    out, inv, zone, book = _run(monkeypatch, leaf=_leaf(requester=MALLORY))
    assert out["status"] == "failed"
    assert "owned by" in out["reason"] and MALLORY in out["reason"]
    assert inv.filed == [] and zone.deleted == []          # neither the tree nor the zone was touched
    assert [s for _u, s, _r in book.statuses] == ["in_progress", "failed"]


def test_an_owner_unknown_host_needs_a_human_not_whoever_asked_first(monkeypatch):
    out, inv, zone, book = _run(monkeypatch, leaf=_leaf(requester=MALLORY),
                                mappings=[_mapping(owner=None)])
    assert out["status"] == "failed" and "no recorded owner" in out["reason"]
    assert inv.filed == [] and zone.deleted == []


def test_the_custodian_override_is_an_argument_of_the_tool(monkeypatch):
    # The legitimate exception: a human custodian retiring on the owner's behalf. It reaches the OCCUPANCY
    # gate too — asserted on the recorded call, because an override the owner check honours and the file
    # gate never sees would refuse at the write with the leaf already in_progress.
    out, inv, zone, _book = _run(monkeypatch, leaf=_leaf(requester=MALLORY), custodian_override=True)
    assert out["status"] == "done"
    assert inv.filed[0]["custodian_override"] is True
    assert zone.deleted == ["cf-rec-1"]


def test_the_ask_may_not_smuggle_the_override_through_params(monkeypatch):
    # `retire_domain` has NO closed params shape, so the key CAN be present on a live leaf. Refused by name
    # rather than dropped: a console renders params to the approving human, and a silently-ignored flag is
    # one the human was shown as though it applied.
    out, inv, zone, book = _run(monkeypatch,
                                leaf=_leaf(requester=MALLORY, params={"custodian_override": True}))
    assert out["status"] == "routed" and "custodian_override" in out["reason"]
    assert inv.filed == [] and zone.deleted == [] and book.statuses == []


# ---- the live-leaf gate ------------------------------------------------------------------


@pytest.mark.parametrize("status", ["rejected", "done", "closed", "failed", None])
def test_a_settled_leaf_is_never_re_fulfilled(monkeypatch, status):
    out, inv, zone, book = _run(monkeypatch, leaf=_leaf(status=status))
    assert out["status"] == "routed" and "on the LIVE leaf" in out["reason"]
    assert inv.filed == [] and zone.deleted == [] and book.statuses == []


def test_the_live_leaf_decides_not_the_posted_copy(monkeypatch):
    # The copy says pending; the leaf says rejected. A human declined AFTER the approve-click travelled.
    book = FakeRequestBook(_leaf(status="rejected"))
    out, inv, zone, _b = _run(monkeypatch, leaf=None, book=book)
    assert out["status"] == "routed" and inv.filed == [] and zone.deleted == []


def test_a_different_kind_on_the_live_leaf_is_refused(monkeypatch):
    out, inv, zone, _b = _run(monkeypatch, leaf=_leaf(kind="expose_service"))
    assert out["status"] == "routed" and "not `retire_domain`" in out["reason"]
    assert inv.filed == [] and zone.deleted == []


def test_a_leaf_that_is_not_there_is_refused(monkeypatch):
    out, inv, zone, _b = _run(monkeypatch, leaf=None, book=FakeRequestBook(None))
    assert out["status"] == "routed" and "refusing to act on a leaf that is not there" in out["reason"]
    assert inv.filed == [] and zone.deleted == []


def test_a_read_fault_is_routed_never_raised(monkeypatch):
    out, inv, zone, _b = _run(monkeypatch, leaf=None, book=FakeRequestBook(_leaf(), raises="read"))
    assert out["status"] == "routed" and "nothing was written" in out["reason"]
    assert inv.filed == [] and zone.deleted == []


def test_a_leaf_with_no_target_names_no_host(monkeypatch):
    out, inv, zone, _b = _run(monkeypatch, leaf=_leaf(target=""))
    assert out["status"] == "routed" and "names no target" in out["reason"]
    assert inv.filed == [] and zone.deleted == []


def test_an_approval_that_cannot_be_recorded_attempts_no_retire(monkeypatch):
    book = FakeRequestBook(_leaf(), raises="approve")
    out, inv, zone, _b = _run(monkeypatch, leaf=None, book=book)
    assert out["status"] == "routed" and "no retire was attempted" in out["reason"]
    assert inv.filed == [] and zone.deleted == []

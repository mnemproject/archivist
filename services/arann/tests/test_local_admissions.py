"""L3 (docs/local-custodian-plan.md): admissions. Who asked to join through the archive's own intake; admit runs
mnem.com's join_accept (every chain write signed in the wallet) and posts the answer back; decline posts a
rejection. A principal book join_accept made is kept so a re-run adopts it."""
import json
import os

import pytest

from arann import toolbox as tb
from content.joinpackets import build_join_request

DEP = {"rpc": "ws://127.0.0.1:9944", "genesis": "0x" + "ab" * 32, "media": "http://127.0.0.1:8066",
       "index_url": "http://127.0.0.1:8067", "deployment_name": "home", "custodian_principal_book": "inv-book",
       "custodian_principal_channel": 3, "custodian_request_book": "req-book", "custodian_request_channel": 4}
UUID = "0b7f11aa-2222-4333-8444-555566667777"


def packet(sigs=True):
    req = build_join_request("home", "5Joiner", "ab" * 32, created_at="2026-12-03T00:00:00Z", uuid=UUID,
                             self_signature="0xs" if sigs else "", principal_signature="0xp" if sigs else "",
                             profile={"display_name": "Local Test"})
    return req


class Intake:
    def __init__(self, pending):
        self.pending, self.responses, self.progress = list(pending), [], []

    def list_pending(self, dep):
        assert dep == "home"
        return list(self.pending)

    def set_seat_progress(self, dep, uuid, state):
        self.progress.append((dep, uuid, state))

    def respond(self, dep, resp):
        self.responses.append(resp)
        self.pending = [p for p in self.pending if p["uuid"] != resp.get("request_uuid")]
        return {"ok": True}


def adm(tmp_path, intake, join_accept=None, verify=lambda a, m, s: True):
    return tb.Admissions(intake=intake, deployment="home", dep=DEP, custodian="5Custodian",
                         state_dir=str(tmp_path / "toolbox"), verify=verify, join_accept=join_accept,
                         now=lambda: "2026-12-03T01:00:00Z")


def test_joining_lists_requests_with_their_signature_check(tmp_path):
    good = adm(tmp_path, Intake([packet()])).joining(None, {})["joining"][0]
    assert good["uuid"] == UUID and good["address"] == "5Joiner" and good["name"] == "Local Test" and good["verified"]
    bad = adm(tmp_path, Intake([packet()]), verify=lambda a, m, s: False).joining(None, {})["joining"][0]
    assert bad["verified"] is False


def test_admit_runs_join_accept_for_this_archive_and_posts_the_answer(tmp_path):
    seen = {}

    def join_accept(ctx, params, *, on_provisioned, verify, apply_invite=None):
        seen["params"] = params
        on_provisioned({"channel_id": 12, "book_uuid": "joiner-book"})
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}, "book": {"channel_id": 12},
                "audit": [{"step": "scribe_add"}]}
    intake = Intake([packet()])
    out = adm(tmp_path, intake, join_accept).admit("ctx", {"uuid": UUID, "tier": "writer"})
    p = seen["params"]
    assert p["packet"]["uuid"] == UUID and p["custodian"] == "5Custodian" and p["tier"] == "writer"
    assert p["deployment"]["directory_model"] == "none" and p["deployment"]["custodian_request_channel"] == 4
    assert "existing" not in p
    assert intake.responses == [{"request_uuid": UUID, "status": "accepted"}]
    assert out["admitted"] == "5Joiner" and out["tier"] == "writer"


def test_a_re_run_after_the_book_was_made_adopts_it(tmp_path):
    calls = []

    def fails_after_provision(ctx, params, *, on_provisioned, verify, apply_invite=None):
        calls.append(params.get("existing"))
        if len(calls) == 1:
            on_provisioned({"channel_id": 12, "book_uuid": "joiner-book"})
            raise RuntimeError("not signed: refused in the wallet")
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}}
    a = adm(tmp_path, Intake([packet()]), fails_after_provision)
    with pytest.raises(RuntimeError, match="refused in the wallet"):
        a.admit(None, {"uuid": UUID})
    a.admit(None, {"uuid": UUID})
    assert calls == [None, {"channel_id": 12, "book_uuid": "joiner-book"}]
    state = tmp_path / "toolbox" / f"admit-{UUID}.json"
    assert (os.stat(state).st_mode & 0o077) == 0


def test_decline_posts_a_rejection_and_writes_nothing_to_the_chain(tmp_path):
    intake = Intake([packet()])
    out = adm(tmp_path, intake, join_accept=lambda *a, **k: pytest.fail("no seat on a decline")).decline(
        None, {"uuid": UUID, "reason": "not now"})
    assert out == {"declined": "5Joiner"}
    assert intake.responses[0]["status"] == "rejected" and intake.responses[0].get("reason") == "not now"


def test_an_answered_or_unknown_request_is_refused(tmp_path):
    a = adm(tmp_path, Intake([]))
    with pytest.raises(ValueError, match="no pending request"):
        a.admit(None, {"uuid": UUID})
    with pytest.raises(ValueError, match="not a request id"):
        adm(tmp_path, Intake([packet()])).admit(None, {"uuid": "../../x"})
    with pytest.raises(ValueError, match="tier"):
        adm(tmp_path, Intake([packet()])).admit(None, {"uuid": UUID, "tier": "owner"})


def test_the_toolbox_runs_admissions_as_its_own_tools(tmp_path):
    a = adm(tmp_path, Intake([packet()]))
    box = tb.Toolbox(make_ctx=lambda *_x: None, dispatch=lambda *_x: pytest.fail("not a registry tool"),
                     local=a.tools())
    run = box.start("joining", {})
    for _ in range(200):
        if run.state != "running":
            break
        import time
        time.sleep(0.01)
    assert run.state == "done" and run.result["joining"][0]["uuid"] == UUID


def test_a_deferred_step_is_not_finished_and_the_answer_is_not_sent(tmp_path):
    def deferred(ctx, params, *, on_provisioned, verify, apply_invite=None):
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}, "status": "seated_with_followups",
                "followups": [{"step": "directory", "reason": "none"},
                              {"step": "register_operator", "reason": "not signed: refused in the wallet"}]}
    intake = Intake([packet()])
    with pytest.raises(RuntimeError, match="register_operator.*admit again"):
        adm(tmp_path, intake, deferred).admit(None, {"uuid": UUID})
    assert intake.responses == []


def test_the_no_directory_follow_up_alone_is_done(tmp_path):
    def seated(ctx, params, *, on_provisioned, verify, apply_invite=None):
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}, "status": "seated_with_followups",
                "followups": [{"step": "directory", "reason": "no directory by design"}]}
    intake = Intake([packet()])
    out = adm(tmp_path, intake, seated).admit(None, {"uuid": UUID})
    assert intake.responses and out["status"] == "seated_with_followups"


def test_a_request_whose_admission_began_is_not_declined(tmp_path):
    def stops(ctx, params, *, on_provisioned, verify, apply_invite=None):
        raise RuntimeError("not signed: refused in the wallet")
    intake = Intake([packet()])
    a = adm(tmp_path, intake, stops)
    with pytest.raises(RuntimeError):
        a.admit(None, {"uuid": UUID})
    with pytest.raises(ValueError, match="admission already began"):
        a.decline(None, {"uuid": UUID})
    assert intake.responses == []


def test_the_room_s_full_name_is_shown():
    req = build_join_request("home", "5Joiner", "ab" * 32, created_at="2026-12-03T00:00:00Z", uuid=UUID,
                             self_signature="0xs", principal_signature="0xp", profile={"full-name": "Operator S"})
    a = tb.Admissions(intake=Intake([req]), deployment="home", dep=DEP, custodian="5C", state_dir="/tmp/x-unused",
                      verify=lambda *a: True)
    assert a.joining(None, {})["joining"][0]["name"] == "Operator S"



# ---- L4: the people directory and invites with grants ---------------------------------------------------

class InviteIntake(Intake):
    def __init__(self, pending, via=None):
        super().__init__(pending)
        self.via, self._base, self.minted = via or {}, "http://127.0.0.1:8072", []

    def pending_with_invites(self, dep):
        return list(self.pending), dict(self.via)

    def _headers(self):
        return {"X-Custodian-Token": "t"}

    def _http(self, method, url, headers, body):
        self.minted.append((method, url, json.loads(body)))
        return 200, json.dumps({"invite_url": "http://127.0.0.1:8072/join/home?invite=TOK", "invite_id": "jti1",
                                "expires_at": "2026-12-10T00:00:00Z"}).encode()


def test_without_a_directory_seats_say_so_and_invites_wait_for_it(tmp_path):
    a = adm(tmp_path, InviteIntake([packet()]))
    assert a.dep["directory_model"] == "none" and "directory_databook" not in a.dep
    with pytest.raises(ValueError, match="set it up first"):
        a.invite(None, {"first_name": "Asha"})
    assert a.invites(None, {}) == {"invites": [], "directory": None}


def test_the_directory_is_made_once_and_then_every_seat_uses_it(tmp_path):
    made = []

    def dispatch(name, ctx, params):
        made.append((name, params.get("existing")))
        return {"status": "done", "directory": {"uuid": "dir-book", "channel": 9}}
    a = tb.Admissions(intake=InviteIntake([packet()]), deployment="home", dep=DEP, custodian="5C",
                      state_dir=str(tmp_path / "toolbox"), verify=lambda *x: True, dispatch=dispatch)
    out = a.setup_directory(None, {})
    assert out["directory"] == {"uuid": "dir-book", "channel": 9}
    assert a.dep["directory_model"] == "identity" and a.dep["directory_databook"] == {"uuid": "dir-book", "channel": 9}
    a.setup_directory(None, {})                       # again: checks the one it has, makes no second one
    assert made == [("directory_create", None), ("directory_create", {"uuid": "dir-book", "channel": 9})]


def test_a_directory_make_that_never_reported_back_is_not_repeated_blindly(tmp_path):
    def dies(name, ctx, params):
        raise RuntimeError("not signed: refused in the wallet")
    a = tb.Admissions(intake=InviteIntake([]), deployment="home", dep=DEP, custodian="5C",
                      state_dir=str(tmp_path / "toolbox"), verify=lambda *x: True, dispatch=dies)
    with pytest.raises(RuntimeError):
        a.setup_directory(None, {})
    with pytest.raises(ValueError, match="did not finish"):
        a.setup_directory(None, {})


def directory_ready(tmp_path, dispatch):
    a = tb.Admissions(intake=InviteIntake([packet()], via={UUID: {"invite_id": "jti1", "first_use": True}}),
                      deployment="home", dep=DEP, custodian="5C", state_dir=str(tmp_path / "toolbox"),
                      verify=lambda *x: True, dispatch=dispatch, apply_invite=lambda **kw: {"applied": []})
    os.makedirs(tmp_path / "toolbox", exist_ok=True)
    (tmp_path / "toolbox" / "directory.json").write_text(json.dumps({"uuid": "dir-book", "channel": 9}))
    return a


def test_an_invite_mints_a_link_and_files_its_grants(tmp_path):
    seen = {}

    def dispatch(name, ctx, params):
        seen[name] = params
        return {"status": "done", "invite": {"invite_id": params["invite_id"], "state": "open"}}
    a = directory_ready(tmp_path, dispatch)
    books = [{"book_uuid": "b1", "channel": 12, "access": "read"}]
    out = a.invite(None, {"first_name": "Asha", "hours": 48, "books": books})
    p = seen["create_invite"]
    assert p["invite_id"] == "jti1" and p["books"] == books and p["deployment"]["directory_model"] == "identity"
    assert out["path"] == "/join/home?invite=TOK" and a.intake.minted[0][2] == {"ttl_seconds": 48 * 3600}
    assert p["namespaces"] == [] and p["attach_handle"] is None


def test_an_invite_passes_its_departments_and_person_through(tmp_path):
    seen = {}

    def dispatch(name, ctx, params):
        seen[name] = params
        return {"status": "done", "invite": {"invite_id": params["invite_id"], "state": "open"}}
    a = directory_ready(tmp_path, dispatch)
    ns = [{"path": "/research", "seat": "actant"}, {"path": "/press", "seat": "listener"}]
    a.invite(None, {"first_name": "Asha", "namespaces": ns, "attach_handle": "k3m9q2xt"})
    p = seen["create_invite"]
    assert p["namespaces"] == ns and p["attach_handle"] == "k3m9q2xt"


def test_an_invite_that_binds_a_person_beyond_7_days_is_refused_never_shortened(tmp_path):
    seen = {}

    def dispatch(name, ctx, params):
        seen[name] = params
        return {"status": "done", "invite": {"invite_id": params["invite_id"], "state": "open"}}
    a = directory_ready(tmp_path, dispatch)
    with pytest.raises(ValueError, match="at most 168 hours"):
        a.invite(None, {"first_name": "Asha", "attach_handle": "k3m9q2xt", "hours": 169})
    assert a.intake.minted == [] and seen == {}                   # nothing minted, nothing filed
    a.invite(None, {"first_name": "Asha", "attach_handle": "k3m9q2xt", "hours": 168})
    assert a.intake.minted[0][2] == {"ttl_seconds": 168 * 3600}


PREVIEW = {"invite_id": "jti1", "expires_at": "2026-12-10T00:00:00Z", "projects": [],
           "books": [{"label": "OAR 2026", "channel": 21, "access": "write"}]}


class PreviewIntake(InviteIntake):
    def __init__(self, *a, fail=False, **k):
        super().__init__(*a, **k)
        self.published, self.withdrawn, self.fail = [], [], fail

    def publish_invite_preview(self, dep, preview):
        if self.fail:
            raise RuntimeError("intake preview publish returned 500")
        self.published.append((dep, preview))
        return {"ok": True}

    def withdraw_invite_preview(self, dep, invite_id):
        if self.fail:
            raise RuntimeError("intake preview withdraw returned 500")
        self.withdrawn.append((dep, invite_id))
        return {"ok": True}


def _preview_ready(tmp_path, intake, *, revoked_meanwhile=False):
    def dispatch(name, ctx, params):
        if name == "create_invite":
            return {"status": "done", "invite": {"invite_id": params["invite_id"]}, "joiner_preview": PREVIEW}
        if name == "invite_preview":
            return {"status": "done", "preview": None if revoked_meanwhile else PREVIEW}
        if name == "list_invites":
            return {"status": "done", "invites": []}
        return {"status": "done", "invite": {"invite_id": params["invite_id"], "status": "revoked"}}
    a = tb.Admissions(intake=intake, deployment="home", dep=DEP, custodian="5C", state_dir=str(tmp_path / "toolbox"),
                      verify=lambda *x: True, dispatch=dispatch)
    os.makedirs(tmp_path / "toolbox", exist_ok=True)
    (tmp_path / "toolbox" / "directory.json").write_text(json.dumps({"uuid": "dir-book", "channel": 9}))
    return a


def test_an_invite_publishes_what_it_brings_and_a_revoke_withdraws_it(tmp_path):
    intake = PreviewIntake([])
    a = _preview_ready(tmp_path, intake)
    out = a.invite(None, {"first_name": "Asha", "books": [{"book_uuid": "b1", "channel": 21, "access": "write"}]})
    assert out["preview"] == "published" and intake.published == [("home", PREVIEW)]
    assert a.revoke(None, {"invite_id": "jti1"})["preview"] == "withdrawn" and intake.withdrawn == [("home", "jti1")]


def test_a_preview_the_intake_refuses_never_undoes_the_invite_or_the_revoke(tmp_path, capsys):
    a = _preview_ready(tmp_path, PreviewIntake([], fail=True))
    assert a.invite(None, {"first_name": "Asha"})["preview"] == "not_published"
    assert a.revoke(None, {"invite_id": "jti1"})["preview"] == "not_withdrawn"
    assert "RuntimeError" in capsys.readouterr().err
    old = _preview_ready(tmp_path / "old", InviteIntake([]))         # an intake client without the A1 calls
    assert old.invite(None, {"first_name": "Asha"})["preview"] == "not_published"


def test_an_admission_through_an_invite_applies_its_grants(tmp_path):
    got = {}

    def join_accept(ctx, params, *, on_provisioned, verify, apply_invite=None):
        got.update(params=params, apply=apply_invite)
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}}
    a = directory_ready(tmp_path, lambda *x: {"status": "done"})
    a._join_accept = join_accept
    a.admit(None, {"uuid": UUID})
    assert got["params"]["invite_id"] == "jti1" and got["params"]["invite_first_use"] is True
    assert got["apply"] is not None


def test_a_grant_that_did_not_land_does_not_strand_the_admission(tmp_path):
    def seated(ctx, params, *, on_provisioned, verify, apply_invite=None):
        return {"join_response": {"request_uuid": UUID, "status": "accepted"}, "status": "seated_with_followups",
                "followups": [{"step": "invite_grants", "reason": "a book's configurator is another key"}]}
    a = directory_ready(tmp_path, lambda *x: {"status": "done"})
    a._join_accept = seated
    out = a.admit(None, {"uuid": UUID})
    assert a.intake.responses and out["followups"][0]["step"] == "invite_grants"


def test_the_preview_shows_the_invite_its_first_use_and_a_digest_admit_carries(tmp_path):
    def dispatch(name, ctx, params):
        if name == "list_invites":
            return {"invites": [{"invite_id": "jti1", "first_name": "Asha", "status": "open",
                                 "grants": [{"kind": "book", "book_uuid": "b1", "access": "write"}]}]}
        assert name == "seat_preview" and params["invite_id"] == "jti1"
        return {"status": "done", "digest": "dg1"}
    a = directory_ready(tmp_path, dispatch)
    pv = a.preview(None, {"uuid": UUID})
    assert pv["digest"] == "dg1" and pv["first_use"] is True and pv["invite"]["first_name"] == "Asha"
    got = {}
    a._join_accept = lambda ctx, params, **kw: got.update(params) or {"join_response": {"request_uuid": UUID}}
    a.admit(None, {"uuid": UUID, "preview_digest": "dg1"})
    assert got["preview_digest"] == "dg1"


def test_the_workstation_tick_reaches_the_preview_and_the_seat(tmp_path):
    seen = {}

    def dispatch(name, ctx, params):
        if name == "seat_preview":
            seen["preview"] = params.get("machine_kind")
            return {"status": "done", "digest": f"dg-{params.get('machine_kind')}"}
        return {"invites": []}
    a = directory_ready(tmp_path, dispatch)
    a._join_accept = lambda ctx, params, **kw: seen.update(seat=params.get("machine_kind")) or {
        "join_response": {"request_uuid": UUID}}
    pv = a.preview(None, {"uuid": UUID, "machine_kind": "workstation"})
    with pytest.raises(ValueError, match="changed since"):              # the tick is part of what was shown
        a.admit(None, {"uuid": UUID, "preview_digest": pv["digest"]})
    with pytest.raises(ValueError, match="only ever ticked"):
        a.admit(None, {"uuid": UUID, "machine_kind": "cloud_vm"})
    a.admit(None, {"uuid": UUID, "preview_digest": pv["digest"], "machine_kind": "workstation"})
    assert seen == {"preview": "workstation", "seat": "workstation"}


def test_a_directory_make_with_no_coordinates_is_a_failure_not_a_crash(tmp_path):
    a = tb.Admissions(intake=InviteIntake([]), deployment="home", dep=DEP, custodian="5C",
                      state_dir=str(tmp_path / "toolbox"), verify=lambda *x: True,
                      dispatch=lambda *x: {"status": "failed", "reason": "not signed"})
    with pytest.raises(RuntimeError, match="not signed"):
        a.setup_directory(None, {})
    a._dispatch = lambda *x: {"status": "done", "directory": {"uuid": "d", "channel": 9}}
    assert a.setup_directory(None, {"again": True})["directory"]["uuid"] == "d"


def test_a_revoke_between_filing_and_publishing_withdraws_the_preview(tmp_path):
    intake = PreviewIntake([])
    a = _preview_ready(tmp_path, intake, revoked_meanwhile=True)
    assert a.invite(None, {"first_name": "Asha"})["preview"] == "withdrawn"
    assert intake.withdrawn == [("home", "jti1")]


def test_a_withdraw_that_failed_is_tried_again_on_the_next_listing(tmp_path):
    intake = PreviewIntake([], fail=True)
    a = _preview_ready(tmp_path, intake)
    assert a.revoke(None, {"invite_id": "jti1"})["preview"] == "not_withdrawn"
    assert json.loads((tmp_path / "toolbox" / "preview-withdrawals.json").read_text()) == ["jti1"]
    intake.fail = False
    a.invites(None, {})
    assert intake.withdrawn == [("home", "jti1")]
    assert not (tmp_path / "toolbox" / "preview-withdrawals.json").exists()


def test_a_door_for_a_requested_invite_is_minted_for_this_archive_and_an_error_never_repeats_the_body(tmp_path):
    intake = PreviewIntake([])
    a = _preview_ready(tmp_path, intake)
    door = a.mint_door(deployment="home", ttl_seconds=3600)
    assert door["invite_id"] == "jti1" and intake.minted[0][2] == {"ttl_seconds": 3600}
    with pytest.raises(ValueError, match="this archive only"):
        a.mint_door(deployment="other", ttl_seconds=3600)
    intake._http = lambda *x: (500, b"invite=TOK")
    with pytest.raises(RuntimeError) as e:
        a.mint_door(deployment="home", ttl_seconds=3600)
    assert "TOK" not in str(e.value)


@pytest.mark.parametrize("meanwhile, says", [(False, "published"), (True, "withdrawn")])
def test_what_a_requested_invite_brings_is_published_unless_it_was_revoked_meanwhile(tmp_path, meanwhile, says):
    intake = PreviewIntake([])
    a = _preview_ready(tmp_path, intake, revoked_meanwhile=meanwhile)
    assert a.publish_requested(None, {"invite_id": "jti1", "joiner_preview": PREVIEW}) == says
    assert intake.published and bool(intake.withdrawn) == meanwhile


@pytest.mark.parametrize("status, goes_on", [(None, True), (404, True), (405, True), (501, True), (409, False), (500, False)])
def test_the_intake_is_told_that_a_person_admits_before_anything_begins(tmp_path, status, goes_on):
    """So its automatic lanes leave the join alone. Where it refuses, nothing began and the join can still be declined."""
    intake, order = Intake([packet()]), []

    def said(dep, uuid, state):
        order.append(state)
        if status:
            raise RuntimeError(f"intake /progress returned {status}")

    def join(ctx, p, **kw):
        order.append("seat")
        return {"status": "accepted", "join_response": {"request_uuid": UUID}, "book": {}}
    intake.set_seat_progress = said
    a = adm(tmp_path, intake, join_accept=join)
    if goes_on:
        assert a.admit(None, {"uuid": UUID})["admitted"] == "5Joiner" and order == ["approved", "seat"]
    else:
        with pytest.raises(RuntimeError, match=str(status)):
            a.admit(None, {"uuid": UUID})
        assert order == ["approved"] and a.decline(None, {"uuid": UUID}) == {"declined": "5Joiner"}


def test_an_admission_whose_answer_was_half_stored_is_finished_by_admitting_again(tmp_path, monkeypatch):
    """The intake kept the answer and stopped before it marked the join answered. Declining is refused by then."""
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from intake.app import create_app
    from intake.client import IntakeClient
    from intake.onboarding import acceptance_response
    from intake.store import FileStore
    store = FileStore(str(tmp_path / "intake"))
    store.put_request("home", packet())
    c = TestClient(create_app(store, custodian_token="cap", directory={"home": {}}), raise_server_exceptions=False)

    def http(method, url, headers, body):
        r = c.request(method, url.replace("http://intake", ""), headers=headers, content=body)
        return r.status_code, r.content

    def join(ctx, p, **kw):
        return {"status": "accepted", "book": {}, "join_response": acceptance_response(
            p["packet"], rpc="ws://x", genesis="0x1", media="http://x", channels=[], principal_channel=9, keyring=[], first_acts=[],
            now="2026-12-03T01:00:00Z")}
    a = adm(tmp_path, IntakeClient("http://intake", "cap", http=http), join_accept=join)
    real, stopped = type(store._bucket.blob("x")).upload_from_string, []

    def upload(self, *x, **kw):
        if "/requests/" in self.path and store.get_response("home", UUID) is not None and not stopped:
            stopped.append(1)
            raise OSError("stopped in between")
        return real(self, *x, **kw)
    monkeypatch.setattr(type(store._bucket.blob("x")), "upload_from_string", upload)
    with pytest.raises(RuntimeError, match="respond returned 500"):
        a.admit(None, {"uuid": UUID})
    assert stopped and store.get_request("home", UUID)["status"] == "pending"
    with pytest.raises(ValueError, match="admit it to finish"):
        a.decline(None, {"uuid": UUID})
    a.admit(None, {"uuid": UUID})
    assert store.get_request("home", UUID)["status"] == "accepted"

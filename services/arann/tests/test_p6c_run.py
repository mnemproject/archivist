"""P6c: planning a change of where services run as a sheet (writes nothing), and running it on the person's yes bound to the
digest and the card: journaled, resumable at every step, undone by label. Every executor here is a double: nothing touches
a cloud project, DNS, a tenant or a chain."""
import json
import os

import pytest

from arann import archconfig as ac
from arann import cli
from arann import configrun as cr
from arann import journal as jn


class Fake(cr.Executor):
    """Records what it was asked; can be told to fail at a step, or to find a step already true."""

    def __init__(self, fail=(), already=(), verify_ok=True):
        self.log, self.fail, self.is_already, self.verify_ok = [], set(fail), set(already), verify_ok

    def can(self, step):
        return None

    def already(self, step):
        return step["name"] in self.is_already

    def do(self, step):
        self.log.append(("do", step["name"]))
        if step["name"] in self.fail:
            raise RuntimeError(f"{step['name']} broke")
        return {"did": step["name"]}

    def undo(self, step):
        self.log.append(("undo", step["name"]))
        return {}

    def verify(self, service, runs):
        self.log.append(("verify", service))
        return self.verify_ok

    def did(self):
        return [n for k, n in self.log if k == "do"]


@pytest.fixture
def dep(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    return cli.open_manifest("home")


def record(dep, preset="1", **declared):
    r = ac.apply_request(None, preset=preset, declared=declared or None, deployment="home")
    ac.apply_setup(dep.data, r, yes=True, expect=ac.plan(None, r)["digest"])
    return ac.read(dep.data)


def env(**kw):
    base = dict(inflight=lambda: [], invites=lambda: [], last_seen=lambda: "2026-12-14T08:00:00+00:00",
                live=lambda: {"placement": None}, executor=Fake())
    base.update(kw)
    return cr.Env(**base)


def OPEN(iid, **kw):
    return {"invite_id": iid, "status": "open", "kind": "person", **kw}


def tree_hash(root):
    import hashlib
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        h.update(str(p.relative_to(root)).encode())
        if p.is_file() and not p.is_symlink():
            h.update(p.read_bytes())
        h.update(b"d" if p.is_dir() else b"f")
    return h.hexdigest()


def want(cur, preset="2", **declared):
    return ac.apply_request(cur, preset=preset, declared=declared or None, deployment="home")


def go(dep, req, e, **kw):
    cur = ac.read(dep.data)
    sh = cr.build_sheet("home", cur, req, e)
    args = dict(digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
    args.update(kw)
    return cr.run(dep.data, "home", req, **args)


def snapshot(root):
    return sorted((str(p), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file())


# ---- the sheet ----

def test_a_sheet_needs_a_record_first(dep):
    sh = cr.build_sheet("home", None, want(None, "1"), env())
    assert sh["digest"] is None and "arann config apply" in sh["blockers"][0] and not sh["runnable"]
    assert "sheet:" in cr.render_sheet(sh)


def test_the_sheet_lists_the_steps_in_order_and_writes_nothing(dep):
    cur = record(dep)
    before = snapshot(dep.data)
    sh = cr.build_sheet("home", cur, want(cur), env())
    names = [s["name"] for s in sh["steps"]]
    assert names[0] == "pause-processor" and names[-3:] == ["resume-processor", "write-record", "read-back"]
    moved = [n for n in names if n.startswith("move-")]
    assert moved == [f"move-{s}" for s in ("chain", "object-store", "datastore", "index", "media", "intake", "chain-relay")]
    assert all(s["rollback"] for s in sh["steps"]) and sh["writes"] == "nothing"
    assert snapshot(dep.data) == before and sh["runnable"]
    text = cr.render_sheet(sh)
    assert "rollback:" in text and f"digest: {sh['digest']}" in text and f"card:   {sh['card']}" in text
    assert "cost: a Google Cloud project" in sh["cost"] or "Google Cloud" in text


def test_a_local_only_change_costs_nothing_and_says_so(dep):
    cur = record(dep)
    req = ac.apply_request(cur, sets={"door": "local"})
    sh = cr.build_sheet("home", cur, req, env())
    assert sh["cost"] == cr.COST["local"] and [s["kind"] for s in sh["steps"] if s["name"].startswith("move-")] == ["local"]


def test_a_key_move_is_its_own_step_before_the_hand_and_only_by_encrypted_backup(dep):
    cur = record(dep, "2")
    sh = cr.build_sheet("home", cur, want(cur, "3", key_backup=True), env())
    names = [s["name"] for s in sh["steps"]]
    assert names.index("key-move") == names.index("move-hand") - 1
    key = next(s for s in sh["steps"] if s["name"] == "key-move")
    assert "encrypted backup" in key["title"] and "passphrase typed by you on your own screen" in key["title"]
    assert "never by this run" in key["rollback"]
    assert any(x.startswith("key: custodian key and book keyring (hand)") and "encrypted backup" in x for x in sh["data_and_keys"])


def test_a_blocked_change_says_why_and_is_not_runnable(dep):
    cur = record(dep)
    sh = cr.build_sheet("home", cur, want(cur), env(inflight=lambda: ["req-1", "req-2"]))
    assert any("2 request(s) in progress" in b for b in sh["blockers"]) and not sh["runnable"]
    sh = cr.build_sheet("home", cur, want(cur), env(inflight=lambda: None))
    assert any("could not be read" in b for b in sh["blockers"])


def test_a_refused_target_blocks_the_sheet_with_the_validators_words(dep):
    cur = record(dep)
    bad = ac.apply_request(cur, sets={"index": "cloud"})
    sh = cr.build_sheet("home", cur, bad, env())
    assert any("[content-plane-split]" in b for b in sh["blockers"])


def test_preset_3_cannot_lose_its_authenticator_through_a_change_either(dep):
    cur = record(dep, "2")
    req = want(cur, "3", key_backup=True, authenticator=False)
    assert any("cannot be declared away" in b for b in cr.build_sheet("home", cur, req, env())["blockers"])


def test_moving_the_intake_lists_every_open_invite_and_never_breaks_one_silently(dep):
    cur = record(dep, "2")
    req = ac.apply_request(cur, sets={"intake": "off"})
    sh = cr.build_sheet("home", cur, req, env(invites=lambda: [OPEN("h-b"), OPEN("h-a")]))
    assert sh["invites"] == ["h-a (person)", "h-b (person)"]
    assert any("2 open invite(s) stop working" in n and "h-a (person), h-b (person)" in n for n in sh["notes"])
    sh = cr.build_sheet("home", cur, req, env(invites=lambda: None))
    assert any("open invites could not be read" in b for b in sh["blockers"])


def test_invites_are_not_read_when_the_intake_does_not_move(dep):
    cur = record(dep)

    def boom():
        raise AssertionError("invites read for a change that leaves the intake alone")
    sh = cr.build_sheet("home", cur, ac.apply_request(cur, sets={"door": "local"}), env(invites=boom))
    assert sh["invites"] is None


def test_the_digest_covers_the_invites_the_person_saw_but_not_the_last_seen_time(dep):
    cur = record(dep, "2")
    req = ac.apply_request(cur, sets={"intake": "off"})
    one = cr.build_sheet("home", cur, req, env(invites=lambda: [OPEN("a")]))
    two = cr.build_sheet("home", cur, req, env(invites=lambda: [OPEN("a"), OPEN("b")]))
    assert one["digest"] != two["digest"]
    seen = cr.build_sheet("home", cur, req, env(invites=lambda: [OPEN("a")], last_seen=lambda: "2026-12-15T00:00:00+00:00"))
    assert seen["digest"] == one["digest"] and seen["card"] == one["card"]


def test_q20_the_digest_shows_when_the_laptop_processor_was_last_seen(dep):
    cur = record(dep)
    sh = cr.build_sheet("home", cur, want(cur), env(last_seen=lambda: "2026-12-14T08:00:00+00:00"))
    assert sh["last_seen"] == "2026-12-14T08:00:00+00:00"
    assert any("joins wait while this machine sleeps" in n and "2026-12-14T08:00:00" in n for n in sh["notes"])
    sh = cr.build_sheet("home", cur, want(cur), env(last_seen=lambda: None))
    assert "not known" in " ".join(sh["notes"])
    cur3 = record_other = cur
    far = ac.apply_request(cur3, sets={"door": "local"})
    assert cr.build_sheet("home", cur3, far, env())["last_seen"] is None          # no cloud intake, nothing to wait on


def test_the_card_moves_with_the_record_the_sides_and_the_live_state(dep):
    cur = record(dep)
    req = want(cur)
    a = cr.card_of("home", cur, req, {})
    assert a == cr.card_of("home", cur, req, {})
    assert a != cr.card_of("other", cur, req, {})
    assert a != cr.card_of("home", cur, req, {"placement": {"project": "p"}})
    assert a != cr.card_of("home", ac.apply_request(cur, declared={"key_backup": True}), req, {})
    assert a != cr.card_of("home", cur, ac.apply_request(cur, sets={"door": "local"}), {})


def test_the_digest_is_the_steps_and_the_request(dep):
    cur = record(dep)
    d = cr.build_sheet("home", cur, want(cur), env())["digest"]
    assert d != cr.build_sheet("home", cur, ac.apply_request(cur, sets={"door": "local"}), env())["digest"]


def test_a_service_leaving_the_cloud_is_a_cloud_step_too(dep):
    cur = record(dep, "2")
    sh = cr.build_sheet("home", cur, ac.apply_request(cur, sets={"intake": "local"}), env())
    step = next(s for s in sh["steps"] if s["name"] == "move-intake")
    assert step["kind"] == "cloud" and sh["cost"] == cr.COST["cloud"]


def test_the_digest_binds_the_request_beyond_which_steps_it_has(dep):
    cur = record(dep)
    a = cr.build_sheet("home", cur, want(cur), env())
    b = cr.build_sheet("home", cur, want(cur, key_backup=True), env())
    assert [s["name"] for s in a["steps"]] == [s["name"] for s in b["steps"]] and a["digest"] != b["digest"]


def test_the_digest_binds_the_steps_so_an_upgraded_arann_cannot_run_an_old_yes(dep, monkeypatch):
    cur = record(dep)
    req = want(cur)
    before = cr.build_sheet("home", cur, req, env())["digest"]
    real = cr.steps_for
    monkeypatch.setattr(cr, "steps_for", lambda c, r: real(c, r) + [{"name": "extra", "kind": "local", "service": "x", "title": "t",
                                                                   "rollback": "r", "downtime": "none"}])
    assert cr.build_sheet("home", cur, req, env())["digest"] != before


# ---- the sheet says what data and which keys move ----

@pytest.mark.parametrize("svc,data,key", [
    ("chain", "the chain's database", "validator seeds"), ("object-store", "content bytes", None),
    ("datastore", "the index's database", None), ("index", "lookup data", None), ("media", None, "capability key"),
    ("intake", "intake's deposits", None), ("processor", "processor's state", None), ("watcher", "watcher's state", None),
    ("hand", None, "custodian key"), ("auth", None, "session secrets"), ("console", None, None),
    ("custodian-session", None, None), ("ticker", None, None)])
def test_each_service_move_names_its_data_and_its_key(svc, data, key):
    got = cr.moves_of([{"service": svc, "from": "local", "to": "cloud"}])
    text = " | ".join(got)
    assert (data in text) if data else ("data:" not in text)
    assert (key in text) if key else ("key:" not in text)
    if not data and not key:
        assert got == ["no key and no data move"]


def test_one_to_two_says_the_content_plane_the_chain_and_the_media_key_move(dep):
    cur = record(dep)
    sh = cr.build_sheet("home", cur, want(cur), env())
    text = cr.render_sheet(sh)
    for w in ("the chain's database", "content bytes", "the index's database", "lookup data", "validator seeds",
              "capability key"):
        assert w in text
    assert "no key and no data move" not in text


# ---- the plan writes nothing and calls no one ----

@pytest.mark.parametrize("preset", ["2", "3"])
@pytest.mark.parametrize("as_json", [False, True])
def test_config_plan_leaves_the_whole_tree_as_it_was_and_makes_no_connection(dep, tmp_path, monkeypatch, capsys, preset, as_json):
    import socket
    import urllib.request
    record(dep)
    (dep.data / "secrets").mkdir(exist_ok=True)

    def no_net(*a, **k):
        raise AssertionError("config plan made a network call")
    monkeypatch.setattr(urllib.request, "urlopen", no_net)
    monkeypatch.setattr(socket.socket, "connect", no_net)
    before = tree_hash(tmp_path)
    args = ["config", "plan", "home", "--preset", preset, "--key-backup"] + (["--json"] if as_json else [])
    cli.main(args)
    out = capsys.readouterr().out
    assert tree_hash(tmp_path) == before
    assert not (dep.data / "secrets" / "toolbox-token.key").exists()
    assert ("could not be read" in out) or as_json                          # the invites say they were not read


def test_the_invite_reader_never_calls_without_a_token_file_or_a_toolbox_port(dep, monkeypatch):
    called = []
    monkeypatch.setattr(cli, "_org_call", lambda *a, **k: called.append(1) or (lambda t, p: {"invites": []}))
    e = cli._config_env(dep)
    assert e.invites() is None and called == []                              # no token file
    (dep.data / "secrets").mkdir(exist_ok=True)
    (dep.data / "secrets" / "toolbox-token.key").write_text("t")
    assert e.invites() == [] and called == [1]                               # token and port: the read is made
    monkeypatch.setattr(cli, "_org_call", lambda *a, **k: (lambda t, p: {"invites": "nonsense"}))
    assert e.invites() is None


def test_an_unreachable_toolbox_reads_as_unreadable_not_as_no_invites(dep, monkeypatch, capsys):
    record(dep, "2")
    (dep.data / "secrets").mkdir(exist_ok=True)
    (dep.data / "secrets" / "toolbox-token.key").write_text("t")

    def down(*a, **k):
        raise cli.ToolboxUnreachable("down")
    monkeypatch.setattr(cli, "_toolbox_call", down)
    assert cli._config_env(dep).invites() is None
    cli.main(["config", "plan", "home", "--set", "intake=off"])
    assert "open invites could not be read" in capsys.readouterr().out


# ---- only open invites, never a name or an email ----

def test_the_intake_move_lists_open_invites_only_and_labels_machine_invites(dep):
    cur = record(dep, "2")
    req = ac.apply_request(cur, sets={"intake": "off"})
    rows = [OPEN("i-1"), OPEN("i-2", kind="machine", machine_of="ana"), {"invite_id": "i-3", "status": "used", "kind": "person"},
            {"invite_id": "i-4", "status": "revoked", "kind": "person"}, {"invite_id": "i-5", "status": "expired"}]
    sh = cr.build_sheet("home", cur, req, env(invites=lambda: rows))
    assert sh["invites"] == ["i-1 (person)", "i-2 (machine of ana)"]
    assert any("2 open invite(s)" in n for n in sh["notes"])
    none = cr.build_sheet("home", cur, req, env(invites=lambda: rows[2:]))
    assert none["invites"] == [] and any("0 open invite(s)" in n for n in none["notes"])


def test_no_email_or_name_is_ever_printed_for_an_invite(dep):
    cur = record(dep, "2")
    req = ac.apply_request(cur, sets={"intake": "off"})
    rows = [OPEN("i-1", email="ana@example.org", first_name="Ana", last_name="Example", attach_handle="ana@example.org"),
            OPEN("i-2@example.org", kind="machine", machine_of="bo@example.org", email="bo@example.org")]
    sh = cr.build_sheet("home", cur, req, env(invites=lambda: rows))
    blob = cr.render_sheet(sh) + json.dumps(sh)
    assert "@" not in blob and "Ana" not in blob and "example.org" not in blob
    assert sh["invites"] == ["? (machine)", "i-1 (person)"] or sorted(sh["invites"]) == sh["invites"]


# ---- undoing a run that never got to the record ----

def test_abandon_after_a_failed_record_write_closes_the_run_and_frees_the_archive(dep, monkeypatch):
    cur = record(dep)
    e = env()
    real = ac.write_record
    monkeypatch.setattr(ac, "write_record", lambda *a, **k: (_ for _ in ()).throw(OSError("ENOSPC")))
    res = go(dep, want(cur), e)
    assert res["status"] == "stopped" and res["at"] == "write-record"
    assert jn.open_move(dep.data).state("write-record") == "failed"
    monkeypatch.setattr(ac, "write_record", real)
    out = cr.abandon(dep.data, "home", confirm="home", env=e)
    assert out["status"] == "abandoned" and jn.open_move(dep.data) is None and ac.read(dep.data) == cur


def test_abandon_while_the_write_was_running_only_if_the_record_is_untouched(dep, monkeypatch):
    cur = record(dep)
    req = want(cur)
    e = env()

    class Die(BaseException):
        pass
    real = ac.write_record
    monkeypatch.setattr(ac, "write_record", lambda *a, **k: (_ for _ in ()).throw(Die()))
    with pytest.raises(Die):
        go(dep, req, e)
    assert jn.open_move(dep.data).state("write-record") == "running"
    monkeypatch.setattr(ac, "write_record", real)
    ac.write_record(dep.data, req)                                        # the write DID land before the kill
    with pytest.raises(cr.RunRefused, match="switch-over is past"):
        cr.abandon(dep.data, "home", confirm="home", env=e)
    ac.write_record(dep.data, ac._norm(cur))                              # put the old record back: untouched again
    assert cr.abandon(dep.data, "home", confirm="home", env=e)["status"] == "abandoned"


def test_retire_and_move_leave_a_config_run_journal_alone(dep, monkeypatch, capsys):
    from types import SimpleNamespace
    j = jn.create(dep.data, direction="config-run", agreement={"a": 1}, plan={"steps": [{"name": "s"}]})
    j.start("s")
    j.finish("s", {})                                                     # verified, closed
    assert cli.main(["retire", "home", "--side", "this-machine", "--confirm", "home"]) == 1
    assert "no finished move" in capsys.readouterr().err
    j2 = jn.create(dep.data, direction="config-run", agreement={"b": 1}, plan={"steps": [{"name": "s"}]})
    from arann import moveplan, side
    monkeypatch.setattr(side, "load_side", lambda p: SimpleNamespace())
    monkeypatch.setattr(moveplan, "plan_move", lambda **k: SimpleNamespace(runnable=True, ready=True, agreement=lambda: {}, plan=lambda: {},
                                                                           render=lambda: "", notes=[], direction="x"))
    assert cli.main(["move", "home", "--from", "somewhere.yaml"]) == 1
    assert "change of configuration" in capsys.readouterr().err
    assert j2.is_open


# ---- two runs together, and a journal conflict ----

def test_a_journal_conflict_is_a_sentence_not_a_traceback(dep, monkeypatch, capsys):
    cur = record(dep)

    def boom(*a, **k):
        raise jn.JournalError("changed by another arann")
    monkeypatch.setattr(cr, "run", boom)
    assert cli.main(["config", "run", "home", "--preset", "2", "--digest", "a", "--expect", "b", "--yes", "--confirm", "home"]) == 1
    assert "changed by another arann" in capsys.readouterr().err


def test_a_run_that_loses_the_race_to_open_the_journal_has_its_own_sentence(dep, monkeypatch):
    cur = record(dep)
    req = want(cur)
    e = env()
    sh = cr.build_sheet("home", cur, req, e)

    def lost(*a, **k):
        raise jn.JournalError("move x is still open; continue it with `arann move`, or stop it with `arann move --abandon`")
    monkeypatch.setattr(jn, "create", lost)
    with pytest.raises(cr.RunRefused) as ei:
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
    assert "arann move" not in str(ei.value) and "config run" in str(ei.value) and e.executor.log == []


def test_a_resume_that_loses_the_journal_to_another_arann_is_told_to_run_again(dep, monkeypatch):
    cur = record(dep)
    req = want(cur)
    e = env()
    sh = cr.build_sheet("home", cur, req, e)

    def lost(self, step):
        raise jn.JournalError("changed by another arann since this one read it")
    monkeypatch.setattr(jn.Journal, "start", lost)
    with pytest.raises(cr.RunRefused, match="run the same command again"):
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)


def test_the_cost_line_promises_nothing_arann_does_not_do():
    assert "shows the cost line" not in cr.COST["cloud"] and "does not price" in cr.COST["cloud"]


# ---- the run: what refuses, and does nothing ----

def test_run_needs_the_yes_the_archives_name_the_digest_and_the_card(dep):
    cur = record(dep)
    req, e = want(cur), env()
    sh = cr.build_sheet("home", cur, req, e)
    for kw, msg in (({"yes": False}, "needs your yes"), ({"confirm": None}, "must name the archive"),
                    ({"confirm": "other"}, "must name the archive"), ({"digest": None}, "stale"), ({"digest": "0" * 64}, "stale"),
                    ({"card": "0" * 64}, "stale"), ({"card": None}, "stale")):
        args = dict(digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
        args.update(kw)
        with pytest.raises(cr.RunRefused, match=msg):
            cr.run(dep.data, "home", req, **args)
    assert e.executor.log == [] and not list(jn.journals(dep.data)) and ac.read(dep.data) == cur


def test_a_moved_target_is_refused_and_does_nothing(dep):
    cur = record(dep)
    req = want(cur)
    sh = cr.build_sheet("home", cur, req, env(live=lambda: {"placement": None}))
    e = env(live=lambda: {"placement": {"project": "someone-moved-it"}})
    with pytest.raises(cr.RunRefused, match="archive moved"):
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
    assert e.executor.log == [] and not list(jn.journals(dep.data))


def test_a_request_filed_since_the_plan_stops_the_run_before_it_starts(dep):
    cur = record(dep)
    req = want(cur)
    sh = cr.build_sheet("home", cur, req, env())
    e = env(inflight=lambda: ["req-9"])
    with pytest.raises(cr.RunRefused, match="cannot start"):
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
    assert e.executor.log == [] and not list(jn.journals(dep.data))


def test_a_run_never_writes_a_refused_or_blocked_target(dep):
    cur = record(dep)
    bad = ac.apply_request(cur, sets={"index": "cloud"})
    with pytest.raises(cr.RunRefused, match="cannot start"):
        cr.run(dep.data, "home", bad, digest="x", card="y", yes=True, confirm="home", env=env())
    assert ac.read(dep.data) == cur


def test_with_no_executor_a_moving_change_is_refused_before_anything_starts(dep):
    cur = record(dep)
    e = cr.Env(inflight=lambda: [], invites=lambda: [], executor=cr.PlannedOnly())
    req = want(cur)
    sh = cr.build_sheet("home", cur, req, e)
    assert sh["unrunnable"] and not sh["runnable"] and "planned and printed only" in sh["why_not"][0]
    assert "pause-processor" in sh["unrunnable"] and "move-chain" in sh["unrunnable"]
    with pytest.raises(cr.RunRefused, match="Nothing was started"):
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=e)
    assert not list(jn.journals(dep.data)) and ac.read(dep.data) == cur


def test_another_open_move_blocks_a_run(dep):
    cur = record(dep)
    jn.create(dep.data, direction="gcp-apply", agreement={"a": 1}, plan={"steps": [{"name": "s"}]})
    with pytest.raises(cr.RunRefused, match="gcp-apply .* is open"):
        go(dep, want(cur), env())
    assert ac.read(dep.data) == cur


# ---- the run: doing it ----

def test_a_declaration_alone_runs_with_no_executor_and_writes_the_record(dep):
    cur = record(dep)
    req = ac.apply_request(cur, declared={"key_backup": True})
    e = cr.Env(inflight=lambda: [], invites=lambda: [], executor=cr.PlannedOnly())
    res = go(dep, req, e)
    assert res["status"] == "done" and res["steps"] == ["write-record", "read-back"]
    assert ac.read(dep.data)["declared"]["key_backup"] is True
    assert [j.status for j in jn.journals(dep.data)] == ["verified"]


def test_a_full_run_does_every_step_in_order_then_writes_and_reads_back(dep):
    cur = record(dep)
    e = env()
    req = want(cur)
    sh = cr.build_sheet("home", cur, req, e)
    res = go(dep, req, e)
    assert res["status"] == "done"
    assert e.executor.did() == [s["name"] for s in sh["steps"] if s["kind"] != "record"]
    assert ac.read(dep.data) == ac._norm(req)
    assert [k for k, _ in e.executor.log if k == "verify"] and [j.status for j in jn.journals(dep.data)] == ["verified"]
    assert ("verify", "chain") in e.executor.log


STEPS = [s["name"] for s in cr.steps_for(ac.from_preset("1", "home"), ac.from_preset("2", "home"))]


@pytest.mark.parametrize("broken", STEPS)
def test_every_resume_point(dep, broken):
    """Break the run at each step in turn; the next run finishes it, repeating no step that was done."""
    cur = record(dep)
    req = want(cur)
    first = env(executor=Fake(fail=() if broken in ("write-record", "read-back") else (broken,),
                              verify_ok=broken != "read-back"))
    sh = cr.build_sheet("home", cur, req, first)
    real_write = ac.write_record
    if broken == "write-record":
        def once(*a, **k):
            ac.write_record = real_write
            raise OSError("disk full")
        ac.write_record = once
    try:
        res = cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=first)
    finally:
        ac.write_record = real_write
    assert res["status"] == "stopped" and res["at"] == broken
    done_before = list(first.executor.did())
    assert (ac.read(dep.data) == cur) == (broken != "read-back")             # written only at the last-but-one step
    second = env()
    res = cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=second)
    assert res["status"] == "done"
    redone = [n for n in second.executor.did() if n in done_before and n != broken]
    assert redone == [] and ac.read(dep.data) == ac._norm(req)
    assert [j.status for j in jn.journals(dep.data)] == ["verified"]


def test_a_killed_run_resumes_where_it_stopped(dep):
    cur = record(dep)
    req = want(cur)

    class Killed(Fake):
        def do(self, step):
            if step["name"] == "move-index":
                raise KeyboardInterrupt
            return super().do(step)
    first = env(executor=Killed())
    sh = cr.build_sheet("home", cur, req, first)
    with pytest.raises(KeyboardInterrupt):
        cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=first)
    j = jn.open_move(dep.data)
    assert j.state("move-index") == "running" and j.state("move-media") == "pending"
    second = env()
    assert cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=second)["status"] == "done"
    assert "move-chain" not in second.executor.did() and "move-index" in second.executor.did()


def test_a_step_already_true_is_skipped(dep):
    cur = record(dep)
    e = env(executor=Fake(already=("move-chain", "pause-processor")))
    go(dep, want(cur), e)
    assert "move-chain" not in e.executor.did() and "pause-processor" not in e.executor.did()
    j = next(iter(jn.journals(dep.data)))
    assert j.evidence("move-chain") == {"skipped": "already true"}


def test_the_record_is_not_written_while_a_service_step_fails(dep):
    cur = record(dep)
    e = env(executor=Fake(fail=("move-media",)))
    res = go(dep, want(cur), e)
    assert res["status"] == "stopped" and "move-media broke" in res["why"]
    assert ac.read(dep.data) == cur
    assert jn.open_move(dep.data).state("move-media") == "failed"


def test_read_back_failing_stops_after_the_record_and_a_rerun_finishes(dep):
    cur = record(dep)
    req = want(cur)
    first = env(executor=Fake(verify_ok=False))
    res = go(dep, req, first)
    assert res["status"] == "stopped" and res["at"] == "read-back" and "could not read back" in res["why"]
    assert ac.read(dep.data) == ac._norm(req)


def test_a_resume_whose_executor_cannot_do_the_step_stops_there(dep):
    cur = record(dep)
    req = want(cur)
    first = env(executor=Fake(fail=("move-media",)))
    sh = cr.build_sheet("home", cur, req, first)
    cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=first)

    class Cannot(Fake):
        def can(self, step):
            return "this machine can no longer do that" if step["name"] == "move-media" else None
    second = env(executor=Cannot())
    res = cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=second)
    assert res["status"] == "stopped" and res["at"] == "move-media" and "no longer do that" in res["why"]
    assert "move-media" not in second.executor.did() and ac.read(dep.data) == cur


def test_a_record_that_reads_back_differently_is_caught(dep, monkeypatch):
    cur = record(dep)
    req = want(cur)
    real = ac.write_record

    def wrong(data, cfg):
        return real(data, ac.from_preset("1", "home"))                 # something else lands on disk
    monkeypatch.setattr(ac, "write_record", wrong)
    res = go(dep, req, env())
    assert res["status"] == "stopped" and res["at"] == "read-back" and "not the record that was written" in res["why"]


def test_an_open_run_is_finished_only_with_the_same_digest_card_and_change(dep):
    cur = record(dep)
    req = want(cur)
    first = env(executor=Fake(fail=("move-media",)))
    sh = cr.build_sheet("home", cur, req, first)
    cr.run(dep.data, "home", req, digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=first)
    other = env()
    for kw in ({"digest": "0" * 64}, {"card": "0" * 64}):
        args = dict(digest=sh["digest"], card=sh["card"], yes=True, confirm="home", env=other)
        args.update(kw)
        with pytest.raises(cr.RunRefused, match="different digest or card"):
            cr.run(dep.data, "home", req, **args)
    with pytest.raises(cr.RunRefused, match="not the change the open run was agreed for"):
        cr.run(dep.data, "home", ac.apply_request(cur, sets={"door": "local"}), digest=sh["digest"], card=sh["card"],
               yes=True, confirm="home", env=other)
    assert other.executor.log == []


# ---- undoing ----

def test_abandon_undoes_what_the_run_made_newest_first_and_writes_no_record(dep):
    cur = record(dep)
    e = env(executor=Fake(fail=("move-media",)))
    go(dep, want(cur), e)
    res = cr.abandon(dep.data, "home", confirm="home", env=e)
    assert res["status"] == "abandoned"
    assert res["undone"] == ["move-media", "move-index", "move-datastore", "move-object-store", "move-chain", "pause-processor"]
    assert [n for k, n in e.executor.log if k == "undo"] == res["undone"]
    assert ac.read(dep.data) == cur and jn.open_move(dep.data) is None
    again = env()
    assert go(dep, want(cur), again)["status"] == "done"                     # a fresh run after an abandon


def test_abandon_needs_the_name_and_an_open_change_and_not_a_written_record(dep):
    cur = record(dep)
    with pytest.raises(cr.RunRefused, match="must name the archive"):
        cr.abandon(dep.data, "home", confirm=None, env=env())
    with pytest.raises(cr.RunRefused, match="no open change"):
        cr.abandon(dep.data, "home", confirm="home", env=env())
    e = env(executor=Fake(verify_ok=False))
    go(dep, want(cur), e)                                                    # stopped at read-back: record written
    with pytest.raises(cr.RunRefused, match="switch-over is past"):
        cr.abandon(dep.data, "home", confirm="home", env=e)


def test_a_killed_abandon_can_be_finished(dep):
    cur = record(dep)
    e = env(executor=Fake(fail=("move-media",)))
    go(dep, want(cur), e)

    class Dies(Fake):
        def undo(self, step):
            if step["name"] == "move-index":
                raise RuntimeError("died")
            return super().undo(step)
    with pytest.raises(RuntimeError):
        cr.abandon(dep.data, "home", confirm="home", env=env(executor=Dies()))
    assert jn.open_move(dep.data).abandoning
    with pytest.raises(cr.RunRefused, match="being undone"):
        go_args = cr.build_sheet("home", cur, want(cur), e)
        cr.run(dep.data, "home", want(cur), digest=go_args["digest"], card=go_args["card"], yes=True, confirm="home", env=e)
    assert cr.abandon(dep.data, "home", confirm="home", env=e)["status"] == "abandoned"


# ---- Q22: a hosted tenant, as it is ----

CHECK = {"project": "tenant-example", "services": [
    {"name": n, "platform": "cloud-run", "protected": False} for n in
    ("custodian-session", "mnem-toolbox", "autoapprover", "intake", "custodian-signer", "chain-relay", "mnem-media-server")]
    + [{"name": "auth", "platform": "app-engine", "protected": False}, {"name": "console", "platform": "app-engine", "protected": False},
       {"name": "default", "platform": "app-engine", "protected": True}, {"name": "extra-thing", "platform": "cloud-run", "protected": False}]}


def test_a_tenant_is_described_as_preset_3_and_what_was_not_seen_is_said(tmp_path):
    t = cr.tenant_record(CHECK, "tenant-example")
    assert t["writes"] == "nothing" and t["record"]["preset"] == "3"
    assert set(t["observed"]) == {"custodian-session", "hand", "processor", "intake", "custodian-signer", "chain-relay",
                                  "media", "auth", "console"}
    assert {"chain", "object-store", "datastore", "index", "watcher", "ticker"} <= set(t["assumed"])
    assert t["unknown"] == ["default", "extra-thing"]                      # the live site's own service is listed, not dropped
    assert {"authenticator", "console_exposure"} <= set(t["assumed_declarations"])
    assert "NOT observed" in cr.render_tenant(t)
    assert not any(n in t["assumed"] for n in t["observed"])
    assert ac.validate({**t["record"], "declared": {**t["record"]["declared"], "key_backup": True}})["refusals"] == []


def test_a_tenant_check_that_sees_no_signer_does_not_claim_one():
    body = {"project": "p", "services": [s for s in CHECK["services"] if s["name"] not in ("custodian-signer", "chain-relay")]}
    t = cr.tenant_record(body, "t")
    assert t["record"]["services"]["custodian-signer"] == "off" and t["record"]["services"]["chain-relay"] == "off"
    assert "custodian-signer" not in t["assumed"]


def test_config_tenant_prints_and_writes_nothing(tmp_path, monkeypatch, capsys):
    from arann import tenant as tn
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    monkeypatch.setattr(tn, "check", lambda project, region=None, **k: CHECK)
    assert cli.main(["config", "tenant", "tenant-example"]) == 0
    out = capsys.readouterr().out
    assert "assumed from preset 3, not seen by the check" in out and "read-only" in out
    assert cli.main(["config", "tenant", "tenant-example", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["record"]["preset"] == "3"
    assert not list(tmp_path.rglob("config.json"))


# ---- the commands ----

def test_config_plan_of_a_move_prints_the_sheet_and_says_it_cannot_run_yet(dep, capsys):
    record(dep)
    assert cli.main(["config", "plan", "home", "--preset", "2"]) == 0
    out = capsys.readouterr().out
    assert "steps, in order" in out and "cannot be run yet" in out and "arann config run" not in out
    assert not list(jn.journals(dep.data))


def test_config_plan_for_a_first_record_still_points_to_apply(dep, capsys):
    assert cli.main(["config", "plan", "home", "--preset", "1"]) == 0
    assert "arann config apply home" in capsys.readouterr().out


def test_config_run_round_trip_through_the_command(dep, monkeypatch, capsys):
    record(dep)
    e = env()
    monkeypatch.setattr(cli, "_config_env", lambda m: e)
    assert cli.main(["config", "plan", "home", "--preset", "2", "--json"]) == 0
    sh = json.loads(capsys.readouterr().out)["sheet"]
    out_plan = cli.main(["config", "plan", "home", "--preset", "2"])
    assert out_plan == 0 and f"--digest {sh['digest']} --expect {sh['card']} --yes --confirm home" in capsys.readouterr().out
    base = ["config", "run", "home", "--preset", "2"]
    assert cli.main(base + ["--digest", sh["digest"], "--expect", sh["card"], "--confirm", "home"]) == 1        # no --yes
    assert "needs your yes" in capsys.readouterr().err and e.executor.log == []
    assert cli.main(base + ["--digest", sh["digest"], "--expect", sh["card"], "--yes"]) == 1          # not named
    assert "must name the archive" in capsys.readouterr().err and e.executor.log == []
    assert cli.main(base + ["--digest", sh["digest"], "--expect", sh["card"], "--yes", "--confirm", "home"]) == 0
    assert ac.read(dep.data)["preset"] == "2" and "done" in capsys.readouterr().out
    assert cli.main(base + ["--digest", sh["digest"], "--expect", sh["card"], "--yes", "--confirm", "home"]) == 1   # stale now
    assert "stale" in capsys.readouterr().err


def test_config_run_stops_with_the_way_on_and_the_way_back(dep, monkeypatch, capsys):
    record(dep)
    e = env(executor=Fake(fail=("move-media",)))
    monkeypatch.setattr(cli, "_config_env", lambda m: e)
    cli.main(["config", "plan", "home", "--preset", "2", "--json"])
    sh = json.loads(capsys.readouterr().out)["sheet"]
    base = ["config", "run", "home", "--preset", "2", "--digest", sh["digest"], "--expect", sh["card"], "--yes", "--confirm", "home"]
    assert cli.main(base) == 1
    assert "stopped at move-media" in capsys.readouterr().err
    assert cli.main(["config", "run", "home", "--abandon", "--confirm", "home"]) == 0
    assert "abandoned" in capsys.readouterr().out and ac.read(dep.data)["preset"] == "1"


def test_with_the_real_executor_a_move_is_refused_by_the_command(dep, capsys):
    record(dep)
    assert cli.main(["config", "run", "home", "--preset", "2", "--digest", "a", "--expect", "b", "--yes", "--confirm", "home"]) == 1
    assert "config:" in capsys.readouterr().err and ac.read(dep.data)["preset"] == "1"


# ---- the record is backed up with the data ----

def test_the_config_record_is_a_data_part_kept_while_any_part_runs_here(dep):
    from arann import backup as bk
    from arann import backupdrill as dr
    assert not [p for p in bk.data_parts(dep.data, None) if p.name == "data/config"]          # no record, no part
    record(dep)
    for local in (None, ["chain"], ["console"], []):
        assert [p.name for p in bk.data_parts(dep.data, local) if p.name == "data/config"] == ["data/config"]
    assert dr.restore_path("data/config/config.json", dep.data, dep.data / "vault") == dep.data / "config.json"


def test_a_vanished_config_record_is_named_as_gone_from_the_last_backup(dep):
    from arann import backup as bk
    record(dep)
    last = {"data": {"parts": ["data/config"]}}
    assert bk.data_gone(dep.data, ["chain"], last) == [] and ac.path(dep.data).exists()
    ac.path(dep.data).unlink()
    assert bk.data_gone(dep.data, ["chain"], last) == [("data/config", "where each service runs (the config record)")]
    assert bk.data_gone(dep.data, None, last) == [("data/config", "where each service runs (the config record)")]


# ---- the harnesses' own safety ----

def test_a_harness_refuses_a_dirty_tree_and_puts_files_back(tmp_path):
    import subprocess

    import mutlib
    root = tmp_path / "r"
    (root / "arann").mkdir(parents=True)
    f = root / "arann" / "x.py"
    f.write_text("a = 1\n")
    for c in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x"]):
        subprocess.run(["git", *c], cwd=root, check=True)
    mutlib.require_clean(root)                                           # clean: fine
    mutlib.remember(f)
    f.write_text("a = 2  # a mutant\n")
    mutlib.restore_all()
    assert f.read_text() == "a = 1\n"
    f.write_text("a = 3\n")
    with pytest.raises(SystemExit, match="REFUSED"):
        mutlib.require_clean(root)


def test_the_journal_lock_is_really_exclusive(dep):
    import fcntl
    with jn._locked(dep.data):
        fd = os.open(jn.moves_dir(dep.data) / ".lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

"""A4b: the console-hand key file (`hand_key`) and the gate on a person's folder (`FolderGate`), on their own (no chain).

The refusal rows against the real toolbox tool and its HTTP route are in arann's `tests/test_person_folder_gate.py`."""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from custodian_toolbox.org import approval as appr
from custodian_toolbox.org import hand_key, person_add as pa
from custodian_toolbox.org.folder_gate import FolderGate

DEP = "home"
PATH = "/parann/home/ana"
WHO = {"name": "Ana Lee", "email": "ana@example.org"}


def rid(path, owner):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"t:{path}:{owner}"))


def fingerprint(path=PATH, who=WHO):
    return pa.intent(DEP, who["name"], who["email"], path, DEP) + ".e-"


def approval(key, **over):
    t = datetime.now(timezone.utc)
    body = {"v": 1, "purpose": "person_add", "by": "console", "fresh_code": True, "deployment": DEP, "fingerprint": fingerprint(),
            "parts": ["person", "folder", "seat", "invite"], "actor": "console-user-1", "approval_id": uuid.uuid4().hex,
            "issued_at": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "expires_at": (t + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **over}
    return appr.sign(key, body)


def params(a, **over):
    return {"path": PATH, "person": dict(WHO), "approval": a,
            "request_uuid": rid(PATH, pa.owner_key(DEP, WHO["name"], WHO["email"])), **over}


@pytest.fixture
def gate(tmp_path):
    key = tmp_path / "hand" / "console-hand.key"
    hand_key.ensure(key)
    g = FolderGate(deployment=DEP, key_file=str(key), ledger_path=str(tmp_path / "state" / "person-approvals.json"),
                   request_uuid_for=rid)
    g.key = hand_key.read(key)
    return g


# ---- the key file ------------------------------------------------------------------------------------------------------------

def test_the_hand_makes_its_key_private_random_and_keeps_it_on_restart(tmp_path):
    p = tmp_path / "hand" / "console-hand.key"
    k1 = hand_key.ensure(p)
    assert (p.stat().st_mode & 0o777) == 0o600 and (p.parent.stat().st_mode & 0o777) == 0o700
    assert len(k1) == 64 and bytes.fromhex(k1.decode())                                    # 256 bits of hex
    assert hand_key.ensure(p) == k1                                                        # never changed by a restart
    assert hand_key.ensure(tmp_path / "other" / "console-hand.key") != k1                 # random per file


def test_a_key_written_in_a_race_never_replaces_one_that_appeared_first(tmp_path):
    """`ensure` and `provision_copy` look first, but two starts can race: the write itself refuses an existing name."""
    p = tmp_path / "hand" / "console-hand.key"
    first = hand_key.ensure(p)
    assert hand_key._write_new(p, "ff" * 32) is False
    assert hand_key.read(p) == first and not [f for f in p.parent.iterdir() if f.name != p.name]   # nothing left behind


def test_the_key_is_not_derived_from_a_bearer_token_or_anything_else(tmp_path):
    import hashlib
    token = "ab" * 32
    k = hand_key.ensure(tmp_path / "hand" / "k")
    assert k != token.encode() and k.decode() != hashlib.sha256(token.encode()).hexdigest()


@pytest.mark.parametrize("fault,match", [("mode", "readable by others"), ("folder", "open to others"), ("damaged", "damaged"),
                                         ("symlink", "not a plain file"), ("missing", "cannot be read")])
def test_a_key_that_is_unsafe_or_wrong_is_refused_and_says_where_not_what(tmp_path, fault, match):
    p = tmp_path / "hand" / "console-hand.key"
    secret = hand_key.ensure(p).decode()
    if fault == "mode":
        os.chmod(p, 0o640)
    elif fault == "folder":
        os.chmod(p.parent, 0o755)
    elif fault == "damaged":
        p.write_text("not hex")
    elif fault == "symlink":
        real = tmp_path / "hand" / "real"
        p.rename(real)
        p.symlink_to(real)
    else:
        p.unlink()
    with pytest.raises(hand_key.HandKeyError, match=match) as e:
        hand_key.read(p)
    assert secret not in str(e.value) and secret[:16] not in str(e.value)


def test_provisioning_a_copy_never_overwrites_a_different_key_and_prints_nothing(tmp_path, capsys):
    src, dest = tmp_path / "hand" / "k", tmp_path / "console" / "k"
    hand_key.ensure(src)
    hand_key.provision_copy(src, dest)
    assert hand_key.read(dest) == hand_key.read(src) and (dest.stat().st_mode & 0o777) == 0o600
    assert (dest.parent.stat().st_mode & 0o777) == 0o700
    hand_key.provision_copy(src, dest)                                                     # the same key again: a no-op
    other = tmp_path / "console2" / "k"
    hand_key.ensure(other)
    with pytest.raises(hand_key.HandKeyError, match="different key"):
        hand_key.provision_copy(src, other)
    out = capsys.readouterr()
    assert out.out == "" and out.err == "" and hand_key.read(other) != hand_key.read(src)


# ---- which paths are a person's folder -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,person", [("/parann/home/ana", True), ("/parann/home/ana/research", True), ("parann/home/ana", True),
                                         ("//Parann//HOME//ana", True), (" /parann/home/ana ", True),
                                         ("/parann/home", False), ("/parann", False), ("/kilai/home/ana", False),
                                         ("/apps", False), ("/system/services", False), ("/parann/other/ana", False),
                                         ("/acme/eng/team", False), ("", False), (None, False), (5, False)])
def test_which_paths_are_a_persons_folder(gate, path, person):
    assert gate.is_person_folder(path) is person


# ---- the gate --------------------------------------------------------------------------------------------------------------------

def test_a_good_approval_makes_the_folder_once_and_is_spent(gate):
    a = approval(gate.key)
    calls = []
    out = gate.make(params(a), lambda: calls.append(1) or {"status": "done"})
    assert out == {"status": "done"} and calls == [1]
    assert appr.ApprovalLedger(gate.ledger_path)[a["approval_id"]]["state"] == "spent"
    with pytest.raises(appr.ApprovalRefused, match="already used"):
        gate.make(params(a), lambda: calls.append(2) or {"status": "done"})
    assert calls == [1]


def test_a_make_that_fails_leaves_the_approval_begun_and_a_retry_may_use_it(gate):
    a = approval(gate.key)
    assert gate.make(params(a), lambda: {"status": "failed"})["status"] == "failed"
    assert appr.ApprovalLedger(gate.ledger_path)[a["approval_id"]]["state"] == "begun"
    assert gate.make(params(a), lambda: {"status": "done"})["status"] == "done"
    assert appr.ApprovalLedger(gate.ledger_path)[a["approval_id"]]["state"] == "spent"


def test_a_make_that_raises_leaves_it_begun_and_raises(gate):
    a = approval(gate.key)

    def boom():
        raise RuntimeError("chain down")
    with pytest.raises(RuntimeError):
        gate.make(params(a), boom)
    assert appr.ApprovalLedger(gate.ledger_path)[a["approval_id"]]["state"] == "begun"


def test_an_approval_for_another_folder_or_person_is_refused(gate):
    a = approval(gate.key)
    calls = []
    for p in (params(a, path="/parann/home/bo", request_uuid=rid("/parann/home/bo", pa.owner_key(DEP, "Ana Lee", "ana@example.org"))),
              params(a, person={"name": "Bo Ray", "email": "bo@example.org"}),
              params(a, person={**WHO, "email": "other@example.org"}),
              params(a, person={**WHO, "expires_at": "2099-01-01T00:00:00Z"})):
        with pytest.raises(appr.ApprovalRefused, match="not given for this folder and this person"):
            gate.make(p, lambda: calls.append(1))
    assert calls == [] and dict(appr.ApprovalLedger(gate.ledger_path)) == {}


def test_a_request_uuid_that_is_not_this_persons_is_refused_and_either_owner_key_is_accepted(gate):
    a = approval(gate.key)
    with pytest.raises(appr.ApprovalRefused, match="not this person's"):
        gate.make(params(a, request_uuid=rid(PATH, "someone-else")), lambda: {"status": "done"})
    old = rid(PATH, pa.legacy_owner_key(DEP, WHO["name"], WHO["email"]))
    assert gate.make(params(a, request_uuid=old), lambda: {"status": "done"})["status"] == "done"


@pytest.mark.parametrize("person", [None, "Ana", {}, {"name": " "}, {"name": 5}, {"name": "Ana", "email": 5},
                                    {"name": "Ana", "expires_at": 5}])
def test_a_call_that_does_not_say_who_the_folder_is_for_is_refused(gate, person):
    with pytest.raises(appr.ApprovalRefused, match="say who it is for"):
        gate.make({**params(approval(gate.key)), "person": person}, lambda: {"status": "done"})


def test_two_callers_at_once_with_one_approval_make_it_once(gate):
    """Verify, make and spend run under one lock: the second waits, then finds it spent (or begun and retried only after a
    failure). Never two makes of one approval."""
    a = approval(gate.key)
    made, results = [], []

    def slow():
        made.append(1)
        time.sleep(0.3)
        return {"status": "done"}

    def go():
        try:
            results.append(gate.make(params(a), slow)["status"])
        except appr.ApprovalRefused as e:
            results.append(str(e))
    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert made == [1] and results.count("done") == 1
    assert sum("already used" in r for r in results) == 3


def test_the_lock_is_a_private_file(gate):
    gate.make(params(approval(gate.key)), lambda: {"status": "done"})
    lock = gate.ledger_path.with_name(gate.ledger_path.name + ".lock")
    assert (lock.stat().st_mode & 0o777) == 0o600

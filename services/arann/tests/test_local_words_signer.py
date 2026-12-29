"""`arann sign <dep>` (the operator, 2026-12-03: "arann local should support both words and browser wallet"): the 12
words, typed at a hidden prompt in a terminal, answer the toolbox's signing jobs as the wallet page does. Its
signatures must pass the toolbox's own checks; another archive's words sign nothing; each job waits for a yes."""
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from substrateinterface import Keypair

from arann import cli
from arann import toolbox as tb

PHRASE = "legal winner thank year wave sausage worth useful legal winner thank yellow"
KP = Keypair.create_from_mnemonic(PHRASE, ss58_format=42)


@pytest.mark.parametrize("kind, size", [("raw", 40), ("payload", 40), ("payload", 400)])
def test_its_signatures_pass_the_toolboxs_checks(kind, size):
    data = bytes(range(256)) * 2
    data = data[:size]
    sig = bytes.fromhex(cli._sign_job({"kind": kind, "data": "0x" + data.hex()}, KP)[2:])
    ok = tb.verify_raw(KP.ss58_address, data, sig) if kind == "raw" else tb.verify_payload(KP.ss58_address, data, sig)
    assert ok


def test_a_job_shows_its_bytes_for_either_kind():
    job = tb.Job(id="j", run="r", address="5A", role="custodian", kind="payload", data="0xab", payload={"m": 1},
                 what="x")
    assert job.public()["data"] == "0xab" and job.public()["payload"] == {"m": 1}


def test_another_archives_words_sign_nothing(tmp_path, monkeypatch):
    from arann import chain as ch
    from arann import found as fnd
    other = "letter advice cage absurd amount doctor acoustic avoid letter advice cage above"
    from arann.keys import derive
    monkeypatch.setattr(fnd.Places, "record", lambda self: {"sudo_addr": derive(PHRASE).sudo_address,
                                                            "custodian_addr": "5Cust"})
    monkeypatch.setattr(ch, "info", lambda url: SimpleNamespace(sudo=derive(PHRASE).sudo_address))
    m = SimpleNamespace(data=tmp_path, deployment="home", exports={})
    with pytest.raises(SystemExit, match="not this archive's"):
        cli._signers_from_words(m, other)


def test_the_terminal_loop_signs_on_yes_releases_strangers_and_refuses_on_no(tmp_path, monkeypatch):
    sudo = Keypair.create_from_uri("//SudoStandIn", ss58_format=42)
    jobs = [{"id": "j1", "address": KP.ss58_address, "kind": "raw", "data": "0x01", "what": "file the whoami"},
            {"id": "j2", "address": "5Stranger", "kind": "raw", "data": "0x02", "what": "x"},
            {"id": "j3", "address": sudo.ss58_address, "kind": "raw", "data": "0x03", "what": "fund the joiner"}]
    sent = []

    def call(m, method, path, body=None, timeout=30.0):
        if path == "/signing/take":
            if not jobs:
                raise KeyboardInterrupt
            return 200, jobs.pop(0)
        sent.append((path, body))
        return 200, {"ok": True}
    monkeypatch.setattr(cli, "_toolbox_call", call)
    monkeypatch.setattr(cli, "open_manifest", lambda dep: SimpleNamespace(deployment=dep, data=tmp_path))
    monkeypatch.setattr(cli, "_signers_from_words", lambda m, p: {KP.ss58_address: ("custodian", KP),
                                                                  sudo.ss58_address: ("sudo", sudo)})
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True, read=lambda: ""))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: PHRASE)
    answers = iter(["y", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.main(["sign", "home"]) == 0
    (p1, b1), (p2, b2), (p3, b3) = sent
    assert p1 == "/signing/j1" and KP.verify(b"\x01", bytes.fromhex(b1["signature"][2:]))
    assert p2 == "/signing/j2" and b2 == {"release": True}
    assert p3 == "/signing/j3" and b3["refused"] and b3["by"] == sudo.ss58_address


def test_a_message_is_signed_wrapped_as_a_wallet_signs_it():
    sig = bytes.fromhex(cli._sign_job({"kind": "raw", "data": "0x0102"}, KP)[2:])
    import sr25519
    from substrateinterface.utils.ss58 import ss58_decode
    assert sr25519.verify(sig, b"<Bytes>\x01\x02</Bytes>", bytes.fromhex(ss58_decode(KP.ss58_address)))


def run_loop(monkeypatch, jobs, answers, signers):
    sent, asked = [], []

    def call(m, method, path, body=None, timeout=30.0):
        if path == "/signing/take":
            if not jobs:
                raise KeyboardInterrupt
            return 200, jobs.pop(0)
        if method == "GET":
            return 200, {"tool": "admit"}
        sent.append((path, body))
        return 200, {"ok": True}
    monkeypatch.setattr(cli, "_toolbox_call", call)
    monkeypatch.setattr(cli, "open_manifest", lambda dep: SimpleNamespace(deployment=dep, data=Path("/nonexistent/arann-test")))  # no console here: the archive toolbox
    monkeypatch.setattr(cli, "_signers_from_words", lambda m, p: signers)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True, read=lambda: ""))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: PHRASE)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or next(it))
    assert cli.main(["sign", "home"]) == 0
    return sent, asked


def test_all_covers_one_acts_custodian_signatures_never_sudo_never_the_next_act(monkeypatch):
    sudo = Keypair.create_from_uri("//SudoStandIn", ss58_format=42)
    signers = {KP.ss58_address: ("custodian", KP), sudo.ss58_address: ("sudo", sudo)}
    jobs = [{"id": "a", "run": "r1", "address": KP.ss58_address, "kind": "raw", "data": "0x01"},
            {"id": "b", "run": "r1", "address": KP.ss58_address, "kind": "raw", "data": "0x02"},
            {"id": "c", "run": "r1", "address": sudo.ss58_address, "kind": "raw", "data": "0x03"},
            {"id": "d", "run": "r2", "address": KP.ss58_address, "kind": "raw", "data": "0x04"}]
    sent, asked = run_loop(monkeypatch, jobs, ["a", "y", "n"], signers)
    assert len(asked) == 3                                   # a: asked; b: covered; c (sudo): asked; d (next act): asked
    assert "[a]ll" not in asked[1]                           # sudo is never offered "all"
    assert [p for p, b in sent if "signature" in b] == ["/signing/a", "/signing/b", "/signing/c"]
    assert sent[-1][0] == "/signing/d" and sent[-1][1]["refused"]


def test_all_is_never_an_answer_for_a_key_that_is_also_sudo(monkeypatch):
    """A one-key archive's custodian signs as sudo too: every signature is asked for, and "a" is not a yes."""
    from arann.keys import BOTH
    jobs = [{"id": i, "run": "r1", "address": KP.ss58_address, "kind": "raw", "data": "0x01"} for i in "ab"]
    sent, asked = run_loop(monkeypatch, jobs, ["a", "y"], {KP.ss58_address: (BOTH, KP)})
    assert len(asked) == 2 and not any("[a]ll" in str(q) for q in asked)
    assert ["signature" in body for _, body in sent] == [False, True]

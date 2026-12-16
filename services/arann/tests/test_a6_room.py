"""A6: the Reading Room joins the person's own archive. arann writes the local join (Packet 2) into the
archive's vault seat (`arann room`, run last by `begin`), and `arann status --json` is the one record the
room's Services view reads."""
import json

import pytest

from arann import cli, found

ADDR = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def _founded(tmp_path, monkeypatch, *, seat=True, capsys=None):
    """A founded archive's record and (optionally) its vault seat, written the way `write_vaults` does."""
    from content import operator_vault as ov
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    if capsys is not None:
        capsys.readouterr()                     # init's own output
    data = tmp_path / "home" / "arann"
    vault = tmp_path / "vault"
    vault.mkdir(mode=0o700)
    ident = None
    if seat:
        ident = ov.init_identity(str(vault), "home", label="custodian", ss58=ADDR, enc_public_hex="ab" * 32,
                                 profile={"role": "custodian"})
    found.Places(data).save({
        "deployment": "home", "genesis": "0x" + "ab" * 32, "rpc": "ws://127.0.0.1:9944",
        "custodian_addr": ADDR, "vault_identity": ident, "operator_vault": str(vault) if seat else None,
        "books": {"custodian": {"inv_cid": 5, "inv_book_uuid": "11111111-1111-4111-8111-111111111111",
                                "req_cid": 6, "req_book_uuid": "22222222-2222-4222-8222-222222222222"}}})
    return data, vault, ident


def test_room_writes_the_local_packet2_into_the_seat(tmp_path, monkeypatch, capsys):
    from content import operator_vault as ov
    data, vault, ident = _founded(tmp_path, monkeypatch, capsys=capsys)
    assert cli.main(["room", "home"]) == 0
    pk = ov.read_state(str(vault), "home", ident, "join-response.json")
    assert pk["rpc"] == "ws://127.0.0.1:9944"
    assert pk["content_index"] == "http://127.0.0.1:8067"      # the manifest's own index port
    assert pk["media"] == "http://127.0.0.1:8066"
    assert pk["genesis"] == "0x" + "ab" * 32 and pk["deployment"] == "home"
    assert pk["status"] == "accepted" and pk["principal_channel"] == 5
    assert pk["target"] == "local"
    # no relay: the room's chain door is then the node itself, signed with the seat's own key
    assert "relay_url" not in pk and "relay_token" not in pk
    # no key material of any kind in the public packet
    assert not {"keyring", "sr25519_mnemonic", "enc_private_hex"} & set(pk)
    dep = ov.read_deployment(str(vault), "home")
    assert dep["index"] == "http://127.0.0.1:8067" and dep["media"] == "http://127.0.0.1:8066"
    assert "Add from vault" in capsys.readouterr().out


def test_room_is_safe_to_run_again(tmp_path, monkeypatch):
    from content import operator_vault as ov
    data, vault, ident = _founded(tmp_path, monkeypatch)
    assert cli.main(["room", "home"]) == 0
    first = ov.read_state(str(vault), "home", ident, "join-response.json")
    assert cli.main(["room", "home"]) == 0
    assert ov.read_state(str(vault), "home", ident, "join-response.json") == first


def test_room_follows_the_manifests_ports(tmp_path, monkeypatch):
    from content import operator_vault as ov
    data, vault, ident = _founded(tmp_path, monkeypatch)
    y = data / "arann.yaml"
    y.write_text(y.read_text().replace("{port:8067}", "9067"))   # the index's port, everywhere it is named
    assert cli.main(["room", "home"]) == 0
    assert ov.read_state(str(vault), "home", ident, "join-response.json")["content_index"] == "http://127.0.0.1:9067"


def test_room_refuses_before_founding_and_before_the_seat(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    assert cli.main(["room", "home"]) == 1
    assert "not founded yet" in capsys.readouterr().err
    _founded(tmp_path / "b", monkeypatch, seat=False)
    assert cli.main(["room", "home"]) == 1
    assert "vault seat is not written yet" in capsys.readouterr().err


def test_begin_writes_the_room_join_last(tmp_path, monkeypatch):
    """A founded, recovered archive: `begin --existing` runs fetch, up and then the room step."""
    from arann.keys import derive
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    home = tmp_path / "home" / "arann"
    (home / "chain").mkdir(parents=True)
    (home / "chain" / "spec.raw.json").write_text("{}")
    (home / "chain" / "keys.public.json").write_text(json.dumps(
        {"name": "home", "sudo": derive("bottom drive obey lake curtain smoke basket hold race lonely fit walk")
         .sudo_address}))
    (home / "founding.json").write_text(json.dumps({"deployment": "home", "recovery": {"ok": True}}))
    monkeypatch.setattr(found, "seat_complete", lambda data: True)
    order = []
    monkeypatch.setattr(cli, "cmd_fetch", lambda a: order.append("fetch") or 0)
    monkeypatch.setattr(cli, "cmd_up", lambda a: order.append("up") or 0)
    monkeypatch.setattr(cli, "cmd_room", lambda a: order.append("room") or 0)
    words = tmp_path / "words"
    words.write_text("bottom drive obey lake curtain smoke basket hold race lonely fit walk")
    words.chmod(0o600)
    assert cli.main(["begin", "home", "--phrase-file", str(words)]) == 0
    assert order == ["fetch", "up", "room"]


def test_a_room_step_that_cannot_write_never_stops_begin(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    monkeypatch.setattr(cli, "cmd_room", lambda a: 1)
    a = type("A", (), {"deployment": "home"})()
    assert cli._room_step(a) == 0
    assert "arann room home" in capsys.readouterr().err


def test_status_json_is_one_record(tmp_path, monkeypatch, capsys):
    from arann import controller
    data, vault, ident = _founded(tmp_path, monkeypatch, capsys=capsys)
    rows = [controller.Row(name="chain", where="local", running=True, healthy=True),
            controller.Row(name="index", where="local", running=True, healthy=False),
            controller.Row(name="media", where="local", running=False, healthy=False)]
    monkeypatch.setattr(controller, "status", lambda m, b: rows)
    (data / "chain").mkdir(exist_ok=True)
    (data / "chain" / "genesis-hash").write_text("0x" + "cd" * 32 + "\n")
    assert cli.main(["status", "home", "--json"]) == 3              # not everything is up
    rec = json.loads(capsys.readouterr().out)
    assert rec["deployment"] == "home" and rec["founded"] is True and rec["up"] is False
    assert [(s["name"], s["state"]) for s in rec["services"]] == [
        ("chain", "up"), ("index", "starting/unhealthy"), ("media", "down")]
    assert dict((s["name"], s["ports"]) for s in rec["services"])["index"] == [8067]
    assert rec["genesis"] == "0x" + "cd" * 32


def test_status_without_json_is_unchanged(tmp_path, monkeypatch, capsys):
    from arann import controller
    _founded(tmp_path, monkeypatch, capsys=capsys)
    monkeypatch.setattr(controller, "status",
                        lambda m, b: [controller.Row(name="chain", where="local", running=True, healthy=True)])
    assert cli.main(["status", "home"]) == 0
    assert capsys.readouterr().out.split() == ["chain", "up"]

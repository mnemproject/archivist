"""How `live_app` builds the address lane from its settings: the block itself, cut from the file, with doubles for the chain."""
import json
import logging
import textwrap
import types

import pytest

import autoapprover.api as api
from autoapprover.execute import ADDRESS_INVITES_ON

SRC = open(api.__file__, encoding="utf-8").read()
BLOCK = textwrap.dedent(SRC[SRC.index("    from .execute import (address_invites_enabled, address_invites_setting,"):
                            SRC.index('    logging.getLogger("autoapprover").warning("machine listener rule: %s", _ml_why)')])
GOOD = json.dumps({"deployment_name": "home"})


def _wired(monkeypatch, tmp_path, deployment, switch=None):
    import custodian_toolbox.livestack as livestack
    import mnembook.cloud_chain as cloud_chain
    monkeypatch.setattr(livestack, "LiveStack", lambda *a, **k: object())
    monkeypatch.setattr(cloud_chain, "CloudChain", lambda *a, **k: object())
    env = {"INTAKE_URL": "http://x", "INTAKE_CUSTODIAN_TOKEN": "t", "AUTOAPPROVER_MACHINE_LISTENER_DEPLOYMENT": deployment,
           **({"AUTOAPPROVER_ADDRESS_INVITES": switch} if switch else {})}
    ns = {"__name__": "autoapprover.wire", "__package__": "autoapprover", "os": types.SimpleNamespace(environ=env),
          "_seat_json": json, "ToolContext": lambda **k: k, "stack": types.SimpleNamespace(mnembook=None), "signer": None,
          "configurator_addr": "5", "_sr25519_verify": None, "cursor_db_path": str(tmp_path / "c.db"), "logging": logging}
    exec(compile(BLOCK, "live_app", "exec"), ns)
    return ns


@pytest.mark.parametrize("deployment", ["{oops", "[]", "{}", '"x"', "7", "null", '{"deployment_name": ""}'])
def test_with_the_switches_off_a_bad_setting_builds_no_lane_and_is_said(monkeypatch, tmp_path, deployment):
    ns = _wired(monkeypatch, tmp_path, deployment)
    assert ns["address_invite_lane"] is None and ns["machine_listener_lane"] is None
    assert "not usable" in ns["_ai_why"]


@pytest.mark.parametrize("deployment", ["{oops", "[]", "{}", "null"])
def test_with_the_switch_on_a_bad_setting_still_stops_the_start(monkeypatch, tmp_path, deployment):
    with pytest.raises((ValueError, KeyError, AttributeError)):
        _wired(monkeypatch, tmp_path, deployment, ADDRESS_INVITES_ON)


@pytest.mark.parametrize("switch, lets_in", [(None, False), ("1", False), ("true", False), (ADDRESS_INVITES_ON, True)])
def test_only_the_exact_word_lets_anybody_in(monkeypatch, tmp_path, switch, lets_in):
    assert _wired(monkeypatch, tmp_path, GOOD, switch)["address_invite_lane"]._enabled is lets_in

"""ops/register-join.py — the joiner's set_principal_channel over the keyless relay must carry the
per-operator bearer token (the reqauth gap that 401'd real joiners: the old opaque transport path attached
NO token + used a stale `extrinsic_hex` field). The fix routes through RelayMnembook's token-carrying prepare
path. Offline: an injected factory records what the helper hands RelayMnembook — no live relay/node.
"""
import importlib.util
import os

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _load_register_join():
    path = os.path.join(_REPO, "ops", "register-join.py")
    spec = importlib.util.spec_from_file_location("register_join_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeRelay:
    """Captures the RelayMnembook constructor + set_principal_channel args (the token is what matters)."""
    last = {}

    def __init__(self, base_url, *, keypair=None, token=None):
        _FakeRelay.last = {"base_url": base_url, "keypair": keypair, "token": token, "spc": None}

    def set_principal_channel(self, *, channel_id, signer):
        _FakeRelay.last["spc"] = {"channel_id": channel_id, "signer": signer}


def test_relay_set_principal_channel_carries_the_bearer_token():
    rj = _load_register_join()
    signer = object()
    rm = rj.relay_set_principal_channel("https://relay.example", "mnemop.5Op.0.sig", signer, 12,
                                        factory=_FakeRelay)
    assert rm is not None
    cap = _FakeRelay.last
    assert cap["base_url"] == "https://relay.example"
    assert cap["token"] == "mnemop.5Op.0.sig"          # the bearer rides into RelayMnembook (the fix)
    assert cap["keypair"] is signer                     # the joiner's own key signs
    assert cap["spc"] == {"channel_id": 12, "signer": signer}


def test_relay_path_still_invoked_with_no_token_but_token_is_none():
    # backward-compat: a joiner with no relay_token still reaches the relay call (it will 401 live, and
    # register-join warns) — the helper does not silently swallow the missing token.
    rj = _load_register_join()
    signer = object()
    rj.relay_set_principal_channel("https://relay.example", None, signer, 7, factory=_FakeRelay)
    assert _FakeRelay.last["token"] is None
    assert _FakeRelay.last["spc"]["channel_id"] == 7

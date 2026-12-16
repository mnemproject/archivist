"""Gate B1 on D3: one sr25519 key has an ss58 spelling per prefix; an inbox policy compares chain addresses by KEY,
so an entry written in any spelling matches every spelling, and one key is one entry."""
import hashlib

import pytest

from physical.inbox_policy import allow_match, build_inbox_policy, decide, deny_match

KEY_OF = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
OTHER = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"


def _spell(address, prefix):
    from content.directory_machine import _ss58_parts
    body = bytes([prefix]) + _ss58_parts(address)[1]
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = alphabet[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


A42, A43, A0 = KEY_OF, _spell(KEY_OF, 43), _spell(KEY_OF, 0)


def _pol(**kw):
    kw.setdefault("mode", "open")
    return build_inbox_policy("person", OTHER, updated_by=OTHER, updated_at="2026-12-07", **kw)


@pytest.mark.parametrize("entry, sender", [(A42, A43), (A43, A42), (A0, A43)])
def test_deny_in_one_spelling_drops_another(entry, sender):
    for mode in ("open", "closed"):
        assert decide(_pol(mode=mode, deny=[entry]), sender).outcome == "drop"
    assert deny_match([entry], sender) == entry


def test_allow_in_one_spelling_lets_another_in():
    d = decide(_pol(mode="closed", allow=[A43], auto_deliver=True), A42)
    assert d.outcome == "deliver" and not d.needs_approval
    assert allow_match([A43], A42) == A43


def test_one_key_is_one_entry_and_cannot_be_on_both_lists():
    assert _pol(allow=[A42, A43, A0])["allow"] == [A42]
    with pytest.raises(ValueError, match="both"):
        _pol(allow=[A42], deny=[A43])


def test_another_key_does_not_match():
    assert decide(_pol(mode="closed", allow=[A43]), OTHER).outcome == "hold"

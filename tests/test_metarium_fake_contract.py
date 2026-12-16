"""The chain double's own contract: WHICH KEY SIGNED.

WHY THIS FILE EXISTS. `MetariumFake` stored the Keypair OBJECT as an extrinsic's signer, so every ACL
check compared an object against a set of ss58 addresses and no real keypair could ever match. That
survived the whole life of the file for one reason: EVERY suite in the estate signs with the string
`"op"` — one signer, one identity, nothing to tell apart — so the single dimension the double got
wrong was the one nothing asked about. It surfaced only when a write path needed two different people
anchoring to one book.

Nothing else in the tree would catch a revert of that line. A double asked "which key signed?" must
have that question pinned, or the next simplification of it gets the same silent, estate-wide wrong
answer. **Only the plain-string test survives a full revert** — which is exactly why the bug lived so long,
and is the actual point. Stated without a COUNT on purpose: this sentence has now gone stale twice,
the second time inside the very commit that corrected it, because the same commit added a test. A
number here is a statement about the file that the file keeps invalidating; the claim above stays true
as tests are added. Tests 2 and 4 fail in different ways, which is why both are here: one is refused
outright, the other is written and then invisible, and the second is worse.

No `substrateinterface` dependency: a three-line stand-in with an `ss58_address` is exactly what the
double is asked to understand.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

ALICE, BOB = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"


class _Key:
    """What the double is asked to understand: something carrying an address."""

    def __init__(self, address: str) -> None:
        self.ss58_address = address


def _chain(channel: int = 1, actants=()):
    c = MetariumFake()
    c.actants[channel] = set(actants)
    c.listeners[channel] = set()
    c.arikuris[channel] = set()
    c.locked_by[channel] = None
    return c


def _send(chain, fn, params, by):
    return chain.submit_extrinsic(chain.create_signed_extrinsic(chain.compose_call("M", fn, params), by))


def _kuri(tag: str) -> str:
    return "blake3://" + (tag * 32)[:64]


# ---- 1 · a keypair is its account -----------------------------------------------------------------


def test_a_SEATED_KEYPAIR_can_act_and_an_UNSEATED_one_cannot():
    """Both directions. Only checking the seated one would pass on a double that permits everything;
    only checking the unseated one would pass on the broken double, which refused everyone."""
    chain = _chain(actants=[ALICE])
    assert _send(chain, "arikuri_added", {"channel_id": 1, "kuri": _kuri("a")}, _Key(ALICE)).is_success
    r = _send(chain, "arikuri_added", {"channel_id": 1, "kuri": _kuri("b")}, _Key(BOB))
    assert not r.is_success and r.error_message == "CallForbidden"


# ---- 2 · two keys are TOLD APART ------------------------------------------------------------------


def test_TWO_DIFFERENT_KEYS_ARE_TOLD_APART():
    """THE ONE THAT FAILED BEFORE THE FIX, and the reason the fix exists: a suite that cannot express
    two people cannot test anything about attribution."""
    chain = _chain(actants=[ALICE, BOB])
    assert _send(chain, "channel_custodian_metadata_commit_thread_lock_requested",
                 {"channel_id": 1}, _Key(ALICE)).is_success

    held = _send(chain, "channel_custodian_metadata_commit_thread_lock_requested",
                 {"channel_id": 1}, _Key(BOB))
    assert not held.is_success and "AlreadyLocked" in held.error_message, \
        "the double could not tell the lock holder from anyone else"

    to = _kuri("c")
    chain.arikuris[1].add(to)
    stolen = _send(chain, "channel_custodian_metadata_updated",
                   {"channel_id": 1, "from_kuri": "", "to_kuri": to, "commit_kuri": _kuri("d")},
                   _Key(BOB))
    assert not stolen.is_success and "NotLockedByNode" in stolen.error_message

    assert _send(chain, "channel_custodian_metadata_updated",
                 {"channel_id": 1, "from_kuri": "", "to_kuri": to, "commit_kuri": _kuri("d")},
                 _Key(ALICE)).is_success
    # UNPACKED, not indexed from the end: `[-1][-1]` is correct today and would silently follow a
    # fifth tuple element if the record ever grew one.
    _from, _to, _commit, signer = chain.cas_history[1][-1]
    assert signer == ALICE, \
        "the commit was recorded under something other than the ADDRESS that signed it"


# ---- 3 · the compatibility claim, pinned ----------------------------------------------------------


def test_a_PLAIN_STRING_SIGNER_STILL_WORKS():
    """Every existing suite signs with a bare string. The fix rests on `str` having no `ss58_address`,
    which is prose in a commit message until something asserts it."""
    chain = _chain(actants=["op"])
    assert _send(chain, "arikuri_added", {"channel_id": 1, "kuri": _kuri("e")}, "op").is_success


# ---- 4 · the signer as a KEY, not just as a comparison --------------------------------------------


def test_A_KEYPAIRS_PRINCIPAL_CHANNEL_IS_READABLE_BY_ITS_ADDRESS():
    """The second thing that failed before the fix, and it is a different failure from the first:
    `set_principal_channel` stores state UNDER the signer, and `PrincipalChannelOf` reads it back by
    address string. Keyed on an object, the write and the read could never meet — the mapping was
    written and then invisible, which is worse than refused."""
    chain = _chain()
    assert _send(chain, "set_principal_channel", {"channel_id": 1}, _Key(ALICE)).is_success
    assert chain.query("Metarium", "PrincipalChannelOf", [ALICE]).value == 1


# ---- 5 · BOTH DOORS -------------------------------------------------------------------------------


def test_the_SIGNED_EXTRINSIC_ITSELF_CARRIES_AN_ACCOUNT_NOT_AN_OBJECT():
    """THE CONSTRUCTOR DOOR, pinned separately — and it needs to be.

    Normalising at dispatch rescues every ACL check, so reverting `create_signed_extrinsic` alone
    leaves every other test in this file green while `ext["by"]` quietly carries an object again. That
    matters to anything inspecting an extrinsic BEFORE it is submitted: an audit assertion, an overlap
    detector, a relay forwarding `by` as an address. A door a future edit can reopen with the gate
    still green is not closed."""
    chain = MetariumFake()
    ext = chain.create_signed_extrinsic(chain.compose_call("M", "arikuri_added", {}), _Key(ALICE))
    assert isinstance(ext["by"], str) and ext["by"] == ALICE


def test_a_HAND_BUILT_EXTRINSIC_IS_NORMALISED_AT_DISPATCH_TOO():
    """THE DISPATCH DOOR, on the realistic path. `RelayOverFake.post` builds its extrinsic dict by
    hand and never passes through the constructor, so a rule applied at one door only leaves the other
    comparing raw values."""
    chain = _chain(actants=[ALICE])
    r = chain.submit_extrinsic({"call": {"fn": "arikuri_added",
                                         "params": {"channel_id": 1, "kuri": _kuri("g")}},
                                "by": _Key(ALICE)})
    assert r.is_success


# ---- 6 · a null signer is not a custodian ---------------------------------------------------------


def test_A_NULL_SIGNER_DOES_NOT_MATCH_AN_UNFILLED_CONFIGURATOR_SLOT():
    """A narrower guarantee than "unsigned extrinsics are rejected", and the name now says so.

    THE DOUBLE DOES NOT VERIFY ORIGINS AT ALL — the real pallet rejects an unsigned extrinsic at
    `ensure_signed`, before any ACL comparison, and nothing here models that. What this pins is the
    string comparison. The CUSTODIAN slot here is filled (`channel_added` is signed by a real key);
    the slot left unfilled — and the one a null signer would have matched — is the CONFIGURATOR, which
    is why the name says so. `signer not in (custodian, configurator)` is FALSE when the signer and
    the configurator are both `None`,
    so a null-signed extrinsic published channel policy. `MnembookClient._submit` raises on a null
    signer, so production never reached it; a double should not be the one place it is reachable."""
    chain = _chain()
    assert _send(chain, "channel_added", {}, _Key(ALICE)).is_success
    cid = chain._cid  # noqa: SLF001
    chain.arikuris.setdefault(cid, set()).add(_kuri("f"))
    r = chain.submit_extrinsic({"call": {"fn": "channel_functional_metadata_updated",
                                         "params": {"channel_id": cid, "kuri": _kuri("f")}},
                                "by": None})
    assert not r.is_success, "an UNSIGNED extrinsic published channel policy"


# ---- 7 · the same rule on the other side of the call ----------------------------------------------


def test_a_KEYPAIR_SEATED_AS_AN_ACTANT_CAN_ACTUALLY_ACT():
    """The signer was normalised; the account-valued PARAMS were not — so seating a key object stored
    something no signer could ever match. The same bug one door over, and a nastier symptom: not a
    refusal but a bare `TypeError` out of a `sorted()` in an unrelated storage read."""
    chain = _chain()
    assert _send(chain, "node_added_to_channel_actant_set",
                 {"channel_id": 1, "actant_node": _Key(ALICE)}, _Key(ALICE)).is_success
    assert _send(chain, "arikuri_added", {"channel_id": 1, "kuri": _kuri("h")},
                 _Key(ALICE)).is_success, "a seated key could not act on the channel it was seated on"
    assert chain.actants[1] == {ALICE}, f"the seat stored {chain.actants[1]!r}, not an address"


def test_a_KEYPAIR_NAMED_AS_CONFIGURATOR_CAN_PUBLISH_POLICY():
    """The THIRD account-valued door, missed by the first two passes at this bug.

    `configurator` is an AccountId like `actant_node` and `listener`, and more exposed than either —
    `stack.py` and `app_setup.py` pass it through from a caller, `ops/app.py` passes `args.custodian`.
    Left raw, a key object stored here made the named configurator unable to publish policy under its
    object OR under its correct address string: the original bug verbatim, in the slot its fix left
    out."""
    chain = MetariumFake()
    assert _send(chain, "channel_added", {"configurator": _Key(BOB)}, _Key(ALICE)).is_success
    cid = chain._cid  # noqa: SLF001
    chain.arikuris.setdefault(cid, set()).add(_kuri("i"))

    assert chain.configurator[cid] == BOB, f"the slot stored {chain.configurator[cid]!r}"
    assert _send(chain, "channel_functional_metadata_updated",
                 {"channel_id": cid, "kuri": _kuri("i")}, _Key(BOB)).is_success, \
        "the named configurator could not publish policy on its own channel"


def test_A_CHANNEL_SEATED_ONLY_WITH_LISTENERS_STILL_EXISTS():
    """Existence, not membership: the pallet numbers channels 1..TotalChannels and never deletes one. The double
    once keyed existence on an `actants` entry, so a channel holding only listeners read as None and a revocation
    never saw that seat (custodian-toolbox test_revocation: a partial revoke reported `done`)."""
    chain = MetariumFake()
    chain.listeners.setdefault(2, set()).add(ALICE)               # listener-only, never given an actants entry
    chain._cid = 2                                                 # TotalChannels = 2
    got = chain.query("Metarium", "Channels", [2]).value
    assert got is not None and got["listeners"] == [ALICE] and got["actants"] == []
    assert chain.query("Metarium", "Channels", [3]).value is None  # past TotalChannels: unknown, as the pallet says
    assert chain.query("Metarium", "Channels", [0]).value is None

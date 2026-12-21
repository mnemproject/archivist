"""`ops/seal-content-key.py --principal-of`: the HUMAN seal path trusts what the key deliverer trusts, no more.

The CLI runs `custodian_toolbox.seat_record.seat_verdict` exactly as `KeyDeliverer._recipient` does, so a delivery the
deliverer HOLDS (and queues for a human) is refused here too, never sealed. Over the deliverer's own fixtures
(test_live_deliverers: a REAL Databook principal book, the custodian's ch1 seat, the ACL the seating check reads),
with the review's two attacks reproduced: the address's pointer aimed at another book, and a forged principal leaf
that walks before the legitimate one. Every key is a random throwaway.
"""
import importlib.util
import json
import os
import pathlib

import pytest

import test_live_deliverers as live
from test_live_deliverers import CH1, CUSTODIAN, KEY, NOW, OPERATOR, SEAT_REGISTRY, _Stack, _principal, _verify

_REPO = pathlib.Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("seal_content_key_principal_of", _REPO / "ops" / "seal-content-key.py")
sck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sck)


def _pq_principal(seed: bytes) -> dict:
    """A principal (the deliverer fixtures' fake proof) whose enc_key and ONE PQ-seed entry come from `seed`."""
    from content.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    ident = derive_pq_identity(seed)
    p = _principal(ident.x25519_public.hex())
    p["enc_keys"] = [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                      "derivation": ENC_DERIVATION_PQ_SEED}]
    return p


VICTIM, THIEF = bytes(range(11, 43)), bytes(range(12, 44))
#: a forged principal leaf that a Databook walk yields BEFORE the fixed-path one (folders first, then sorted)
FORGED = "/principals/0.yobj"


def _world(tmp_path, principal=None):
    stack = _Stack(tmp_path)
    pointer = stack.mnembook.principal_channel_of             # the custodian's own principal channel is ch1
    stack.mnembook.principal_channel_of = lambda a: CH1 if a == CUSTODIAN else pointer(a)
    if principal is not False:
        stack.seed_principal(principal or _pq_principal(VICTIM))
    return stack


def _seal(stack, monkeypatch, capsys, *extra, seat_channel=CH1):
    monkeypatch.setattr(sck, "_stack_from_env", lambda: stack)
    monkeypatch.setattr(sck, "_sr25519_verify", _verify)
    if seat_channel is not None:                             # a typed ch1 alone, no inventory channel set
        monkeypatch.delenv("MNEM_INVENTORY_CHANNEL", raising=False)
    seat = ["--seat-channel", str(seat_channel)] if seat_channel is not None else []
    rc = sck.main(["--book-uuid", "b", "--channel", "7", "--principal-of", OPERATOR, *seat,
                   "--key-file", os.urandom(32).hex(), *extra])
    out = capsys.readouterr()
    return rc, (json.loads(out.out) if rc == 0 else None), out.err


def _opens_with(entry, seed) -> bool:
    from content.keygrants import unwrap_keyring_entry
    from mnem_core.pq_seed import bundle_from_pq_seed
    try:
        unwrap_keyring_entry(entry, bundle_from_pq_seed(seed))
        return True
    except Exception:  # noqa: BLE001
        return False


def test_the_legitimate_principal_at_its_fixed_path_is_sealed_v2(tmp_path, monkeypatch, capsys):
    from content.keywrap import WRAP_SCHEME_V2
    rc, entry, _err = _seal(_world(tmp_path), monkeypatch, capsys)
    assert rc == 0 and entry["scheme"] == WRAP_SCHEME_V2 and _opens_with(entry, VICTIM)


def test_a_pointer_aimed_at_another_book_is_refused(tmp_path, monkeypatch, capsys):
    """The thief sets PrincipalChannelOf (its own call) at the request book, where it filed a principal with its
    own keys: the custodian's record names the real book, so this is a hold, never a seal."""
    stack = _world(tmp_path, principal=_pq_principal(THIEF))
    stack.mnembook.principal_channel_of = lambda a: 3 if a == OPERATOR else (CH1 if a == CUSTODIAN else None)
    rc, entry, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and entry is None and "not the one the custodian recorded" in err


def test_a_forged_leaf_that_walks_first_is_never_used(tmp_path, monkeypatch, capsys):
    """A principal with the thief's keys at FORGED walks before `/principals/<uuid>.yobj`: only the fixed path
    counts, so the seal goes to the victim; with no fixed-path leaf at all, nothing is sealed."""
    stack = _world(tmp_path)
    stack.book._tree.file(FORGED, json.dumps(_pq_principal(THIEF), sort_keys=True).encode(), key=KEY,
                          signer="s", ytype="/ytypes/principal/")
    stack.book.anchor(signer="s", committed_at=NOW)
    assert next(p for p, _k in stack.book.walk() if p.endswith(".yobj")) == FORGED
    rc, entry, _err = _seal(stack, monkeypatch, capsys)
    assert rc == 0 and _opens_with(entry, VICTIM) and not _opens_with(entry, THIEF)

    only_forged = _world(tmp_path / "b", principal=False)
    only_forged.book._tree.file(FORGED, json.dumps(_pq_principal(THIEF), sort_keys=True).encode(), key=KEY,
                                signer="s", ytype="/ytypes/principal/")
    only_forged.book.anchor(signer="s", committed_at=NOW)
    rc, entry, err = _seal(only_forged, monkeypatch, capsys)
    assert rc == 1 and entry is None and "fixed path" in err


def test_a_recorded_enc_key_that_differs_is_refused(tmp_path, monkeypatch, capsys):
    from mnem_core.pq_seed import derive_pq_identity
    stack = _world(tmp_path)
    stack.seat["enc_key"] = derive_pq_identity(THIEF).x25519_public.hex()
    rc, entry, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and entry is None and "different encryption key" in err
    stack.seat["enc_key"] = derive_pq_identity(VICTIM).x25519_public.hex()      # recorded and matching: sealed
    rc, entry, _err = _seal(stack, monkeypatch, capsys)
    assert rc == 0 and _opens_with(entry, VICTIM)


def test_an_unanchored_book_a_missing_record_and_no_seat_channel_are_refused(tmp_path, monkeypatch, capsys):
    stack = _world(tmp_path)
    stack.mnembook.root = None                                                  # nothing anchored
    rc, _e, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and "REFUSED" in err
    stack = _world(tmp_path / "b")
    stack.ch1.leaves.clear()                                                    # no seat on record
    rc, _e, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and "no active seat" in err
    monkeypatch.setattr(sck, "_stack_from_env", lambda: _world(tmp_path / "c"))
    monkeypatch.delenv("MNEM_INVENTORY_CHANNEL", raising=False)
    rc = sck.main(["--book-uuid", "b", "--channel", "7", "--principal-of", OPERATOR, "--key-file", "00" * 32])
    assert rc == 1 and "seating record" in capsys.readouterr().err


def test_a_book_that_will_not_load_is_a_refusal_not_a_traceback(tmp_path, monkeypatch, capsys):
    stack = _world(tmp_path)
    real = stack.conversation_book

    class _Broken:
        def load(self, root):
            raise OSError("store unreachable")

    stack.conversation_book = lambda b, ch, key=None: _Broken() if ch == live.PC else real(b, ch, key=key)
    rc, entry, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and entry is None and "could not check the seating record" in err


def test_the_cli_and_the_deliverer_agree_on_every_hold(tmp_path, monkeypatch, capsys):
    """Mirror, not reimplementation: where the deliverer holds, the CLI refuses; where it delivers, the CLI seals."""
    from autoapprover.live import KeyDeliverer
    cases = {
        "ok": lambda s: None,
        "mismatch": lambda s: s.seat.__setitem__("principal_channel", 77),
        "other_writers": lambda s: setattr(s.mnembook, "channel_actants", lambda ch: [OPERATOR, "5Mallory", "x"]),
    }
    for i, (name, spoil) in enumerate(cases.items()):
        stack = _world(tmp_path / f"{i}")
        spoil(stack)
        delivered = KeyDeliverer(stack, "custodian-signer", verify=_verify,
                                 seat_registry=SEAT_REGISTRY).try_deliver("granted-book", OPERATOR)
        rc, _e, _err = _seal(stack, monkeypatch, capsys)
        assert (rc == 0) is delivered, name


def test_a_verdict_whose_principal_disagrees_with_its_key_is_refused(tmp_path, monkeypatch, capsys):
    """Belt and braces, as `KeyDeliverer._recipient` does after the verdict: the principal it hands back must carry
    the verdict's key. A seat_verdict that ever returned them out of step is refused, never sealed."""
    from custodian_toolbox import seat_record
    from mnem_core.pq_seed import derive_pq_identity
    real = seat_record.seat_verdict

    def skewed(**kw):
        v = real(**kw)
        return dict(v, enc_key=derive_pq_identity(THIEF).x25519_public.hex())

    monkeypatch.setattr(seat_record, "seat_verdict", skewed)
    rc, entry, err = _seal(_world(tmp_path), monkeypatch, capsys)
    assert rc == 1 and entry is None and "does not carry the key the seating record vouches for" in err


# ── the seating record is ch1 itself, never a channel number taken on trust (review round 3, Medium) ─────────────

def test_the_seat_channel_defaults_to_the_inventory_channel(tmp_path, monkeypatch, capsys):
    """No `--seat-channel`: ch1 is MNEM_INVENTORY_CHANNEL, the custodian's principal channel the stack is built on."""
    monkeypatch.setenv("MNEM_INVENTORY_CHANNEL", str(CH1))
    rc, entry, _err = _seal(_world(tmp_path), monkeypatch, capsys, seat_channel=None)
    assert rc == 0 and _opens_with(entry, VICTIM)


def test_a_seat_channel_that_is_not_the_inventory_channel_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MNEM_INVENTORY_CHANNEL", str(CH1))
    monkeypatch.setattr(sck, "_stack_from_env", lambda: _world(tmp_path))
    monkeypatch.setattr(sck, "_sr25519_verify", _verify)
    rc = sck.main(["--book-uuid", "b", "--channel", "7", "--principal-of", OPERATOR, "--seat-channel", "3",
                   "--key-file", os.urandom(32).hex()])
    out = capsys.readouterr()
    assert rc == 1 and not out.out and "is not MNEM_INVENTORY_CHANNEL" in out.err
    monkeypatch.setenv("MNEM_INVENTORY_CHANNEL", "ch1")
    rc = sck.main(["--book-uuid", "b", "--channel", "7", "--principal-of", OPERATOR, "--key-file", "00" * 32])
    assert rc == 1 and "not a channel number" in capsys.readouterr().err


def _a4b(tmp_path):
    """The review's A4b: a thief holding the address key rewrote the fixed-path principal (its own keys), and filed
    an `operator_seat` with NO enc_key in ch3, a book the custodian configured but members write (the request book).
    The real ch1 seat records the victim's enc_key."""
    from mnem_core.pq_seed import derive_pq_identity
    stack = _world(tmp_path, principal=_pq_principal(THIEF))
    stack.seat["enc_key"] = derive_pq_identity(VICTIM).x25519_public.hex()
    forged = live._Ch1({p: {k: v for k, v in seat.items() if k != "enc_key"} for p, seat in stack.ch1.leaves.items()})
    real = stack.conversation_book
    stack.conversation_book = lambda b, ch, key=None: forged if ch == 3 else real(b, ch, key=key)
    return stack


def test_the_real_ch1_refuses_the_rewritten_principal(tmp_path, monkeypatch, capsys):
    rc, entry, err = _seal(_a4b(tmp_path), monkeypatch, capsys)
    assert rc == 1 and entry is None and "different encryption key" in err


def test_a_member_writable_book_is_never_a_seating_record(tmp_path, monkeypatch, capsys):
    """`--seat-channel 3` (typed by hand, no inventory channel set): ch3's configurator is the custodian, but ch3 is
    not the custodian's OWN principal channel, so it is refused as a seating record, never sealed to the thief."""
    rc, entry, err = _seal(_a4b(tmp_path), monkeypatch, capsys, seat_channel=3)
    assert rc == 1 and entry is None and "not the custodian's own principal channel" in err


def test_a_custodian_with_no_principal_channel_has_no_seating_record(tmp_path, monkeypatch, capsys):
    stack = _world(tmp_path)
    stack.mnembook.principal_channel_of = lambda a: live.PC if a == OPERATOR else None
    rc, entry, err = _seal(stack, monkeypatch, capsys)
    assert rc == 1 and entry is None and "not the custodian's own principal channel" in err


def test_the_seal_task_note_names_the_real_ch1(tmp_path):
    """The autoapprover's seal-task note prints the custodian's REAL ch1 (from its seat registry), never `<ch1>`."""
    from autoapprover.execute import Executor
    from autoapprover.state import build_seal_task
    req = {"uuid": "r1", "kind": "grant_read", "requester": OPERATOR}
    task = build_seal_task(req, book_uuid="b", tier="reader", grant_block=None, key_custody_ref=None, at=NOW,
                           seat_channel=CH1)
    assert f"--seat-channel {CH1} " in task["note"] and "<ch1>" not in task["note"] and task["seat_channel"] == CH1
    unknown = build_seal_task(req, book_uuid="b", tier="reader", grant_block=None, key_custody_ref=None, at=NOW)
    assert "<ch1>" not in unknown["note"] and "MNEM_INVENTORY_CHANNEL" in unknown["note"]
    assert unknown["seat_channel"] is None

    class _State:
        def __init__(self):
            self.tasks = []

        def append_seal_task(self, task):
            self.tasks.append(task)

    state = _State()
    ex = Executor(submitter=None, granter=None, state=state, configurator_addr=CUSTODIAN, seat_channel=42)
    ex._queue_seal(req, book_uuid="b", tier="reader", grant_block=None, custody_ref=None, at=NOW, reason="r")
    assert "--seat-channel 42 " in state.tasks[0]["note"]

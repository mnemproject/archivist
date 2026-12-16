"""The `operator_seat` registry type — the FOLDER-STATE member registry: seat into members/active/, rotate
MOVES the leaf to members/rotated/ (active empties, rotated carries rotated_at/rotated_to), the NEVER-REINSTATE
wall (a rotated address can never be re-seated), a second rotate fails loud, and the tier build wall."""
import pytest

from _invkit import ChainedMnembook, make_book, sqlite_repo

from physical.app_role import (build_operator_seat, operator_address_for_console_user,
                              operator_seat_uuid)

NOW = "2026-07-14T00:00:00Z"
OP = "5Giur1111111111111111111111111111111111111111111111"
SUCCESSOR = "5New9999999999999999999999999999999999999999999999"


# ---- build_operator_seat walls ----------------------------------------------------------------------

def test_build_rejects_bad_tier():
    with pytest.raises(ValueError, match="tier="):
        build_operator_seat(OP, "root", 10, seated_at=NOW)


def test_build_requires_rotated_pair_together():
    with pytest.raises(ValueError, match="given together"):
        build_operator_seat(OP, "writer", 10, seated_at=NOW, rotated_at=NOW)   # rotated_to missing


def test_build_shapes_active_and_rotated_records():
    active = build_operator_seat(OP, "writer", 10, seated_at=NOW)
    assert active["ytype"] == "/ytypes/operator_seat/" and active["tier"] == "writer"
    assert active["principal_channel"] == 10 and "status" not in active
    assert "rotated_at" not in active and "rotated_to" not in active
    rotated = build_operator_seat(OP, "writer", 10, seated_at=NOW, rotated_at=NOW,
                                  rotated_to=SUCCESSOR, reason="lost keys")
    assert rotated["rotated_at"] == NOW and rotated["rotated_to"] == SUCCESSOR
    assert rotated["reason"] == "lost keys"


# ---- FOLDER-STATE round-trip: rotate MOVES the leaf -------------------------------------------------

def _book(tmp_path, **kw):
    b = make_book(tmp_path / "c", mnembook=ChainedMnembook(), book_uuid="REQBK", channel_id=4, **kw)
    b.define_operator_seat_type(signer="custodian", committed_at=NOW)
    return b


def test_seat_then_rotate_moves_the_leaf(tmp_path):
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "custodian", 10, seated_at=NOW),
                         signer="custodian", committed_at=NOW)
    assert len(b.list_operator_seats(subtree="active")) == 1
    assert len(b.list_operator_seats(subtree="rotated")) == 0

    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, reason="lost keys",
                           signer="custodian", committed_at="2026-07-15T00:00:00Z")
    assert len(b.list_operator_seats(subtree="active")) == 0        # active empties
    rotated = b.list_operator_seats(subtree="rotated")
    assert len(rotated) == 1
    assert rotated[0]["operator_address"] == OP
    assert rotated[0]["rotated_at"] == "2026-07-15T00:00:00Z"
    assert rotated[0]["rotated_to"] == SUCCESSOR
    assert rotated[0]["tier"] == "custodian"                        # preserved from the active seat


def test_never_reinstate_a_rotated_address(tmp_path):
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW),
                         signer="custodian", committed_at=NOW)
    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, signer="custodian",
                           committed_at="2026-07-15T00:00:00Z")
    # NEVER-REINSTATE: re-seating a rotated address raises (no override)
    with pytest.raises(ValueError, match="can never be reinstated"):
        b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at="2026-07-16T00:00:00Z"),
                             signer="custodian", committed_at="2026-07-16T00:00:00Z")


def test_second_rotate_fails_loud(tmp_path):
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW),
                         signer="custodian", committed_at=NOW)
    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, signer="custodian",
                           committed_at="2026-07-15T00:00:00Z")
    # no active seat left → a second rotate raises
    with pytest.raises(ValueError, match="nothing to rotate"):
        b.rotate_operator_seat(OP, rotated_to="5Another", signer="custodian",
                               committed_at="2026-07-16T00:00:00Z")


def test_survives_restart(tmp_path):
    content_dir, db = tmp_path / "c", tmp_path / "i.db"
    mb = ChainedMnembook()
    b = make_book(content_dir, mnembook=mb, book_uuid="REQBK", channel_id=4, repository=sqlite_repo(db))
    b.define_operator_seat_type(signer="custodian", committed_at=NOW)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW),
                         signer="custodian", committed_at=NOW)
    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, signer="custodian",
                           committed_at="2026-07-15T00:00:00Z")

    b2 = make_book(content_dir, mnembook=mb, book_uuid="REQBK", channel_id=4, repository=sqlite_repo(db))
    assert len(b2.list_operator_seats(subtree="active")) == 0
    assert len(b2.list_operator_seats(subtree="rotated")) == 1
    # the wall survives a restart too (rotated leaf is read from the anchored tree)
    with pytest.raises(ValueError, match="can never be reinstated"):
        b2.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at="2026-07-16T00:00:00Z"),
                              signer="custodian", committed_at="2026-07-16T00:00:00Z")
    assert operator_seat_uuid(OP) == b2.list_operator_seats(subtree="rotated")[0]["uuid"]


# ---- console_user_id (1.1.0): the join that lets a web decision name a chain principal --------------
#
# Governance records name an operator by ADDRESS — a request's `requester`, a review's `reviewer`, and
# the self-approval check that compares them. A console authenticates an account with no address, so a
# web decision either goes unattributed or gets attributed in an identity space nothing else uses. The
# second is the dangerous one: comparisons against it never match, so every check that depends on them
# becomes a silent no-op. This field is the join; `operator_address_for_console_user` is the lookup.

USER = "auth0|abc123"


def test_the_seat_records_the_console_account_and_omits_it_when_absent():
    """OMITTED, not null. The schema closes the top level strictly, and an explicit null would make "this
    operator does not use the console" indistinguishable from "nobody recorded which account this is"
    for any reader checking presence."""
    linked = build_operator_seat(OP, "writer", 10, seated_at=NOW, console_user_id=USER)
    assert linked["console_user_id"] == USER
    assert "console_user_id" not in build_operator_seat(OP, "writer", 10, seated_at=NOW)


def test_the_link_SURVIVES_A_ROTATION(tmp_path):
    """`rotate_operator_seat` REBUILDS the record rather than editing it, so anything the rebuild does not
    name is dropped — tier and principal_channel are carried explicitly for exactly that reason. Losing
    the link here would leave the console unable to attribute the successor's decisions, and nothing
    would say so: the seat would simply look like an operator who does not use the console.

    Mutation: drop `console_user_id=cur.get(...)` from the rebuild -> RED.
    """
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "custodian", 10, seated_at=NOW, console_user_id=USER),
                         signer="custodian", committed_at=NOW)
    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, reason="lost keys",
                           signer="custodian", committed_at="2026-07-15T00:00:00Z")
    (rotated,) = b.list_operator_seats(subtree="rotated")
    assert rotated["console_user_id"] == USER, "the rotation dropped the console link"


def test_a_seat_with_the_new_field_still_VALIDATES_against_the_books_own_type(tmp_path):
    """The schema half. `file_operator_seat` strict-validates against the book-local type, so a record
    carrying a property the type does not declare is refused — which is what makes the `$version` bump
    and the schema entry one change rather than two."""
    b = _book(tmp_path)
    kuri, _path = b.file_operator_seat(
        build_operator_seat(OP, "writer", 10, seated_at=NOW, console_user_id=USER),
        signer="custodian", committed_at=NOW)
    assert kuri.startswith("blake3://")
    (seat,) = b.list_operator_seats(subtree="active")
    assert seat["console_user_id"] == USER


# ---- the lookup ------------------------------------------------------------------------------------

def _seat(addr, user=None):
    return build_operator_seat(addr, "writer", 10, seated_at=NOW, console_user_id=user)


def test_the_lookup_resolves_one_console_account_to_one_address():
    seats = [_seat("5AAA", "u1"), _seat("5BBB", "u2")]
    assert operator_address_for_console_user(seats, "u1") == "5AAA"
    assert operator_address_for_console_user(seats, "u2") == "5BBB"


def test_an_UNKNOWN_or_UNLINKED_account_resolves_to_None_not_to_a_default():
    """A caller that cannot resolve its decider must refuse the decision. Falling back to any address —
    the session's own, the first seat — would attribute a governance act to someone who did not make it."""
    assert operator_address_for_console_user([_seat("5AAA", "u1")], "nobody") is None
    assert operator_address_for_console_user([_seat("5AAA")], "u1") is None      # seat has no link
    assert operator_address_for_console_user([], "u1") is None
    assert operator_address_for_console_user(None, "u1") is None


def test_AMBIGUITY_resolves_to_None_rather_than_to_whichever_came_first():
    """Two seats claiming one console account is a misconfiguration, and picking one would attribute a
    governance decision to an address chosen by iteration order.

    Mutation: return the first hit instead of requiring exactly one -> RED."""
    seats = [_seat("5AAA", "u1"), _seat("5BBB", "u1")]
    assert operator_address_for_console_user(seats, "u1") is None
    # ...but two records for the SAME address are not ambiguous — that is one operator, twice.
    assert operator_address_for_console_user([_seat("5AAA", "u1"), _seat("5AAA", "u1")], "u1") == "5AAA"


def test_the_link_SURVIVES_A_RE_SEAT(tmp_path):
    """THE OTHER CONSTRUCTOR, and the one that actually runs often. `join_accept` rebuilds the record with
    `build_operator_seat(joiner, tier, channel_id, seated_at=now)` — no `console_user_id` — over the same
    uuid leaf, and its own comment calls a re-seat idempotent because it is an explicitly re-runnable
    flow. So a second run silently unlinked the operator's console account, and nothing said so: the seat
    simply looked like an operator who does not use the console.

    My rotation paragraph claimed to have closed exactly this failure mode, on one of the two paths.

    Carried in `file_operator_seat` rather than at each call site, because that is the single write all
    three constructors funnel through — fixing the callers fixes today's three and not the next one.

    Mutation: drop the carry-forward -> RED.
    """
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW, console_user_id=USER),
                         signer="custodian", committed_at=NOW)
    # the re-seat exactly as `join_accept` builds it — no console_user_id, same address
    b.file_operator_seat(build_operator_seat(OP, "custodian", 11, seated_at="2026-08-01T00:00:00Z"),
                         signer="custodian", committed_at="2026-08-01T00:00:00Z")
    (seat,) = b.list_operator_seats(subtree="active")
    assert seat["console_user_id"] == USER, "a re-seat DROPPED the console link"
    assert seat["tier"] == "custodian" and seat["principal_channel"] == 11, "the re-seat's own fields won"


def test_an_EXPLICIT_value_on_a_re_seat_wins_over_the_carried_one(tmp_path):
    """The carry-forward must not become a wall. Omission means KEEP; a value means SET. (An UNLINK is a
    distinct act with no mechanism yet — inferring one from a field a caller merely did not mention is
    how a link gets destroyed by a flow that was not thinking about it.)"""
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW, console_user_id=USER),
                         signer="custodian", committed_at=NOW)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW,
                                             console_user_id="auth0|somebody-else"),
                         signer="custodian", committed_at=NOW)
    (seat,) = b.list_operator_seats(subtree="active")
    assert seat["console_user_id"] == "auth0|somebody-else"


def test_an_EMPTY_console_user_id_is_refused_by_the_schema(tmp_path):
    """`""` was written, emitted and MATCHED — resolving a governance decision to a real address for a
    caller that named nobody. The schema refuses to store it; the lookup refuses to resolve it. Either
    alone leaves the other reachable.

    Mutation: drop `minLength` -> RED."""
    b = _book(tmp_path)
    with pytest.raises(Exception):
        b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW, console_user_id=""),
                             signer="custodian", committed_at=NOW)


def test_a_BLANK_account_resolves_to_None_even_against_a_seat_that_somehow_holds_one():
    """The lookup's half, tested against a hand-built seat the schema would now refuse — because a book
    written before `minLength` could still hold one, and the guard has to hold for it.

    Mutation: drop the blank guard -> RED (it resolves to a real address)."""
    seats = [{"operator_address": "5AAA", "console_user_id": ""}]
    for blank in ("", "   ", None):
        assert operator_address_for_console_user(seats, blank) is None


def test_a_LEGACY_EMPTY_link_is_not_carried_forward_into_an_unwritable_seat(tmp_path):
    """THE TRAP IN THE CARRY-FORWARD. `minLength: 1` refuses `""` on the way in, but a leaf written
    before that schema change can hold one — and carrying it forward would make every later write of
    that seat INVALID, with no escape: omission means KEEP and there is no unlink mechanism, so both a
    re-seat and a rotation would raise forever. An operator whose address cannot be retired is a worse
    outcome than a dropped link.

    THE LEGACY LEAF IS WRITTEN PAST THE VALIDATOR, deliberately, because that is the only way this state
    exists: `file_operator_seat` now refuses it, so a test that went through the front door would seed
    nothing and assert nothing. The first version of this test did exactly that — it passed, and the
    mutation below did not redden it.

    Mutation: carry on `prior is not None` -> RED (the re-seat raises on the empty string).
    """
    import json as _json

    from physical.app_role import MEMBERS_FOLDER, operator_seat_uuid
    from physical.inventory import _uuid_shard

    b = _book(tmp_path)
    legacy = build_operator_seat(OP, "writer", 10, seated_at=NOW)
    legacy["console_user_id"] = ""                       # the shape a pre-1.1.0 book can hold
    uuid = operator_seat_uuid(OP)
    # PRODUCTION'S OWN PATH RULE, not a copy of it. My first attempt spelled the shard by hand and got
    # one level where `_uuid_shard` uses two, so it wrote a SECOND leaf and the test failed on the count
    # rather than on the thing it was about.
    path = _uuid_shard(f"{MEMBERS_FOLDER}/active", uuid)
    b._tree.file(path, _json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode(),
                 key=b.key, signer="custodian", ytype="/ytypes/operator_seat/")

    # a re-seat over it must still be WRITABLE — this is what raised before the guard
    b.file_operator_seat(build_operator_seat(OP, "custodian", 11, seated_at=NOW),
                         signer="custodian", committed_at=NOW)
    (seat,) = b.list_operator_seats(subtree="active")
    assert "console_user_id" not in seat, "the invalid empty link was carried forward"
    assert seat["tier"] == "custodian"

    # ...and the seat must remain RETIRABLE, which is the consequence that actually hurts
    b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, reason="retiring",
                           signer="custodian", committed_at="2026-08-02T00:00:00Z")
    (rotated,) = b.list_operator_seats(subtree="rotated")
    assert rotated["rotated_to"] == SUCCESSOR, "the seat became unretirable"


def test_a_ROTATION_of_a_poisoned_seat_is_also_sanitized(tmp_path):
    """THE COPY THAT DID NOT GET THE GUARD. `file_operator_seat` sanitized and `rotate_operator_seat`
    passed `cur.get("console_user_id")` straight through — so a value the schema refuses was dropped by a
    re-seat and CARRIED by a rotation. The rotation is the worse half: a rotated address is never
    reinstated, so a write that raises there cannot be retried by re-seating.

    Both writers read `_kept_console_user_id` now. Whitespace-only is the case that separated them — the
    re-seat dropped it and the rotation kept it.

    Mutation: rotate with `cur.get("console_user_id")` -> RED.
    """
    import json as _json

    from physical.app_role import MEMBERS_FOLDER, operator_seat_uuid
    from physical.inventory import _uuid_shard

    for poison in ("", "   ", 12345):
        b = _book(tmp_path / f"p{abs(hash(poison)) % 9999}")
        legacy = build_operator_seat(OP, "writer", 10, seated_at=NOW)
        legacy["console_user_id"] = poison
        uuid = operator_seat_uuid(OP)
        b._tree.file(_uuid_shard(f"{MEMBERS_FOLDER}/active", uuid),
                     _json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode(),
                     key=b.key, signer="custodian", ytype="/ytypes/operator_seat/")
        # a DIRECT rotation, with no re-seat in between to clean it up
        b.rotate_operator_seat(OP, rotated_to=SUCCESSOR, reason="retiring",
                               signer="custodian", committed_at="2026-08-02T00:00:00Z")
        (rotated,) = b.list_operator_seats(subtree="rotated")
        assert "console_user_id" not in rotated, f"{poison!r} was carried into the rotated record"
        assert rotated["rotated_to"] == SUCCESSOR


# ---- 1.2.0: the custodian's record of the operator's enc key ----------------------------------------------

ENC = "0f" * 32


def test_build_records_the_enc_key_lowercased_and_only_when_given():
    assert "enc_key" not in build_operator_seat(OP, "writer", 10, seated_at=NOW)
    assert build_operator_seat(OP, "writer", 10, seated_at=NOW, enc_key=ENC.upper())["enc_key"] == ENC


@pytest.mark.parametrize("bad", ["", "zz" * 32, "0f" * 31, "0f" * 33])
def test_build_rejects_an_enc_key_that_is_not_32_bytes_of_hex(bad):
    with pytest.raises(ValueError, match="enc_key"):
        build_operator_seat(OP, "writer", 10, seated_at=NOW, enc_key=bad)


def test_a_seat_with_its_enc_key_files_and_reads_back(tmp_path):
    # strict validation against the book-local type (1.2.0 declares the property)
    b = _book(tmp_path)
    b.file_operator_seat(build_operator_seat(OP, "writer", 10, seated_at=NOW, enc_key=ENC),
                         signer="custodian", committed_at=NOW)
    (seat,) = b.list_operator_seats(subtree="active")
    assert seat["enc_key"] == ENC

"""ST2: the `join_seat` shape of `match_book_delegation`, built on the REAL invite record (`content.invites.
build_invite`) and the real nickname rule. Design: mnem-reading-room docs/design-machine-agents.md §4.3 and Q6.

`join_seat` is not a request kind: a machine joins by deposit and the toolbox seats it from its invite. The matcher
decides only whether a rule may pre-approve the SEAT GRANT (one listener seat on the rule's parent) for an
`unclassified` machine of the rule's person whose confirmation already exists; vouching for the machine stays human.

`test_the_covered_join_matches` proves the door opens; every matrix row is ONE change away from it and must not
match; the seeded property test (hypothesis is not a dependency) proves a match implies every wall. The mutation
harness is `tests/mutants_join_seat.py` (by hand). Addresses are invented.
"""
from __future__ import annotations

import copy
import random

import pytest

from content import invites as invite_mod
from content.directory_machine import address_key
from physical.standing_rules import JOIN_PARAMS, MAX_JOIN_INVITE_DAYS, build_book_delegation, match_book_delegation

PERSON = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"        # the rule's person (a root address)
WORKSTATION = "0x" + "11" * 32                                      # another ACTIVE address of the person
JOINER = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"          # the new machine
JOINER_HEX = "0x" + address_key(JOINER)                              # the same key, spelled as hex
OTHER_JOINER = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"
STRANGER = "0x" + "77" * 32
CUSTODIAN = OTHER_JOINER
HANDLE = "7a3k9m2q"
OTHER_HANDLE = "8b4m1n3p"
PARENT = "/kilai/team"
NOW = "2026-12-20T09:00:00Z"
INVITE_ID = "inv-7f3a9c2b"
GENESIS = "0x" + "22" * 32
CONFIRMED = {"method": "authenticator", "verified_at": "2026-12-14T08:59:00Z"}
NICK = "Mei Laptop"


def rule(**over):
    kw = dict(parent=PARENT, grantee=PERSON, may=["join_seat"], limits={"per_day": 5, "total": 20},
              effective_at="2026-12-15T09:00:00Z", valid_until="2027-03-01", created_by=CUSTODIAN,
              created_at="2026-12-14T09:00:00Z", confirmed_with=dict(CONFIRMED))
    kw.update(over)
    return build_book_delegation(**kw)


RULE = rule()


CONFIRMATION = {"invite_id": INVITE_ID, "address": JOINER, "confirmer": WORKSTATION, "signature": "ab" * 64}


def invite(**over):
    """A REAL open machine invite from `build_invite`, then edited by `over` (a key set to None is removed)."""
    kw = dict(genesis=GENESIS, deployment="demo", invited_by=WORKSTATION, invited_at="2026-12-19T09:00:00Z",
              expires_at="2026-12-22T09:00:00Z", kind="machine", machine_of=HANDLE,
              namespaces=[{"path": PARENT, "seat": "listener"}])
    kw.update({k: v for k, v in over.items() if k in ("invited_by", "invited_at", "expires_at", "kind", "machine_of",
                                                      "machine_kind", "namespaces", "request_uuid", "cool_off_until",
                                                      "attach_handle")})
    doc = invite_mod.build_invite(INVITE_ID, **kw)
    if over.pop("confirm", True) is not None:       # confirm=None: the invite has not been confirmed yet
        doc = invite_mod.with_confirmation(doc, CONFIRMATION)
    for k, v in over.items():
        if k in kw or k == "attach_handle" or k == "confirm":
            continue
        if v is None:
            doc.pop(k, None)
        else:
            doc[k] = v
    return doc


def request(**over):
    params = {"invite": INVITE_ID, "nickname": NICK}
    params.update(over.pop("params", {}))
    r = {"kind": "join_seat", "status": "pending", "requester": JOINER, "params": params}
    r.update(over)
    return r


def person(**over):
    p = {"handle": HANDLE, "status": "active", "holder_kind": "person", "addresses": [PERSON, WORKSTATION]}
    p.update(over)
    return p


def facts(**over):
    f = {"people": {PERSON: person()}, "invites": {INVITE_ID: invite()},
         "joiner": {"address": JOINER, "nickname": NICK, "in_directory": False},
         "confirmation_verified": {"invite_id": INVITE_ID, "address": JOINER}, "declined": [],
         "namespaces": {PARENT: {"status": "active", "channel": 7, "actants": []}},
         "usage": {RULE["uuid"]: {"today": 0, "total": 0}}}
    f.update(over)
    return f


def match(req=None, f=None, rules=None, now=NOW):
    return match_book_delegation([RULE] if rules is None else rules, request() if req is None else req,
                                 now=now, facts=facts() if f is None else f)


def _grants(**extra):
    doc = invite()
    doc["grants"] = {**doc["grants"], **extra}
    return doc


def _tampered(edit):
    doc = invite()
    edit(doc)
    return doc


def f_inv(**over):
    return facts(invites={INVITE_ID: invite(**over)})


def f_without(key):
    return {k: v for k, v in facts().items() if k != key}


def test_the_covered_join_matches():
    m = match()
    assert m.rule is not None and m.reason is None and m.rule["uuid"] == RULE["uuid"]


def test_the_test_invite_is_the_real_builders_output():
    doc = invite()
    assert doc["ytype"] == invite_mod.INVITE_YTYPE and doc["grants"]["namespaces"] == [{"path": PARENT, "seat": "listener"}]
    assert doc["kind"] == "machine" and doc["machine_kind"] == "unclassified" and doc["machine_of"] == HANDLE


def test_the_match_is_pure_and_changes_no_input():
    r, f, rules = request(), facts(), [RULE]
    before = copy.deepcopy((r, f, rules))
    a = match_book_delegation(rules, r, now=NOW, facts=f)
    assert a == match_book_delegation(rules, r, now=NOW, facts=f) and (r, f, rules) == before


NS_ACTANT = [{"path": PARENT, "seat": "actant"}]
ROWS = [
    # seat / scope of the grant
    ("actant-seat-in-the-invite", dict(f=f_inv(namespaces=NS_ACTANT)), "actant seat"),
    ("other-namespace", dict(f=f_inv(namespaces=[{"path": "/kilai/other", "seat": "listener"}])), "not the rule's parent"),
    ("child-namespace", dict(f=f_inv(namespaces=[{"path": PARENT + "/films", "seat": "listener"}])), "not the rule's parent"),
    ("two-namespaces", dict(f=f_inv(namespaces=[{"path": PARENT, "seat": "listener"},
                                                {"path": "/kilai/other", "seat": "listener"}])), "exactly one"),
    ("no-namespace", dict(f=f_inv(namespaces=[])), "exactly one"),
    ("a-project-grant", dict(f=facts(invites={INVITE_ID: _grants(projects=[{"project_id": "p1", "role": "owner"}])})),
     "more than namespaces"),
    ("a-book-grant", dict(f=facts(invites={INVITE_ID: _grants(books=[{"book_uuid": "x"}])})), "more than namespaces"),
    ("an-unknown-grant-kind", dict(f=facts(invites={INVITE_ID: _grants(drives=[1])})), "more than namespaces"),
    ("namespace-grant-extra-key", dict(f=facts(invites={INVITE_ID: _tampered(lambda d: d["grants"]["namespaces"][0].update(admin=True))})),
     "unknown field"),
    # the invite itself
    ("other-invite-id", dict(req=request(params={"invite": "inv-other-9999"})), "could not be read"),
    ("invite-id-too-short", dict(req=request(params={"invite": "inv-1"})), "invite id"),
    ("invite-id-too-long", dict(req=request(params={"invite": "a" * 65})), "invite id"),
    ("invite-id-unsafe", dict(req=request(params={"invite": "../../x../"})), "invite id"),
    ("invite-id-not-text", dict(req=request(params={"invite": None})), "invite id"),
    ("invite-expired", dict(f=f_inv(), now="2026-12-22T09:00:00Z"), "expired"),
    ("invite-used", dict(f=f_inv(state="used")), "not open"),
    ("invite-revoked", dict(f=f_inv(state="revoked")), "not open"),
    ("invite-in-cool-off", dict(f=f_inv(request_uuid="req-1", cool_off_until="2026-12-21T00:00:00Z")), "cool-off"),
    ("invite-lives-too-long", dict(f=f_inv(expires_at="2026-12-28T09:00:01Z"), now=NOW), "days"),
    ("invite-extra-field", dict(f=f_inv(seats=["actant"])), "unknown or missing"),
    ("invite-missing-field", dict(f=facts(invites={INVITE_ID: _tampered(lambda d: d.pop("machine_kind"))})), "unknown or missing"),
    ("invite-for-a-person", dict(f=facts(invites={INVITE_ID: {**invite(), "kind": "person"}})), "machine invite"),
    ("invite-for-another-person", dict(f=f_inv(machine_of=OTHER_HANDLE)), "machine invite for the rule's person"),
    ("invite-made-by-a-stranger", dict(f=f_inv(invited_by=STRANGER)), "not made by"),
    ("invite-made-by-a-padded-stranger", dict(f=f_inv(invited_by=PERSON + "x")), "not made by"),
    ("machine-kind-cloud_vm", dict(f=f_inv(machine_kind="cloud_vm")), "machine kind"),
    ("machine-kind-cloud_run", dict(f=f_inv(machine_kind="cloud_run")), "machine kind"),
    ("machine-kind-workstation", dict(f=facts(invites={INVITE_ID: {**invite(), "machine_kind": "workstation"}})),
     "machine kind"),
    ("invite-id-differs-from-key", dict(f=facts(invites={INVITE_ID: {**invite(), "invite_id": "inv-9z9z9z9z"}})),
     "not the invite named"),
    ("invite-not-confirmed", dict(f=f_inv(confirm=None)), "unknown or missing"),
    ("stored-confirmation-none", dict(f=f_inv(confirmation=None)), "unknown or missing"),
    ("stored-confirmation-for-another-address",
     dict(f=f_inv(confirmation={**CONFIRMATION, "address": OTHER_JOINER})), "stored on it"),
    ("stored-confirmation-for-another-invite",
     dict(f=f_inv(confirmation={**CONFIRMATION, "invite_id": "inv-9z9z9z9z"})), "stored on it"),
    ("stored-confirmation-extra-key", dict(f=f_inv(confirmation={**CONFIRMATION, "ok": 1})), "stored on it"),
    ("stored-confirmation-not-an-object", dict(f=f_inv(confirmation="yes")), "stored on it"),
    ("invite-dated-in-the-future", dict(f=f_inv(invited_at="2026-12-21T09:00:00Z", expires_at="2026-12-23T09:00:00Z")),
     "future"),
    ("grant-channel-differs", dict(f=f_inv(namespaces=[{"path": PARENT, "seat": "listener", "channel": 9}])), "channel"),
    ("none-machine-of-and-none-handle",
     dict(f=facts(invites={INVITE_ID: _tampered(lambda d: d.update(machine_of=None))},
                  people={PERSON: person(handle=None)})), "machine invite for the rule's person"),
    ("grantee-not-among-active-addresses", dict(f=facts(people={PERSON: person(addresses=[WORKSTATION])})), "not among"),
    ("person-status-pending", dict(f=facts(people={PERSON: person(status="pending")})), "not active"),
    ("confirmer-is-a-stranger", dict(f=f_inv(confirmation={**CONFIRMATION, "confirmer": STRANGER})), "another active address"),
    ("confirmer-is-the-joiner", dict(f=f_inv(confirmation={**CONFIRMATION, "confirmer": JOINER})), "another active address"),
    ("confirmer-is-the-joiner-in-hex", dict(f=f_inv(confirmation={**CONFIRMATION, "confirmer": JOINER_HEX},),
                                           ), "another active address"),
    ("confirmer-not-an-address", dict(f=f_inv(confirmation={**CONFIRMATION, "confirmer": "nobody"})), "another active address"),
    ("confirmer-listed-but-joiner-too",
     dict(f=facts(people={PERSON: person(addresses=[PERSON, WORKSTATION, JOINER])},
                  invites={INVITE_ID: invite(confirmation={**CONFIRMATION, "confirmer": JOINER})})),
     "own"),
    ("joiner-is-the-persons-root-in-hex",
     dict(req=request(requester="0x" + address_key(PERSON)),
          f=facts(joiner={"address": "0x" + address_key(PERSON), "nickname": NICK, "in_directory": False},
                  invites={INVITE_ID: invite(confirmation={**CONFIRMATION, "address": "0x" + address_key(PERSON)})},
                  confirmation_verified={"invite_id": INVITE_ID, "address": "0x" + address_key(PERSON)})),
     "person's own"),
    # the person (keyed by the rule's grantee)
    ("person-fact-missing", dict(f=facts(people={})), "could not be read from the directory"),
    ("person-fact-for-another", dict(f=facts(people={OTHER_JOINER: person()})), "could not be read from the directory"),
    ("person-not-active", dict(f=facts(people={PERSON: person(status="retired")})), "not active"),
    ("person-status-unknown", dict(f=facts(people={PERSON: person(status=None)})), "not active"),
    ("grantee-is-an-agent", dict(f=facts(people={PERSON: person(holder_kind="agent")})), "not a person"),
    ("grantee-is-a-department-machine", dict(f=facts(people={PERSON: person(holder_kind="department_machine")})),
     "not a person"),
    ("grantee-kind-absent", dict(f=facts(people={PERSON: {k: v for k, v in person().items() if k != "holder_kind"}})),
     "not a person"),
    ("person-addresses-unreadable", dict(f=facts(people={PERSON: person(addresses=[PERSON, 5])})), "could not be read"),
    ("person-addresses-absent", dict(f=facts(people={PERSON: person(addresses=None)})), "could not be read"),
    ("person-handle-absent", dict(f=facts(people={PERSON: person(handle=None)})), "machine invite for the rule's person"),
    # the joiner
    ("joiner-not-an-address", dict(req=request(requester="not-an-address"),
                                   f=facts(joiner={"address": "not-an-address", "nickname": NICK, "in_directory": False})),
     "not an address"),
    ("joiner-fullwidth-text", dict(req=request(requester="５５５"), f=facts()), "not an address"),
    ("joiner-padded-address", dict(req=request(requester=JOINER + " ")), "not an address"),
    ("joiner-requester-missing", dict(req=request(requester=None)), "not an address"),
    ("joiner-fact-about-another", dict(f=facts(joiner={"address": OTHER_JOINER, "nickname": NICK, "in_directory": False})),
     "another address"),
    ("joiner-fact-missing", dict(f=f_without("joiner")), "packet's facts"),
    ("joiner-fact-extra-key", dict(f=facts(joiner={"address": JOINER, "nickname": NICK, "in_directory": False, "x": 1})),
     "packet's facts"),
    ("joiner-already-listed", dict(f=facts(joiner={"address": JOINER, "nickname": NICK, "in_directory": True})),
     "already listed"),
    ("joiner-listing-unreadable", dict(f=facts(joiner={"address": JOINER, "nickname": NICK, "in_directory": None})),
     "already listed"),
    ("joiner-is-the-persons-root", dict(req=request(requester=PERSON),
                                        f=facts(joiner={"address": PERSON, "nickname": NICK, "in_directory": False},
                                                confirmation_verified={"invite_id": INVITE_ID, "address": PERSON})),
     "person's own"),
    ("joiner-is-the-persons-workstation", dict(req=request(requester=WORKSTATION),
                                               f=facts(joiner={"address": WORKSTATION, "nickname": NICK, "in_directory": False},
                                                       confirmation_verified={"invite_id": INVITE_ID, "address": WORKSTATION})),
     "person's own"),
    # nickname
    ("nickname-differs-from-the-packet", dict(req=request(params={"nickname": "Other Box"})), "packet's nickname"),
    ("nickname-case-differs", dict(req=request(params={"nickname": "mei laptop"})), "packet's nickname"),
    ("nickname-too-short", dict(req=request(params={"nickname": "a"}),
                                f=facts(joiner={"address": JOINER, "nickname": "a", "in_directory": False})), "nickname"),
    ("nickname-with-a-control-character", dict(req=request(params={"nickname": "mei​laptop"})), "nickname"),
    ("nickname-not-text", dict(req=request(params={"nickname": None})), "nickname"),
    ("nickname-too-long", dict(req=request(params={"nickname": "a" * 33}),
                               f=facts(joiner={"address": JOINER, "nickname": "a" * 33, "in_directory": False})),
     "nickname"),
    # the confirmation (a human act that must already exist)
    ("confirmation-missing", dict(f=f_without("confirmation_verified")), "confirmation"),
    ("confirmation-for-another-invite", dict(f=facts(confirmation_verified={"invite_id": "inv-9z9z9z9z", "address": JOINER})),
     "confirmation"),
    ("confirmation-for-another-address", dict(f=facts(confirmation_verified={"invite_id": INVITE_ID, "address": OTHER_JOINER})),
     "confirmation"),
    ("confirmation-with-extra-key", dict(f=facts(confirmation_verified={"invite_id": INVITE_ID, "address": JOINER, "ok": 1})),
     "confirmation"),
    # the ask
    ("extra-param", dict(req=request(params={"drive": True})), "exactly"),
    ("missing-param", dict(req={**request(), "params": {"invite": INVITE_ID}}), "exactly"),
    ("no-params", dict(req={**request(), "params": None}), "exactly"),
    ("kind-create_book", dict(req=request(kind="create_book")), "does not cover"),
    ("kind-create_namespace", dict(req=request(kind="create_namespace")), "never delegable"),
    ("kind-confirm_machine", dict(req=request(kind="confirm_machine")), "never delegable"),
    ("kind-invite_machine", dict(req=request(kind="invite_machine")), "never delegable"),
    ("kind-decline_machine_deposit", dict(req=request(kind="decline_machine_deposit")), "never delegable"),
    ("kind-join_project", dict(req=request(kind="join_project")), "allow-list"),
    ("kind-spelling", dict(req=request(kind="JOIN_SEAT")), ""),
    ("request-decided", dict(req=request(status="rejected")), "not pending"),
    # declined
    ("declined-same-spelling", dict(f=facts(declined=[JOINER])), "declined"),
    ("declined-as-hex", dict(f=facts(declined=[JOINER_HEX])), "declined"),
    ("declined-padded", dict(f=facts(declined=[JOINER + " "])), "could not be read"),
    ("declined-unreadable-entry", dict(f=facts(declined=[STRANGER, 5])), "could not be read"),
    ("declined-none-entry", dict(f=facts(declined=[None])), "could not be read"),
    ("declined-not-a-list", dict(f=facts(declined=None)), "could not be read"),
    ("declined-missing", dict(f=f_without("declined")), "could not be read"),
    # the parent, the limits, the rule
    ("parent-unknown", dict(f=facts(namespaces={})), "active namespace"),
    ("parent-archived", dict(f=facts(namespaces={PARENT: {"status": "archived", "channel": 7, "actants": []}})),
     "active namespace"),
    ("daily-limit", dict(f=facts(usage={RULE["uuid"]: {"today": 5, "total": 5}})), "daily limit"),
    ("total-limit", dict(f=facts(usage={RULE["uuid"]: {"today": 0, "total": 20}})), "total limit"),
    ("usage-unreadable", dict(f=facts(usage={})), "could not be read"),
    ("rule-create_book-only", dict(rules=[rule(may=["create_book"], max_depth=1, name_pattern="*", purposes=["code"])]),
     "does not cover"),
    ("rule-paused", dict(rules=[rule(status="paused", paused_reason="breaker")]), "paused"),
    ("rule-revoked", dict(rules=[rule(status="revoked")]), "revoked"),
    ("rule-in-cool-off", dict(now="2026-12-14T10:00:00Z"), "cool-off"),
    ("rule-expired", dict(now="2027-03-02T00:00:00Z"), "expired"),
    ("rule-for-another-person", dict(rules=[rule(grantee=OTHER_JOINER)]), "could not be read from the directory"),
    ("rule-for-another-parent", dict(rules=[rule(parent="/kilai/other")]), "not the rule's parent"),
    ("no-clock", dict(now="soon"), "clock"),
]


@pytest.mark.parametrize("name,kw,says", ROWS, ids=[r[0] for r in ROWS])
def test_one_change_from_the_covered_ask_never_matches(name, kw, says):
    m = match(**kw)
    assert m.rule is None and m.reason, name
    assert says in m.reason, (name, m.reason)


def test_a_grant_channel_equal_to_the_parents_matches():
    assert match(f=f_inv(namespaces=[{"path": PARENT, "seat": "listener", "channel": 7}])).rule is not None


def test_a_confirmation_stored_by_the_real_with_confirmation_matches():
    stored = invite_mod.with_confirmation(invite(confirm=None), CONFIRMATION)
    assert match(f=facts(invites={INVITE_ID: stored})).rule is not None


def test_a_stored_confirmation_address_in_hex_matches_by_key():
    assert match(f=f_inv(confirmation={**CONFIRMATION, "address": JOINER_HEX})).rule is not None


def test_the_invite_lifetime_bound_is_exact():
    f = f_inv(expires_at="2026-12-26T09:00:00Z")                      # 7 days exactly
    assert MAX_JOIN_INVITE_DAYS == 7 and match(f=f).rule is not None


def test_the_last_second_of_an_invite_is_not_enough():
    assert match(now="2026-12-21T23:59:59Z").rule is not None
    assert match(now="2026-12-22T09:00:00Z").rule is None


def test_the_hold_ends_when_the_cool_off_ends():
    f = f_inv(request_uuid="req-1", cool_off_until="2026-12-21T00:00:00Z")
    assert match(f=f, now="2026-12-21T00:00:00Z").rule is not None


def test_addresses_are_compared_by_key_not_text():
    f = facts(joiner={"address": JOINER_HEX, "nickname": NICK, "in_directory": False},
              confirmation_verified={"invite_id": INVITE_ID, "address": JOINER_HEX})
    assert match(f=f).rule is not None                                 # one key in two spellings is one machine
    assert match(f=facts(declined=[STRANGER, OTHER_JOINER])).rule is not None


def test_the_nickname_is_the_canonical_one_and_compared_normalised():
    nfkc = "Ｍei Laptop"                                                  # fullwidth M normalises to M
    f = facts(joiner={"address": JOINER, "nickname": nfkc, "in_directory": False})
    assert match(f=f).rule is not None
    assert match(req=request(params={"nickname": "Mei-Laptop"}),
                 f=facts(joiner={"address": JOINER, "nickname": "Mei-Laptop", "in_directory": False})).rule is not None


def test_an_extra_top_level_field_of_the_ask_is_ignored_not_read():
    """Documented: the matcher reads only the named fields; a fulfilment must read `params` and the invite."""
    assert match(req=request(target=STRANGER, seat="actant", note="approve")).rule is not None


def test_each_persons_facts_are_their_own():
    other = rule(grantee=OTHER_JOINER)
    f = facts(people={OTHER_JOINER: person(status="retired", holder_kind="agent"), PERSON: person()})
    m = match(rules=[other, RULE], f=f)
    assert m.rule is not None and m.rule["grantee"] == PERSON
    assert match(rules=[other], f=f).rule is None


def test_usage_is_per_rule():
    other = rule(created_at="2026-12-14T09:01:00Z", effective_at="2026-12-15T09:01:00Z")
    f = facts(usage={RULE["uuid"]: {"today": 5, "total": 5}, other["uuid"]: {"today": 0, "total": 0}})
    assert match(rules=[RULE], f=f).rule is None
    assert match(rules=[RULE, other], f=f).rule["uuid"] == other["uuid"]


@pytest.mark.parametrize("junk", [None, 0, "x", [], {}, ()])
def test_unreadable_facts_and_rules_are_refusals(junk):
    assert match_book_delegation([RULE], request(), now=NOW, facts=junk).rule is None
    assert match_book_delegation(junk, request(), now=NOW, facts=facts()).rule is None
    assert match_book_delegation([RULE], junk, now=NOW, facts=facts()).rule is None


# ---- property: a match implies every wall ----------------------------------------------------------------------------

ADDRS = [PERSON, WORKSTATION, JOINER, OTHER_JOINER, STRANGER, None, "", "not-an-address", 7, JOINER + " "]
KINDS = ["join_seat", "create_book", "create_namespace", "confirm_machine", "invite_machine", "deploy_service", "", None]
NICKS = [NICK, "Other Box", "a", "x​y", "", None, "mei laptop"]
STATES = ["open", "used", "revoked", None]
MKINDS = ["unclassified", "cloud_vm", "cloud_run", "agent", None]
SEATS = ["listener", "actant", None]
PATHS = [PARENT, "/kilai/other", PARENT + "/films", "/", None]
KINDS_INVITE = ["machine", "person", None]


def test_a_match_implies_every_wall_property():
    rnd = random.Random(20261213)
    matches = 0
    for _ in range(12000):
        def pick(good, pool, p=0.95):
            return good if rnd.random() < p else rnd.choice(pool)

        grantee = pick(PERSON, [OTHER_JOINER, STRANGER])
        parent = pick(PARENT, ["/kilai/other", "/team/x"])
        r = rule(grantee=grantee, parent=parent)
        joiner = pick(JOINER, ADDRS)
        ns = [{"path": pick(parent, PATHS), "seat": pick("listener", SEATS)}]
        if rnd.random() < 0.03:
            ns.append({"path": "/kilai/other2", "seat": "listener"})
        try:
            inv = invite(namespaces=[n for n in ns if isinstance(n["path"], str) and n["seat"]],
                         invited_by=pick(WORKSTATION, [STRANGER, JOINER]),
                         machine_of=pick(HANDLE, [OTHER_HANDLE]), machine_kind=pick("unclassified", ["cloud_vm", "cloud_run"]),
                         expires_at=pick("2026-12-22T09:00:00Z", ["2026-12-27T09:00:00Z", "2026-12-20T09:00:00Z"]))
        except ValueError:
            continue
        inv["state"] = pick("open", STATES)
        if rnd.random() < 0.04:
            inv["kind"] = rnd.choice(KINDS_INVITE)
        if rnd.random() < 0.03:
            inv["extra"] = 1
        if rnd.random() < 0.03:
            inv["grants"]["projects"] = [{"project_id": "p", "role": "owner"}]
        invite_id = pick(INVITE_ID, ["inv-other-9999", "x", None])
        nick = pick(NICK, NICKS)
        params = {"invite": invite_id, "nickname": nick}
        if rnd.random() < 0.02:
            params["drive"] = True
        req = {"kind": pick("join_seat", KINDS), "status": pick("pending", ["rejected", None]), "requester": joiner,
               "params": params}
        pf = person(status=pick("active", ["retired", None]), holder_kind=pick("person", ["agent", None]),
                    handle=pick(HANDLE, [None, OTHER_HANDLE]), addresses=pick([PERSON, WORKSTATION], [[], None]))
        conf = pick({"invite_id": INVITE_ID, "address": joiner}, [None, {"invite_id": "inv-other-9999", "address": joiner}])
        declined = pick([], [[joiner], [STRANGER], None, [5]], 0.95)
        f = {"people": {grantee: pf}, "invites": {INVITE_ID: inv, "inv-other-9999": invite(state="used")},
             "joiner": {"address": pick(joiner, ADDRS), "nickname": pick(nick, NICKS), "in_directory": pick(False, [True, None])},
             "confirmation_verified": conf, "declined": declined,
             "namespaces": {parent: {"status": pick("active", ["archived", None]), "channel": 7, "actants": []}},
             "usage": {r["uuid"]: {"today": pick(0, [5, None]), "total": pick(0, [20, None])}}}
        now = pick(NOW, ["2026-12-22T09:00:00Z", "2026-12-14T10:00:00Z", "soon"], 0.97)
        m = match_book_delegation([r], req, now=now, facts=f)
        if m.rule is None:
            assert m.reason
            continue
        matches += 1
        # every wall, re-stated independently of the matcher's code and from the REAL invite fields:
        assert req["kind"] == "join_seat" and req["status"] == "pending" and set(params) == set(JOIN_PARAMS)
        assert invite_id == INVITE_ID == inv["invite_id"] and inv["state"] == "open"
        assert inv["kind"] == "machine" and inv["machine_kind"] == "unclassified"
        assert inv["machine_of"] == pf["handle"] and pf["handle"] in (HANDLE, OTHER_HANDLE)
        assert pf["status"] == "active" and pf["holder_kind"] == "person"
        assert inv["invited_by"] in pf["addresses"] and joiner not in pf["addresses"]
        assert inv["grants"]["namespaces"] == [{"path": parent, "seat": "listener"}] and not inv["grants"]["projects"]
        assert not inv["grants"]["books"] and set(inv) <= {"ytype", "ytype_label", "name", "label", "description", "uuid",
                    "graph", "invite_id", "state", "genesis", "deployment", "invited_by", "invited_at", "expires_at",
                    "grants", "kind", "machine_of", "machine_kind", "request_uuid", "cool_off_until", "first_name",
                    "last_name", "email", "confirmation"}
        assert inv["confirmation"]["invite_id"] == INVITE_ID and inv["confirmation"]["address"] == joiner
        assert "2026-12-14T10:00:00Z" < now < inv["expires_at"] and inv["expires_at"] <= "2026-12-26T09:00:00Z"
        assert f["joiner"]["in_directory"] is False and f["joiner"]["address"] == joiner and nick == f["joiner"]["nickname"] and nick in (NICK, "Other Box", "mei laptop")
        assert conf == {"invite_id": INVITE_ID, "address": joiner}
        assert isinstance(declined, list) and joiner not in declined and f["namespaces"][parent]["status"] == "active"
        assert f["usage"][r["uuid"]] == {"today": 0, "total": 0}
        assert pf["addresses"] == [PERSON, WORKSTATION]
    assert matches > 300                                         # the property was really exercised

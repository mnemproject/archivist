"""Mutation check for the ST2 join_seat walls (run by hand; not collected by pytest).

    cd services/physical && python tests/mutants_join_seat.py          # uses the current interpreter

Each mutant edits ONE wall in `physical/standing_rules.py` (in place, restored in `finally`), runs the two
standing-rule test files and must be KILLED (at least one failure). A survivor means a wall nobody tests.
The join function's own `pending` check is an EQUIVALENT mutant (the caller checks first), so it has none.
Exit 0 only when every mutant is killed (and the unmutated source passes).
"""
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "physical" / "standing_rules.py"
TESTS = ["tests/test_standing_join_seat.py", "tests/test_standing_rules.py"]

MUTANTS = [
    ("M01 actant seat allowed", 'if grant.get("seat") != JOIN_SEAT_KIND:', 'if False:'),
    ("M02 grant path not tied to the parent", 'if grant.get("path") != rule["parent"]:', 'if False:'),
    ("M03 more than one namespace grant allowed",
     'if not isinstance(seats, list) or len(seats) != 1 or not isinstance(seats[0], dict):',
     'if not isinstance(seats, list) or len(seats) < 1 or not isinstance(seats[0], dict):'),
    ("M04 project/book grants allowed",
     'or grants.get("projects") or grants.get("books")):', '):'),
    ("M05 expired invite accepted", 'if status != "open":', 'if False:'),
    ("M06 cool-off hold ignored", 'if held:\n        return held', 'if False:\n        return held'),
    ("M07 unbounded invite lifetime", 'if lived > timedelta(days=MAX_JOIN_INVITE_DAYS):', 'if False:'),
    ("M08 lifetime bound off by a day", 'if lived > timedelta(days=MAX_JOIN_INVITE_DAYS):',
     'if lived > timedelta(days=MAX_JOIN_INVITE_DAYS + 1):'),
    ("M09 person invite accepted", 'if invite["kind"] != "machine" or', 'if'),
    ("M10 invite for another person accepted", 'or invite["machine_of"] != person.get("handle") or not person.get("handle"):',
     ':'),
    ("M11 headless / agent machine kind accepted", 'if invite["machine_kind"] != JOIN_MACHINE_KIND:', 'if False:'),
    ("M12 invite made by a stranger accepted", 'if not made_by:', 'if False:'),
    ("M14 person standing not required", 'if person.get("status") != "active":', 'if False:'),
    ("M15 grantee holder kind not required (an agent's rule admits machines)",
     'if person.get("holder_kind") != "person":', 'if False:'),
    ("M16 person fact not keyed by grantee (any person's fact)",
     'person = people.get(grantee) if isinstance(people, dict) else None',
     'person = next(iter(people.values()), None) if isinstance(people, dict) and people else None'),
    ("M17 joiner may be listed in the directory", 'if joiner["in_directory"] is not False:', 'if False:'),
    ("M18 joiner fact about another address", 'if not _same_address(joiner["address"], requester):', 'if False:'),
    ("M19 non-address joiner accepted", 'if not _is_listed_address(requester):', 'if False:'),
    ("M20 the person's own address accepted as the machine",
     'if _in_addresses(requester, actives):', 'if False:'),
    ("M22 nickname not canonical-checked", 'if nick is None:', 'if False:'),
    ("M23 nickname compared case-insensitively",
     'if _canonical_nickname(joiner["nickname"]) != nick:',
     'if (_canonical_nickname(joiner["nickname"]) or "").lower() != nick.lower():'),
    ("M24 confirmation not required", 'if (not isinstance(confirmed, dict)', 'if False and (not isinstance(confirmed, dict)'),
    ("M25 confirmation for another invite accepted", 'or confirmed["invite_id"] != invite_id or', 'or'),
    ("M26 confirmation for another address accepted",
     'or not _same_address(confirmed["address"], requester)):', '):'),
    ("M27 declined address may re-request", 'if seen:\n        return "a human already declined', 'if False:\n        return "a human already declined'),
    ("M28 declined compared by text, not key", 'any(_same_address(address, a) for a in addresses)',
     'any(address == a for a in addresses)'),
    ("M29 unreadable declined list treated as empty", 'if seen is None:', 'if False:'),
    ("M30 extra params accepted", 'if not isinstance(params, dict) or set(params) != set(JOIN_PARAMS):',
     'if not isinstance(params, dict) or not set(JOIN_PARAMS) <= set(params):'),
    ("M31 invite shape not closed", 'or set(invite) - _INVITE_KEYS:', ':'),
    ("M32 invite id of 1 to 128 characters accepted", 'check_invite_id(invite_id)',
     'invite_id if isinstance(invite_id, str) and invite_id else 1/0'),
    ("M33 invite read is not the invite named", 'if invite["invite_id"] != invite_id:', 'if False:'),
    ("M34 missing invite fact allowed through",
     'if not isinstance(invite, dict):\n        return "the invite could not be read; never allow without it"',
     'if not isinstance(invite, dict):\n        invite = {}\n    if False:\n        return "x"'),
    ("M35 limits not applied to joins", 'return _limit_refusal(rule, facts)\n\n\n', 'return None\n\n\n'),
    ("M36 inactive parent accepted",
     'if not isinstance(entry, dict) or entry.get("status") != "active":\n        return f"namespace {rule[\'parent\']} is not a known',
     'if False:\n        return f"namespace {rule[\'parent\']} is not a known'),
    ("M37 a rule that does not list join_seat covers it", 'if kind not in rule["may"]:', 'if False:'),
    ("M38 join dispatch removed", 'if kind == "join_seat":\n        # the person', 'if False:\n        # the person'),
    ("M40 stored confirmation not checked", 'if (not isinstance(stored, dict)', 'if False and (not isinstance(stored, dict)'),
    ("M41 stored confirmation for another address accepted",
     'or stored["invite_id"] != invite_id or not _same_address(stored["address"], requester)):', 'or stored["invite_id"] != invite_id):'),
    ("M42 stored confirmation for another invite accepted",
     'or stored["invite_id"] != invite_id or not _same_address', 'or not _same_address'),
    ("M43 grantee need not be among the person's active addresses", 'if _in_addresses(grantee, actives) is not True:', 'if False:'),
    ("M44 future-dated invite accepted", 'if _datetime(invite["invited_at"], "invited_at") > now:', 'if False:'),
    ("M45 grant channel not compared", 'if "channel" in grant and', 'if False and "channel" in grant and'),
    ("M46 None machine_of equals a None handle", 'or invite["machine_of"] != person.get("handle") or not person.get("handle"):', 'or invite["machine_of"] != person.get("handle"):'),
    ("M47 pending person accepted", 'if person.get("status") != "active":', 'if person.get("status") not in ("active", "pending"):'),
    ("M48 confirmer need not be the person's", 'if vouched is not True:', 'if False:'),
    ("M50 the joiner is compared with the person's addresses by text",
     'if _in_addresses(requester, actives):', 'if requester in actives:'),
    ("M52 stored confirmation address compared by text",
     'or not _same_address(stored["address"], requester)):', 'or stored["address"] != requester):'),
    ("M39 joiner fact shape not closed", 'or set(joiner) != {"address", "nickname", "in_directory"}', ':'),
]


def run():
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS],
                          cwd=SRC.parent.parent, capture_output=True, text=True)


def main() -> int:
    original = SRC.read_text()
    survivors, bad = [], 0
    try:
        if run().returncode != 0:
            print("the unmutated source does not pass: fix that first")
            return 2
        for name, old, new in MUTANTS:
            if original.count(old) != 1:
                print(f"BAD MUTANT (pattern found {original.count(old)}x): {name}")
                bad += 1
                continue
            SRC.write_text(original.replace(old, new))
            killed = run().returncode != 0
            print(("killed   " if killed else "SURVIVED ") + name)
            if not killed:
                survivors.append(name)
    finally:
        SRC.write_text(original)
    print(f"\n{len(MUTANTS) - len(survivors) - bad}/{len(MUTANTS)} killed, {len(survivors)} survived, {bad} bad")
    return 1 if survivors or bad else 0


if __name__ == "__main__":
    sys.exit(main())

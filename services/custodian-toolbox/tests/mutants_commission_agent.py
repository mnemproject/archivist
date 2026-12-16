"""Mutation check for the AG1 `commission_agent` walls (run by hand; not collected by pytest).

    cd services/custodian-toolbox && python tests/mutants_commission_agent.py     # the interpreter must have mnem-core 0.23.0

Each mutant edits ONE wall in `custodian_toolbox/tools/commission_agent.py` (in place, restored in `finally`), runs
`tests/test_commission_agent.py` and must be KILLED (at least one failure). Exit 0 only when the unmutated source
passes and every mutant is killed; a survivor prints with a reason when it is equivalent.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "custodian_toolbox" / "tools" / "commission_agent.py"
TEST = "tests/test_commission_agent.py"

ARANN = ROOT.parent / "arann" / "arann" / "toolbox.py"
REQ = ROOT.parent / "physical" / "physical" / "requests.py"

#: (name, file, old, new); `old` None appends `new` to the file.
MUTANTS = [
    ("M01 unknown params allowed", SRC, "    if unknown:\n", "    if False:\n"),
    ("M02 empty seat plan allowed", SRC, "    if not listen_on and not work_on:\n", "    if False:\n"),
    ("M03 hex-run screen dropped", SRC, "    return bool(_KEY_WORDS.search(text) or _HEX_RUN.search(text) or ", "    return bool(_KEY_WORDS.search(text) or "),
    ("M04 core secret shape not checked", SRC, "                or core._SECRET_RE.search(text) or", "                or"),
    ("M05 duet role allowed", SRC, '    if role != "machine_agent":\n', "    if False:\n"),
    ("M06 missing term allowed", SRC, "    if end is None:\n", "    if False:\n"),
    ("M07 past term allowed", SRC, "    if end <= floor:\n", "    if False:\n"),
    ("M08 term unbounded", SRC, "    if end > host + timedelta(days=MAX_TERM_DAYS):\n", "    if False:\n"),
    ("M09 term bound off by a day", SRC, "timedelta(days=MAX_TERM_DAYS)", "timedelta(days=MAX_TERM_DAYS + 1)"),
    ("M10 term may equal now", SRC, "    if end <= floor:\n", "    if end < floor:\n"),
    ("M11 retired machine allowed", SRC, '    if mrec.get("status") != "active":\n', "    if False:\n"),
    ("M12 agent may ask for itself/its machine", SRC,
     "    if any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):\n", "    if False:\n"),
    ("M13 own list drops the agent's address", SRC, "    own = dm.machine_addresses_of(mrec) + [address]\n",
     "    own = dm.machine_addresses_of(mrec)\n"),
    ("M14 any requester allowed", SRC, "    if not dm.may_add_machine_address(records, requested_by, person):\n", "    if False:\n"),
    ("M15 headless requester allowed", SRC, "    if listed and not machine_seat.is_interactive_address(merged, requested_by):\n",
     "    if False:\n"),
    ("M16 retired agent re-commissionable", SRC, '        if existing.get("status") != "active":\n', "        if False:\n"),
    ("M17 re-commission differently allowed", SRC, "            and not _same_commission(existing, new):\n", "            and False:\n"),
    ("M18 other address of an existing agent allowed", SRC,
     '        if not dm.same_address(existing.get("address"), address):\n', "        if False:\n"),
    ("M19 person-holds not checked", SRC, "        if _person_holds(ctx, deployment, held_by, row[\"kind\"], row[\"target\"], row[\"tier\"]) is not True:\n",
     "        if False:\n"),
    ("M20 unreadable seat counts as held", SRC, 'row["tier"]) is not True:', 'row["tier"]) is False:'),
    ("M21 namespace tier widened to actant", SRC, '"tier": "listener", "ends_at"', '"tier": "actant", "ends_at"'),
    ("M22 book tier narrowed to listener", SRC, '"tier": "actant", "ends_at"', '"tier": "listener", "ends_at"'),
    ("M23 digest not checked", SRC, "    if preview_digest not in accepted:\n", "    if False:\n"),
    ("M24 digest drops the plan", SRC, ', "plan": plan, "ends_at": ends}\n    digest', ', "ends_at": ends}\n    digest'),
    ("M25 digest drops the term", SRC, ', "plan": plan, "ends_at": ends}\n    digest', ', "plan": plan}\n    digest'),
    ("M26 digest drops the requester", SRC, '"requested_by": requested_by, "before": before,', '"before": before,'),
    ("M27 preview writes", SRC, '        return _out("preview", **base, **shown, digest=digest)',
     '        dm.file_agent_identity(db, new, signer=getattr(ctx, "signer", None), committed_at=stamp, anchor=False)\n'
     '        return _out("preview", **base, **shown, digest=digest)'),
    ("M28 re-confirm rewrites", SRC, "    if not unchanged:\n        signer", "    if True:\n        signer"),
    ("M29 anchor not pinned", SRC, "_pinned_anchor(db, root, signer=signer, now=stamp)", "db.anchor(signer=signer, committed_at=stamp)"),
    ("M30 existing created_at not kept", SRC, '(existing or {}).get("created_at") or stamp', "stamp"),
    ("M31 held seat gets no term", SRC, '            if tier == "listener":\n', "            if False:\n"),
    ("M32 actant-holder gets a term", SRC, '            elif tier:\n', "            elif False:\n"),
    ("M33 term ends_at not the commission's", SRC, 'row["target"], ends, set_by', 'row["target"], row["ends_at"] + "x", set_by'),
    ("M34 reason not bounded", SRC, "def _clip(value: Any, n: int = ECHO) -> str:\n    return str(value)[:n]",
     "def _clip(value: Any, n: int = ECHO) -> str:\n    return str(value)"),
    ("M35 requester spelled another way accepted as machine's own", SRC, "dm.same_address(requested_by, a) for a in own",
     "requested_by == a for a in own"),
    ("M36 agent address check dropped", SRC, '("requested_by", requested_by), ("address", address)):', '("requested_by", requested_by)):'),
    ("M37 list type check dropped", SRC, "        if lst is not None and (not isinstance(lst, list) or len(lst) > PLAN_MAX\n",
     "        if False and (not isinstance(lst, list) or len(lst) > PLAN_MAX\n"),
    ("M38 plan list bound off", SRC, "len(lst) > PLAN_MAX", "len(lst) > PLAN_MAX * 100"),
    ("M39 plan list bound off by one", SRC, "len(lst) > PLAN_MAX", "len(lst) >= PLAN_MAX"),
    # review round 1
    ("R01 caller's now sets the ceiling", SRC, "if end > host + timedelta", "if end > (caller or host) + timedelta"),
    ("R02 caller's now alone is the floor", SRC, "floor = max(host, caller) if caller is not None else host",
     "floor = caller if caller is not None else host"),
    ("R03 record stamped by the caller's now", SRC, "    stamp = _z(host)\n", "    stamp = _z(caller or host)\n"),
    ("R04 overflow not caught", SRC, "except (ValueError, OverflowError):", "except ValueError:"),
    ("R05 machine judged on one copy", SRC, "    mine = [r for r in merged if", "    mine = [r for r in records if"),
    ("R06 agent looked up by name on any machine", SRC,
     'r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and r.get("machine") == machine\n                     and r.get("agent") == agent)',
     'r.get("ytype") == dm.AGENT_IDENTITY_YTYPE\n                     and r.get("agent") == agent)'),
    ("R07 reports_to dropped", SRC, 'reports_to=(existing or {}).get("reports_to"),', ""),
    ("R08 another environment accepted", SRC, '        if existing.get("environment") != environment:\n', "        if False:\n"),
    ("R09 environment not in the sameness check", SRC, '"address", "environment", "responsible"', '"address", "responsible"'),
    ("R10 reports_to not in the sameness check", SRC, '"status", "reports_to", "role"', '"status", "role"'),
    ("R11 base58 screen dropped", SRC, "or core._BASE58_RUN_RE.search(text)\n                or _mixed_run", "\n                or _mixed_run"),
    ("R12 mixed-run screen dropped", SRC, "or _mixed_run(text) or", "or"),
    ("R13 mnemonic screen dropped", SRC, "or _b64ish(text) or chain_sleep.has_mnemonic(text) or", "or _b64ish(text) or"),
    ("R14 key-word screen dropped", SRC, "bool(_KEY_WORDS.search(text) or ", "bool("),
    ("R15 key-word screen case-sensitive", SRC, '    r"(?i)\\b(?:private', '    r"\\b(?:private'),
    ("R16 grouped-hex screen dropped", SRC, "or _HEX_RUN.search(squashed)\n                or core", "\n                or core"),
    ("R17 only purpose screened", SRC, '("agent", agent, True), ("environment", environment, False),\n                                ("handle", handle, False), ("role", role, False), ("purpose", purpose, False),\n                                ("capabilities", capabilities, False), ("listen_on", listen_on, False),\n                                ("work_on", work_on, False)):',
     '("purpose", purpose, False),):'),
    ("R18 key-shaped name echoed in base", SRC, 'return _clip(v) if not _key_material(v, name=True) else "[not shown]"',
     "return _clip(v)"),
    ("R19 failed term reported as done", SRC, 'elif st not in ("done", "unchanged"):', "elif False:"),
    ("R20 raising term escapes", SRC, "        except Exception as exc:  # noqa: BLE001\n            terms.append", "        except KeyboardInterrupt as exc:\n            terms.append"),
    ("R21 unread agent seat treated as none", SRC, "            elif tier is None:\n", "            elif False:\n"),
    ("R22 filing walls not run at preview", SRC, "            dm.check_new_agent(merged, new)\n", "            pass\n"),
    ("R23 machine address not checked at preview", SRC, '        if any(dm.same_address(address, a) for a in dm.machine_addresses_of(mrec)):\n', "        if False:\n"),
    ("R24 holdings read ignores the tier", SRC, 'return any(t == "actant" or (t and tier != "actant") for t in tiers)', "return any(tiers)"),
    ("R25 lookup error counts as held", SRC, "        return any(t == \"actant\" or (t and tier != \"actant\") for t in tiers)\n    except Exception:  # noqa: BLE001\n        return None",
     "        return any(t == \"actant\" or (t and tier != \"actant\") for t in tiers)\n    except Exception:  # noqa: BLE001\n        return True"),
    ("R26 book default answers True", SRC, '    if kind != "namespace":\n        return None', '    if kind != "namespace":\n        return True'),
    ("R27 root not counted as held", SRC, "+ [person]\n    plan", "\n    plan"),
    ("R28 every directory machine address counted as the person's", SRC,
     "held_by = list(dm.active_machine_addresses(merged, person)) + [person]",
     "held_by = [a for r in merged if r.get('ytype') == dm.MACHINE_YTYPE for a in dm.machine_addresses_of(r)] + [person]"),
    ("R29 set_by is the person", SRC, "set_by=_clip(requested_by, 80)", "set_by=person"),
    ("R30 empty digest is a confirm", SRC, "    if not preview_digest:\n", "    if preview_digest is None:\n"),
    ("R31 unchanged commission needs the new digest only", SRC,
     '    accepted = ((digest, digest_of({**view, "before": None}),\n                 digest_of({**view, "before": {k: None for k in dm.AGENT_COMMISSION_KEYS}}))',
     '    accepted = ((digest,)'),
    # follow-up after #1515
    ("F01 ECHO 480", SRC, "ECHO = 48 ", "ECHO = 480 "),
    ("F02 kept counted as failure", SRC, '                    if theirs is None or theirs > end:', "                    if True:"),
    ("F03 kept with a later end counted as fine", SRC, "                    if theirs is None or theirs > end:", "                    if False:"),
    ("F04 kept with unknown end counted as fine", SRC, "                    if theirs is None or theirs > end:", "                    if theirs is not None and theirs > end:"),
    ("F05 a refused term counted as success", SRC, 'elif st not in ("done", "unchanged"):', 'elif st not in ("done", "unchanged", "refused"):'),
    ("F06 colon dropped from the squash set", SRC, 'r"[\\s\\-_:,.;/]"', 'r"[\\s\\-_,.;/]"'),
    ("F07 slash dropped from the squash set", SRC, 'r"[\\s\\-_:,.;/]"', 'r"[\\s\\-_:,.;]"'),
    ("F08 semicolon dropped from the squash set", SRC, 'r"[\\s\\-_:,.;/]"', 'r"[\\s\\-_:,.]"'),
    ("F09 address error echoes the core's message", SRC, 'return refused(f"{label} is not a valid address")', "return refused(_clip(label + ' ' + str(value), 100))"),
    ("F10 invalid address shown in the answer", SRC, '            return "[not an address]"', "            return str(v)[:48]"),
    ("F11 machine only at /people/ passes preview", SRC, "    if not db.has_path(dm.machine_path(person, machine)):\n", "    if False:\n"),
    ("F12 retry digest of an all-None before not accepted", SRC, '                 digest_of({**view, "before": {k: None for k in dm.AGENT_COMMISSION_KEYS}}))', "                 digest)"),
    ("F13 bare seed word refused again", SRC, "seed[\\s_-]?(?:phrase|words)", "seed"),
    ("F14 machine screened again", SRC, '    for label, value, light in (("agent", agent, True),', '    for label, value, light in (("machine", machine, True), ("agent", agent, True),'),
    ("F15 any long alphanumeric run counts as mixed", SRC, "        if (any(c.isdigit() for c in run) and any(c.isalpha() for c in run)) or flips >= 4:", "        if True:"),
    ("F16 machine name echoed in a reason", SRC, "mname, aname = base[\"machine\"], base[\"agent\"]", "mname, aname = machine, agent"),
    # follow-up 2
    ("G01 case-flip threshold 5", SRC, "or flips >= 4:", "or flips >= 5:"),
    ("G02 case flips ignored", SRC, "or flips >= 4:", "or False:"),
    ("G03 'seed words' allowed", SRC, "seed[\\s_-]?(?:phrase|words)", "seed[\\s_-]?phrase"),
    ("G04 name screen drops grouped hex", SRC, "        return bool(_HEX_RUN.search(text) or _HEX_RUN.search(squashed) or _mixed_run(text)\n",
     "        return bool(_HEX_RUN.search(text) or _mixed_run(text)\n"),
    ("G05 agent gets the full screen", SRC, '(("agent", agent, True),', '(("agent", agent, False),'),
    ("G06 name screen drops the mixed run", SRC, "_HEX_RUN.search(squashed) or _mixed_run(text)\n                    or chain_sleep",
     "_HEX_RUN.search(squashed)\n                    or chain_sleep"),
    ("G07 kept_ends_at read from a cleared term", SRC, 'open_term = term if isinstance(term, dict) and term.get("status") == "open" else {}',
     "open_term = term if isinstance(term, dict) else {}"),
    ("G08 glued-phrase screen dropped (full)", SRC, "or chain_sleep.has_mnemonic(text) or _glued_mnemonic(text))\n    return", "or chain_sleep.has_mnemonic(text))\n    return") ,
    ("G09 glued-phrase screen dropped (name)", SRC, "                    or chain_sleep.has_mnemonic(text) or _glued_mnemonic(text))\n    return bool(_KEY_WORDS",
     "                    or chain_sleep.has_mnemonic(text))\n    return bool(_KEY_WORDS"),
    ("G10 base64 screen dropped", SRC, "or _b64ish(text) ", ""),
    ("G11 glued run needs 11 words", SRC, "if max(best) >= 12:", "if max(best) >= 11:"),
    ("G12 glued run needs 13 words", SRC, "if max(best) >= 12:", "if max(best) >= 13:"),
    ("G13 base64 needs no digit", SRC, "and any(c.isdigit() for c in run)) or flips >= 4):", ") or flips >= 4):"),
    ("G14 glued runs of 30 letters", SRC, 'r"[A-Za-z]{36,}"', 'r"[A-Za-z]{30,}"'),
    # follow-up 3
    ("H01 glued phrase must start at the run's start", SRC, "best = [0] * (len(run) + 1)", "best = [0] + [-1] * len(run)"),
    ("H02 words-only paths are base64 again", SRC, "            continue                                        # a URL or path made of words, not a secret\n", "            pass\n"),
    ("H03 every segment need not be wordlike", SRC, "if all(_WORDLIKE.match(seg)", "if any(_WORDLIKE.match(seg)"),
    ("H04 cleared reason is the ends-later one", SRC, 'if res.get("kept_status") == "cleared"', "if False"),
    # the exemption's shape (`_WORDLIKE`)
    ("E01 trailing digits capped at 3", SRC, "[0-9]{0,4}\\Z", "[0-9]{0,3}\\Z"),
    ("E01b trailing digits capped at 6", SRC, "[0-9]{0,4}\\Z", "[0-9]{0,6}\\Z"),
    ("E02 one-letter lowercase words", SRC, "[A-Z]?[a-z]{2,}|", "[A-Z]?[a-z]+|"),
    ("E03 two-letter capital words", SRC, "[A-Z]{3,}(?![a-z])", "[A-Z]{2,}(?![a-z])"),
    ("E04 lookahead dropped", SRC, "[A-Z]{3,}(?![a-z])", "[A-Z]{3,}"),
    ("E05 end anchor dropped", SRC, "[0-9]{0,4}\\Z\")", "[0-9]{0,4}\")"),
    ("E07 '+' not a separator", SRC, 're.split(r"[/+=]+", m.group(0))', 're.split(r"[/=]+", m.group(0))'),
    ("E08 match becomes search", SRC, "_WORDLIKE.match(seg)", "_WORDLIKE.search(seg)"),
    ("E09 digits allowed inside a segment", SRC, "(?:[A-Z]?[a-z]{2,}|[A-Z]{3,}(?![a-z]))+[0-9]{0,4}\\Z", "(?:[A-Z]?[a-z]{2,}[0-9]{0,4}|[A-Z]{3,}(?![a-z]))+[0-9]{0,4}\\Z"),
    ("I1 wired as a request kind", REQ, None, '\nREQUEST_KINDS = tuple(REQUEST_KINDS) + ("commission_agent",)\n'),
    ("I2 in arann LOCAL_TOOLS", ARANN, "LOCAL_TOOLS = frozenset({\n", 'LOCAL_TOOLS = frozenset({\n    "commission_agent",\n'),
]

#: Survivors that are EQUIVALENT (no observable behaviour changes), each with why. Anything else surviving fails the run.
EQUIVALENT = {
    "G14": "a BIP39 word has at least 3 letters, so twelve of them need a 36-letter run: a shorter run can never qualify",
    "M03": "the squashed copy of the text is searched for the same hex run, and squashing only joins more characters",
    "M35": "only a prefix-42 spelling passes the address check, so no other spelling of a key reaches the comparison",
    "R09": "a differing environment is refused before the sameness check runs, so it can only ever be equal there",
    "R10": "an existing agent's reports_to is carried into the new record, so it can only ever be equal there",
    "R23": "check_new_agent already refuses an address claimed by any machine of the directory; this is defence in depth",
    "M24": "the plan is a pure function of scope (in the record, in the digest) and ends_at (in the digest)",
    "M25": "ends_at is also carried by every plan row, which the digest covers",
    "M28": "mnem-core's file_agent_identity already writes nothing for an unchanged record and the anchor of an empty "
           "batch is None, so the `unchanged` guard only saves a directory read",
}


def run() -> int:
    env = {**os.environ, "PYTHONPATH": ":".join([".", "../content", "../physical", "../bootstrap", "../mnembook", "tests"])}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", TEST], cwd=ROOT,
                          env=env, capture_output=True, text=True).returncode


def main() -> int:
    if run() != 0:
        print("the unmutated source does not pass: fix that first")
        return 2
    survivors = []
    for name, f, old, new in MUTANTS:
        original = f.read_text()
        try:
            if old is None:
                f.write_text(original + new)
            elif original.count(old) != 1:
                print(f"!! {name}: the text to mutate occurs {original.count(old)} times (stale mutant)")
                survivors.append(name)
                continue
            else:
                f.write_text(original.replace(old, new))
            killed = run() != 0
        finally:
            f.write_text(original)
        print(("killed   " if killed else "SURVIVED ") + name)
        if not killed and name.split()[0] in EQUIVALENT:
            print(f"          equivalent: {EQUIVALENT[name.split()[0]]}")
        elif not killed:
            survivors.append(name)
    print(f"\n{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} killed or equivalent; unexplained survivors: "
          f"{survivors or 'none'}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())

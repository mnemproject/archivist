"""Mutation check for the 2026-12-15 decisions applied to P1a/P1b (no org root, the link only in the person's terminal, the
name rules, one slug one person, the lower-cased email). By hand, in the background (a killed run can leave a file mutated;
`mutlib` restores it on the next run):

    cd services/arann && python tests/mutants_p1d.py       # any python that can run the arann tests

Each mutant edits ONE place (restored in `finally`), runs the tests named for it and must be KILLED. Exit 0 only when the
unmutated source passes and every mutant is killed or explained in EQUIVALENT. `old` must occur exactly once.
"""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutlib  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SVC = ROOT.parent
FU = ROOT / "arann" / "firstuser.py"
CLI = ROOT / "arann" / "cli.py"
OS = ROOT / "arann" / "orgsetup.py"
PA = SVC / "custodian-toolbox" / "custodian_toolbox" / "org" / "person_add.py"
P1B = "tests/test_p1b_first_user.py"
PAT = "../custodian-toolbox/tests/test_org_person_add.py"
PEOPLE = "tests/test_org_people_setup.py"
PADD = "tests/test_org_person_add_cli.py"
OSET = "tests/test_org_setup.py"
BOTH = [P1B, PAT]

MUTANTS = [
    # ---- no org root ----
    ("root: the blank template's root is planned again", FU, '    bp["namespaces"] = [n for n in bp["namespaces"] if n["path"] != root and not n["path"].startswith(root + "/")]', "    pass", [P1B]),
    ("root: the root is dropped but the first default goes with it", FU, 'if n["path"] != root and not', 'if False and not', [P1B]),
    ("root: a child of the root is kept", FU, ' and not n["path"].startswith(root + "/")', "", [P1B]),
    ("root: the plan is built from the template with a root again", FU, "founding.propose_blueprint(_org_blueprint(name), call, ctx)", 'founding.propose("blank", call, root=name, ctx=ctx, archive=name)', [P1B]),
    ("root: the apply files the template's root again", FU, "founding.apply_blueprint(_org_blueprint(name), call, yes=True,", 'founding.apply_blueprint(founding.with_defaults(templates.instantiate(TEMPLATE, root=name), name), call, yes=True,', [P1B]),
    # ---- the link only in the person's own terminal ----
    ("link: a closed stdout counts as a terminal", CLI, "    except (AttributeError, ValueError):\n        return False", "    except (AttributeError, ValueError):\n        return True", [P1B]),
    ("link: every stdout counts as a terminal", CLI, "        return bool(sys.stdout.isatty())", "        return True", [P1B]),
    ("link: the sheet drops the own-terminal line", FU, "the intake link is printed once, only in YOUR OWN terminal", "the intake link is printed once", [P1B]),
    # ---- the email is lower-cased once ----
    ("email: not lower-cased", FU, 'person["email"].strip().lower() or None', 'person["email"].strip() or None', [P1B]),
    ("email: not stripped", FU, 'person["email"].strip().lower() or None', 'person["email"].lower() or None', [P1B]),
    ("email: a blank one stays a blank string", FU, 'person["email"].strip().lower() or None', 'person["email"].strip().lower()', [P1B]),
    ("email: the plan does not canonicalise", FU, "    name = check_name(deployment, existing)\n    person = _person(person)", "    name = check_name(deployment, existing)", [P1B]),
    ("email: the apply makes the person with the spelling typed", FU, "    person = _person(person)\n    p = propose(", "    p = propose(", [P1B]),
    # ---- the archive's name ----
    ("name: a single letter is allowed", FU, "    if len(name) < 2:", "    if False:", [P1B]),
    ("name: only an empty-looking name counts as single", FU, "    if len(name) < 2:", "    if len(name) < 1:", [P1B]),
    ("name: a two-letter name is refused", FU, "    if len(name) < 2:", "    if len(name) < 3:", [P1B]),
    ("name: symbols are not refused", FU, "    if any(ch in _SYMBOL_FOR for ch in name):", "    if False:", [P1B]),
    ("name: @ is not a symbol", FU, '"@": "a", ', "", [P1B]),
    ("name: $ is not a symbol", FU, '"$": "s", ', "", [P1B]),
    ("name: ! is not a symbol", FU, '"!": "il", ', "", [P1B]),
    ("name: | is not a symbol", FU, '"|": "il", ', "", [P1B]),
    ("name: + is not a symbol", FU, '"+": "t"}', "}", [P1B]),
    ("name: another script is not refused as such", FU, "    if not name.isascii():", "    if False:", [P1B]),
    ("name: only some non-ASCII is another script", FU, "    if not name.isascii():", "    if not name.isascii() and name.isalpha():", [P1B]),
    ("skeleton: hyphens are kept", FU, 'name.replace("-", "").translate', 'name.translate', [P1B]),
    ("skeleton: 0 is not o", FU, '"0": "o", ', '', [P1B]),
    ("skeleton: 1 is not l", FU, '"1": "l", ', '', [P1B]),
    ("skeleton: i is not l", FU, '"i": "l", ', '', [P1B]),
    ("skeleton: 3 is not e", FU, '"3": "e", ', '', [P1B]),
    ("skeleton: 4 is not a", FU, '"4": "a", ', '', [P1B]),
    ("skeleton: 5 is not s", FU, '"5": "s", ', '', [P1B]),
    ("skeleton: 7 is not t", FU, '"7": "t", ', '', [P1B]),
    ("skeleton: 8 is not b", FU, '"8": "b"})', '})', [P1B]),
    ("skeleton: rn is not m", FU, '.replace("rn", "m")', '', [P1B]),
    ("skeleton: vv is not w", FU, '.replace("vv", "w")', '', [P1B]),
    ("skeleton: 0 folds to the wrong letter", FU, '"0": "o"', '"0": "q"', [P1B]),
    ("skeleton: 8 folds to the wrong letter", FU, '"8": "b"', '"8": "x"', [P1B]),
    ("name: the skeleton is compared with a prefix, not equality", FU, "        if skeleton(word) == mine:", "        if skeleton(word).startswith(mine):", [P1B]),
    ("name: the skeleton is compared by containment", FU, "        if skeleton(word) == mine:", "        if mine in skeleton(word):", [P1B]),
    ("name: only the reserved words are looked-alike", FU, "for word in sorted((set(reserved) | set(existing)) - {name}):", "for word in sorted(set(reserved) - {name}):", [P1B]),
    ("name: only other deployments are looked-alike", FU, "for word in sorted((set(reserved) | set(existing)) - {name}):", "for word in sorted(set(existing) - {name}):", [P1B]),
    ("name: the deployment itself is a look-alike of itself", FU, "for word in sorted((set(reserved) | set(existing)) - {name}):", "for word in sorted((set(reserved) | set(existing))):", [P1B]),
    ("name: the look-alike check is not called", FU, "    _check_look_alike(name, existing, person_slug.RESERVED_SLUGS)", "    pass", [P1B]),
    ("name: the reserved words are not given to the look-alike check", FU, "_check_look_alike(name, existing, person_slug.RESERVED_SLUGS)", "_check_look_alike(name, existing, ())", [P1B]),
    ("name: the existing deployments are not given to the look-alike check", FU, "_check_look_alike(name, existing, person_slug.RESERVED_SLUGS)", "_check_look_alike(name, (), person_slug.RESERVED_SLUGS)", [P1B]),
    ("name: every name with a digit is refused again", FU, "    mine = skeleton(name)", "    if any(c.isdigit() for c in name):\n        raise FirstUserRefused('digits')\n    mine = skeleton(name)", [P1B]),
    # ---- begin offers no root ----
    ("begin: the first-user pointer is dropped", CLI, 'arann first-user plan {m.deployment} --name \\"<their name>', 'arann org plan {m.deployment} --template blank --name \\"<their name>', [OSET]),
    # ---- the link guard is shared ----
    ("guard: the helper never refuses", CLI, "    if makes_invite and not _stdout_is_terminal():", "    if False:", [P1B, PEOPLE, PADD]),
    ("guard: the helper refuses a terminal", CLI, "    if makes_invite and not _stdout_is_terminal():", "    if makes_invite and _stdout_is_terminal():", [P1B, PEOPLE, PADD]),
    ("guard: the helper refuses runs that make no invite", CLI, "    if makes_invite and not _stdout_is_terminal():", "    if not _stdout_is_terminal():", [P1B, PEOPLE, PADD]),
    ("guard: the one-person route is not guarded", CLI, '    if _refuse_link_to_a_pipe("org", state.get("invite")', '    if False and _refuse_link_to_a_pipe("org", state.get("invite")', [PADD]),
    ("guard: the one-person route ignores the folder", CLI, 'state.get("invite") != "done" and (state.get("folder") == "done" or', 'state.get("invite") != "done" and (True or', [PADD]),
    ("guard: the one-person route ignores an invite already made", CLI, 'state.get("invite") != "done" and (state.get("folder")', 'True and (state.get("folder")', [PADD]),
    ("guard: the one-person route never refuses an approval run", CLI, 'or bool(getattr(a, "approval", None)))):', 'or False)):', [PADD]),
    ("guard: the bulk route is not guarded", CLI, '    if _refuse_link_to_a_pipe("org", any(', '    if False and _refuse_link_to_a_pipe("org", any(', [PEOPLE]),
    ("guard: the bulk route refuses finished invites", CLI, 'st["id"].startswith("invite:") and st["state"] != _pl.EXISTS', 'st["id"].startswith("invite:")', [PEOPLE]),
    ("guard: the bulk route ignores the invites", CLI, 'any(st["id"].startswith("invite:") and', 'any(st["id"].startswith("person:") and', [PEOPLE]),
    ("guard: first-user is not guarded", CLI, '        if _refuse_link_to_a_pipe("first-user", fu.makes_invite(p)):', '        if False:', [P1B]),
    ("links: printed to a pipe at print time", CLI, '    if h["links"] and not _stdout_is_terminal():', '    if False:', [P1B, PEOPLE, PADD]),
    ("links: a terminal at print time is refused", CLI, '    if h["links"] and not _stdout_is_terminal():', '    if h["links"] and _stdout_is_terminal():', [P1B, PEOPLE, PADD]),
    ("links: refused even when there are none", CLI, '    if h["links"] and not _stdout_is_terminal():', '    if not _stdout_is_terminal():', [P1B, PEOPLE, PADD]),
    ("links: the refusal still drops the pending trail", CLI, '''"command again in your own terminal: it finds the invite and shows its link.", file=sys.stderr)\n        return''', '''"command again in your own terminal: it finds the invite and shows its link.", file=sys.stderr)\n        getattr(call, "release", lambda: None)()\n        return''', [P1B]),
    ("links: first-user prints the card without the helper", CLI, '    _show_links(cards, res, h, call, "first-user")', '    print("\\n" + cards.render_card(cards.step_card("handover", res, intake_base=h["intake"]))) if h["links"] else None', [P1B]),
    ("links: the one-person route prints without the helper", CLI, '    _show_links(cards, res, h, call, "org")\n    for w in res.get("warnings")', '    print("\\n" + cards.render_card(cards.step_card("handover", res, intake_base=h["intake"]))) if h["links"] else None\n    for w in res.get("warnings")', [PADD]),
    ("blocked: the CLI hint points at the org root again", CLI, 'arann first-user plan {m.deployment} --name {shlex.quote(a.add_person)}"', 'arann org plan {m.deployment} --template blank"', [PADD]),
    ("blocked: the planner hint points at the org plan again", PA, "(arann first-user plan <archive> --name <name>)", "(arann org plan)", BOTH),
    ("makes_invite: the parent only (not the folder)", FU, 'return state.get("folder") == "done" and state.get("invite") != "done"', 'return _parent_there(p["person_add"]) and state.get("invite") != "done"', [P1B]),
    ("makes_invite: the folder only", FU, 'return state.get("folder") == "done" and state.get("invite") != "done"', 'return state.get("folder") == "done"', [P1B]),
    # ---- two people, one slug ----
    ("slug: a slug filed for another is not refused", PA, "        if held == slug and status(held, owner)", "        if False and status(held, owner)", BOTH),
    ("slug: their own filed request is refused too", PA, ".get(\"status\") not in OPEN_STATUSES:      # not their own filed request", ".get(\"status\") not in ():", BOTH),
    ("slug: any slug is refused once something is filed", PA, "        if held == slug and status", "        if status", BOTH),
    ("slug: the read of the filed requests is not made", PA, '    for held, _rid in _pending(raw, parent):', '    for held, _rid in []:', BOTH),
    ("slug: the check runs before the legacy owner is adopted", PA, '    for held, _rid in _pending(raw, parent):                # two people', '    for held, _rid in _pending(raw, parent) if old == owner else []:                # two people', BOTH),
    ("slug: a folder under another parent counts", PA, 'and path.startswith(parent + "/")', 'and path.startswith("/")', BOTH),
    ("slug: a request of another kind counts", PA, '        if (r.get("kind") == "create_namespace" and r.get("status")', '        if (True and r.get("status")', BOTH),
    ("slug: a closed request counts", PA, 'r.get("status") in OPEN_STATUSES and path.startswith', 'True and path.startswith', BOTH),
    ("slug: a failed read is read as none filed (fails open)", PA, '        raise PersonAddRefused("cannot check the folder requests already filed', '        return []\n        raise PersonAddRefused("cannot check the folder requests already filed', BOTH),
    ("slug: only a KeyError is a failed read", PA, "    except Exception as exc:  # noqa: BLE001 — any failure", "    except KeyError as exc:  # noqa: BLE001 — any failure", BOTH),
    ("slug: an answer with no list is read as none filed", PA, '        if not isinstance(rows, list):\n            raise ValueError("no list of requests came back")', '        rows = rows or []', BOTH),
    ("slug: the adapter reads a failed run as none filed", OS, '            if not isinstance(out.get("requests"), list):', '            if False:', [P1B]),
    ("slug: the arann adapter does not serve the read", OS, '        if tool == "open_namespace_requests":', '        if tool == "open_namespace_requests_x":', [P1B]),
    ("slug: the adapter lists requests of every kind", OS, 'if isinstance(r, dict) and r.get("kind") == "create_namespace"]}', 'if isinstance(r, dict)]}', [P1B]),
    ("slug: the adapter drops the target", OS, '"target": r.get("target")}', '"target": None}', [P1B]),
]

#: name -> why no test can tell it from the original
EQUIVALENT = {
    "guard: the bulk route ignores the invites": "the bulk plan marks a person EXISTS only when that person's invite EXISTS (`people.py`, the `invite:` rule), and `ready` otherwise, so `person:` steps not EXISTS and `invite:` steps not EXISTS pick out the same runs",
    "root: the root is dropped but the first default goes with it": "the template holds the root alone, so dropping every template namespace and dropping only the root give the same empty list",
    "root: a child of the root is kept": "the `blank` template holds the root alone, so there is no child path to keep or drop; the clause guards a future template",
}


def run(tests):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(SVC / d) for d in (
        "arann", "custodian-toolbox", "physical", "content", "autoapprover", "bootstrap", "index", "mnembook")),
        PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore", *tests],
                       cwd=ROOT, env=env, capture_output=True, text=True)
    return r.returncode, r.stdout[-300:]


def main() -> int:
    mutlib.require_clean(ROOT)
    mutlib.install()
    for tests in ([P1B], BOTH, [PEOPLE, PADD, OSET]):
        rc, out = run(tests)
        if rc != 0:
            print(f"BASELINE FAILS: the unmutated source must pass first\n{out}")
            return 2
    survived = []
    for name, f, old, new, tests in MUTANTS:
        src = f.read_text()
        if src.count(old) != 1:
            print(f"ERROR {name}: `old` occurs {src.count(old)} times in {f.name}")
            return 2
        mutlib.remember(f)
        try:
            f.write_text(src.replace(old, new))
            rc, _ = run(tests)
        finally:
            f.write_text(src)
        status = "killed" if rc != 0 else ("EQUIVALENT: " + EQUIVALENT[name] if name in EQUIVALENT else "SURVIVED")
        print(f"{status:9} {name}")
        if status == "SURVIVED":
            survived.append(name)
    print(f"\n{len(MUTANTS) - len(survived)} of {len(MUTANTS)} killed or explained; {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())

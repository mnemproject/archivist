"""Mutation check for PT2 + MC2: `directory_edit_agent`, `directory_edit_machine` and the description carried by
`register_machine` (run by hand; not collected by pytest).

    cd services/custodian-toolbox && python tests/mutants_machine_agent_edit.py     # the interpreter must have mnem-core 0.23.0

Each mutant edits ONE wall in `custodian_toolbox/tools/machine_agent_edit.py` (or the `good_at` line of
`tools/machines.py`), in place and restored in `finally`, runs `tests/test_machine_agent_edit.py` and must be KILLED (at
least one failure). Exit 0 only when the unmutated source passes and every mutant is killed or listed EQUIVALENT with
a reason.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "custodian_toolbox" / "tools" / "machine_agent_edit.py"
MAC = ROOT / "custodian_toolbox" / "tools" / "machines.py"
TEST = "tests/test_machine_agent_edit.py"

#: (name, file, old, new); `old` None appends `new` to the file.
MUTANTS = [
    ("M01 agent may change commissioned_by", SRC, 'AGENT_EDITABLE = ("role", "purpose", "scope", "capabilities")', 'AGENT_EDITABLE = ("role", "purpose", "scope", "capabilities", "commissioned_by")'),
    ("M02 agent may change its status", SRC, 'AGENT_EDITABLE = ("role", "purpose", "scope", "capabilities")', 'AGENT_EDITABLE = ("role", "purpose", "scope", "capabilities", "status")'),
    ("M03 machine may change its status", SRC, 'MACHINE_EDITABLE = ("good_at",)', 'MACHINE_EDITABLE = ("good_at", "status")'),
    ("M04 closed-field check dropped", SRC, "    if closed:\n", "    if False:\n"),
    ("M05 empty change allowed", SRC, "    if not isinstance(changes, dict) or not changes:\n", "    if not isinstance(changes, dict):\n"),
    ("M06 non-text field names allowed", SRC, "    if not all(isinstance(k, str) for k in changes):\n", "    if False:\n"),
    ("M07 description screen dropped on edit", SRC, "            why = dm.description_refusal(value)\n", "            why = None\n"),
    ("M08 screen skipped for non-empty", SRC, '        if value is not None and value != "":\n', "        if False:\n"),
    ("M09 agent may edit itself", SRC, "    if any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):\n", "    if False:\n"),
    ("M10 agent's own address not in own list", SRC, "        own = [rec.get(\"address\")] if rec else []\n", "        own = []\n"),
    ("M11 agent's machine addresses not in own list", SRC, "            own += dm.machine_addresses_of(mrec)\n", "            pass\n"),
    ("M12 machine may edit itself", SRC, "        own = dm.machine_addresses_of(rec) if rec else []\n", "        own = []\n"),
    ("M13 any requester allowed", SRC, "    if not dm.may_add_machine_address(records, requested_by, person):\n", "    if False:\n"),
    ("M14 headless/retired requester allowed", SRC, "    if listed and not machine_seat.is_interactive_address(merged, requested_by):\n", "    if False:\n"),
    ("M15 requester judged on one copy", SRC, "    listed = any(dm.same_address(requested_by, a) for r in merged if", "    listed = any(dm.same_address(requested_by, a) for r in records if"),
    ("M16 retired record editable", SRC, '    if rec.get("status") != "active":\n', "    if False:\n"),
    ("M17 uncommissioned agent editable", SRC, "    if is_agent and not all(k in rec for k in dm.AGENT_COMMISSION_KEYS):\n", "    if False:\n"),
    ("M18 agent found on any machine", SRC, 'r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and r.get("machine") == machine\n                    and r.get("agent") == agent)', 'r.get("ytype") == dm.AGENT_IDENTITY_YTYPE\n                    and r.get("agent") == agent)'),
    ("M19 unknown record routed as written", SRC, "    if rec is None:\n", "    if False:\n"),
    ("M20 builder walls not run on the edit", SRC, "        new = dm._rebuilt(new)", "        pass"),
    ("M21 empty value does not clear", SRC, "            if v is None or v == \"\":\n", "            if v is None:\n"),
    ("M22 digest not checked", SRC, "    if preview_digest != digest:\n", "    if False:\n"),
    ("M23 empty digest is a confirm", SRC, "    if not preview_digest:\n", "    if preview_digest is None:\n"),
    ("M24 digest drops requester", SRC, '**base, "requested_by": requested_by,', "**base,"),
    ("M25 digest drops the after", SRC, '"before": _view(current, editable), "after": _view(new, editable)}', '"before": _view(current, editable)}'),
    ("M26 digest drops the tool name", SRC, 'view = {"tool": tool_name, **base,', "view = {**base,"),
    ("M27 preview writes", SRC, "    if not preview_digest:\n        return _out(tool_name, \"preview\"", "    if not preview_digest:\n        dm.file_machine(db, new, signer=getattr(ctx, 'signer', None), committed_at=now or _now_iso(), anchor=False) if not is_agent else None\n        return _out(tool_name, \"preview\""),
    ("M28 unchanged re-confirm writes", SRC, "    if unchanged:\n        return _out(tool_name, \"done\"", "    if False:\n        return _out(tool_name, \"done\""),
    ("M29 anchor not pinned", SRC, "_pinned_anchor(db, root, signer=signer, now=stamp)", "db.anchor(signer=signer, committed_at=stamp)"),
    ("M30 each copy anchored on its own", SRC, "committed_at=stamp,\n                                                                   anchor=False)", "committed_at=stamp)"),
    ("M31 pinned to a root it did not read", SRC, '        db, root = _settled(lambda: directory_book(getattr(ctx.stack, "raw", ctx.stack), deployment))\n', '        db = directory_book(getattr(ctx.stack, "raw", ctx.stack), deployment)\n        root = db.archiver.mnembook.channel_custodian_metadata(db.channel_id) or ""\n'),
    ("M32 failed write reported done", SRC, '        return _out(tool_name, "failed", anchor_failure(', '        return _out(tool_name, "done", anchor_failure('),
    ("M33 directory unavailable written through", SRC, '        return refused(str(exc), "routed")\n    except Exception as exc:  # noqa: BLE001\n        return refused(f"the directory could not be read', '        return refused(str(exc), "routed")\n    except KeyboardInterrupt as exc:  # noqa: BLE001\n        return refused(f"the directory could not be read'),
    ("M34 refusal reason unbounded", SRC, "    return str(value)[:n]", "    return str(value)"),
    ("M35 legacy machine not upgraded", SRC, "dm.upgrade_machine(rec) if (not is_agent and dm.is_legacy_machine(rec)) else rec", "rec"),
    ("M36 requester address not validated", SRC, '        dm._address(requested_by, "requested_by")\n', "        pass\n"),
    ("M37 person not validated", SRC, '        dm._address(person, "person")\n', "        pass\n"),
    ("M38 machine name not checked", SRC, "        dm.check_name(machine)\n", "        pass\n"),
    ("M39 agent name not checked", SRC, '            dm.check_name(agent, "agent")\n', "            pass\n"),
    ("M40 closed-field reason echoes unbounded keys", SRC, "{_clip(k, 40)}: {CLOSED_BECAUSE", "{k}: {CLOSED_BECAUSE"),
    ("M41 tool not registered", SRC, '@tool(EDIT_AGENT)\n', ""),
    ("X1 self-check only at preview", SRC, "    if any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):\n", "    if not preview_digest and any(dm.same_address(requested_by, a) for a in own if isinstance(a, str)):\n"),
    ("X7 unchanged answered before the digest is checked", SRC, "    if preview_digest != digest:\n        return refused(\"this record changed, or this is not the edit that was previewed; preview it again\")\n    if unchanged:", "    if unchanged:"),
    # MC2: the description from the registration bundle
    ("D01 bundle description dropped", MAC, '                                good_at=bundle.get("good_at"),      # MC2: the person\'s own words, walled by MC1\n', ""),
    ("D02 bundle description replaced by the request param", MAC, 'good_at=bundle.get("good_at"),', 'good_at=params.get("good_at"),'),
]

#: Survivors that are EQUIVALENT (no observable behaviour changes), each with why.
EQUIVALENT = {
    "M26": "the agent view carries an `agent` key and the machine view does not, so the two tools never share a digest",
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

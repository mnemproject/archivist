"""Mutation check for SA1/SA2 (run by hand; not collected by pytest).

    cd services/physical && python tests/mutants_custodian_agent.py

Each mutant edits ONE line of `physical/custodian_agent.py` or `physical/custodian_agent_report.py` (in place,
restored in `finally`), runs the SA1/SA2 test files and must be KILLED (at least one failure). A survivor is a rule
nobody tests; an EQUIVALENT mutant is listed with the reason it cannot change behaviour and is not run.
Exit 0 only when every mutant is killed (and the unmutated source passes).
"""
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
SRCS = {"core": PKG / "physical" / "custodian_agent.py", "report": PKG / "physical" / "custodian_agent_report.py"}
TESTS = ["tests/test_custodian_agent.py", "tests/test_custodian_agent_report.py"]
NEVER = '(?!x)x'

MUTANTS = [
    # ---- core: the cross-check
    ("C01 reject rule ignored", "core", 'if policy is not None and policy.get("effect") == "reject":', 'if False:'),
    ("C02 reject reported as covered", "core", 'Finding(item, REJECT_MATCHED, str(policy.get("uuid")), "policy", ())',
     'Finding(item, COVERED_PENDING, str(policy.get("uuid")), "policy", ())'),
    ("C03 policy allow ignored", "core", 'if policy is not None and policy.get("effect") == "allow":', 'if False:'),
    ("C04 standing rule ignored", "core", 'if standing.rule is not None:', 'if False:'),
    ("C05 any policy effect covers", "core", 'if policy is not None and policy.get("effect") == "allow":', 'if policy is not None:'),
    ("C06 request params dropped", "core", '"params": dict(item.params) if isinstance(item.params, dict) else {}}',
     '"params": {}}'),
    ("C07 request target dropped", "core", 'if item.target is not None:', 'if False:'),
    ("C08 principal ids ignored", "core", 'if isinstance(extra, (set, frozenset, list, tuple)):', 'if False:'),
    ("C09 today ignores the override", "core",
     'return rules.today if isinstance(rules.today, str) and rules.today else (rules.now or "")[:10]',
     'return (rules.now or "")[:10]'),
    ("C10 a crashing standing matcher covers", "core", 'return Finding(item, UNCOVERED, None, None, (f"could not',
     'return Finding(item, COVERED_PENDING, None, None, (f"could not'),
    ("C11 a crashing policy matcher allows", "core",
     'except Exception:  # noqa: BLE001 — a rule the matcher cannot read covers nothing\n        return None',
     'except Exception:  # noqa: BLE001\n        return {"effect": "allow", "uuid": "x"}'),
    ("C12 every item filed as uncovered", "core", 'bins[finding.verdict].append(finding)', 'bins[UNCOVERED].append(finding)'),
    ("C13 refusal reasons dropped", "core",
     'reasons = tuple(r for _, r in standing.by_rule) or ((standing.reason,) if standing.reason else ())', 'reasons = ()'),
    ("C14 total ignores reject bin", "core",
     'return len(self.covered_pending) + len(self.uncovered) + len(self.reject_matched)',
     'return len(self.covered_pending) + len(self.uncovered)'),
    ("C15 standing cover reported as a policy", "core", '"standing", ())',
     '"policy", ())'),
    ("C16 item status is not pending", "core", '"status": "pending",', '"status": "approved",'),
    ("C17 non-dict policies not filtered", "core", 'policies = [p for p in rules.policies if isinstance(p, dict)]',
     'policies = list(rules.policies)'),
    ("C22 no usable date still lets policies cover", "core", 'if not policies or not _DAY_RE.match(_day(rules)):', 'if not policies:'),
    ("C23 raw records not coerced", "core", 'item = raw if isinstance(raw, InboxItem) else InboxItem.from_record(raw)', 'item = raw'),
    ("C24 card text used as the target when none", "core", 'if item.target is not None:\n        req["target"] = item.target',
     'req["target"] = item.target if item.target is not None else item.card_text'),
    # ---- core: the input
    ("C18 an id-less record accepted", "core", 'if not isinstance(rid, str) or not rid.strip():', 'if False:'),
    ("C19 params aliased, not copied", "core", 'params=dict(params) if isinstance(params, dict) else None)',
     'params=params if isinstance(params, dict) else None)'),
    ("C20 the fixtures source hands out its own list", "core", 'return list(self._items)', 'return self._items'),
    ("C21 a non-string kind kept", "core", 'return value if isinstance(value, str) else ""', 'return value'),
    # ---- report: silence on zero items, shapes
    ("R01 a digest on zero items", "report", 'if result.total == 0:\n        return None\n    withheld', 'if False:\n        return None\n    withheld'),
    ("R02 a quiet report on zero items", "report", 'if result.total == 0:\n        return None\n    refusals: list = []',
     'if False:\n        return None\n    refusals: list = []'),
    ("R03 text output on None", "report", 'if report is None:\n        return ""\n    kind = report.get("kind")',
     'if report is None:\n        return "nothing\\n"\n    kind = report.get("kind")'),
    ("R04 json output on None", "report", 'return "" if report is None else json.dumps(', 'return "{}" if report is None else json.dumps('),
    ("R05 archive need not be named", "report", 'if not isinstance(name, str) or not _ARCHIVE_RE.match(name):', 'if False:'),
    ("R06 a refused run with no reason says nothing", "report", 'or [WITHHELD]}', 'or []}'),
    ("R07 refusal reasons not scrubbed", "report", 's = _try(r, REASON_LIMIT)\n        shown.append', 's = r\n        shown.append'),
    ("R08 rule uuids repeated", "report", 'if uuid and uuid not in rule_uuids[verdict]:', 'if uuid:'),
    ("R09 join links as plain inbox links", "report", 'if kind == "join_seat" else', 'if False else'),
    ("R10 any id may make a link", "report", '_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}\\Z")', '_ID_RE = re.compile(r"^.+\\Z")'),
    ("R11 key-shaped ids may make a link", "report", ' or _try(item_id, 64) != item_id:\n        return None', ':\n        return None'),
    ("R12 the kind is echoed unchecked", "report", 'return value if isinstance(value, str) and _KIND_RE.match(value) else "unknown"', 'return value'),
    ("R13 the rule uuid is echoed unchecked", "report", 'return value if value is None or _UUID_RE.match(value) else WITHHELD', 'return value'),
    ("R14 any string is a time", "report", 'return value if isinstance(value, str) and _TIME_RE.match(value) else None',
     'return value if isinstance(value, str) else None'),
    ("R15 requester not scrubbed", "report", 'requester = _try(item.requester, 80)', 'requester = item.requester'),
    ("R16 a withheld card is not recorded", "report", 'refusals.append({"id": entry["id"], "what": "card text withheld by the scrub"})', 'pass'),
    ("R17 refusal reasons not scrubbed", "report", 'shown = _try(r, REASON_LIMIT)\n            reasons.append', 'shown = r\n            reasons.append'),
    ("R18 the quiet report reads card text", "report", 'e = _entry(f, refusals, card=False)', 'e = _entry(f, refusals, card=True)'),
    ("R19 card cut dropped", "report", 'CARD_LIMIT = 300', 'CARD_LIMIT = 30000'),
    ("R20 last run text changed", "report", "'never recorded'", "'unknown'"),
    # ---- report: the scrub
    ("S01 PEM not refused", "report", '("a PEM block", re.compile(r"-----BEGIN [A-Z ]*-----")),', ''),
    ("S02 bearer token not refused", "report", '("a bearer token", re.compile(r"(?i)\\bbearer\\s+\\S{8,}")),', ''),
    ("S03 ya29 token not refused", "report", 'ya29\\.[\\w.-]+|', ''),
    ("S04 jwt not refused", "report", 'eyJ[\\w-]{8,}\\.[\\w.-]+|', ''),
    ("S05 mnk_ key not refused", "report", 'mnk_[A-Za-z0-9_-]{6,}|', ''),
    ("S06 sk- key not refused", "report", '|sk-[A-Za-z0-9_-]{16,}', ''),
    ("S07 github token not refused", "report", 'gh[pousr]_[A-Za-z0-9]{20,}|', ''),
    ("S08 google api key not refused", "report", '|AIza[\\w-]{20,}', ''),
    ("S09 hex key material not refused", "report", '("hex key material", re.compile(r"(?i)\\b(?:0x)?[0-9a-f]{32,}\\b")),', ''),
    ("S10 secret assignment not refused", "report", 'credential|seed|mnemonic)[\\w-]*\\s*[=:]\\s*\\S+")),', 'credential|seed|mnemonic)[\\w-]*\\s*[=:]\\s*(?!)")),'),
    ("S11 private key assignment not refused", "report", 'private[_ -]?key|', ''),
    ("S12 passphrase assignment not refused", "report", 'passphrase|', ''),
    ("S13 credential assignment not refused", "report", 'credential|seed', 'seed'),
    ("S14 recovery words not refused", "report", '("recovery words", re.compile(r"(?i)\\b(?:mnemonic|seed\\s+phrase|recovery\\s+(?:words|phrase)|secret\\s+phrase)\\b")),', ''),
    ("S15 derivation path not refused", "report", '("a derivation path", re.compile(r"(?:^|\\s)//[A-Za-z0-9]+(?://[A-Za-z0-9]+)*(?:///\\S+)?(?=\\s|$)")),', ''),
    ("S16 sealed body marker not refused", "report", 'r"(?i)[\\"\']?\\b(?:sealed(?:_body)?|ciphertext|wrapped_key|nonce|enc_body)\\b[\\"\']?\\s*[=:]"', 'r"(?!x)x"'),
    ("S17 opaque blobs not refused", "report", 'if _opaque_blob(clean):', 'if False:'),
    ("S18 a single-class run is a blob", "report", 'if sum(classes) >= 2 or', 'if sum(classes) >= 1 or'),
    ("S19 uuids are blobs", "report", '_UUID_ANY.sub(" ", text)', 'text'),
    ("S20 only the first 300 characters are tested", "report", 'if rx.search(clean):', 'if rx.search(clean[:300]):'),
    ("S21 non-text accepted", "report", 'if not isinstance(text, str):\n        raise ScrubRefusal("not text")', 'if False:\n        raise ScrubRefusal("not text")'),
    ("S22b bidi and zero-width controls kept", "report", '\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ufeff', ''),
    ("S22 control characters kept", "report", '_CONTROL.sub(" ", shorten_address(text))', 'shorten_address(text)'),
    ("S23 addresses not shortened before the test", "report", 'clean = " ".join(_CONTROL.sub(" ", shorten_address(text)).split())',
     'clean = " ".join(_CONTROL.sub(" ", text).split())'),
    ("S24 address shortening off by one", "report", 'm.group(0)[:6] + "…"', 'm.group(0)[:7] + "…"'),
    ("S25 final guard off", "report", '    for text in _walk_strings(report):\n        scrub(text)', '    return'),
    ("S26 final guard skips dict keys", "report", '            yield from _walk_strings(k)\n', ''),
    ("S27 final guard skips lists", "report", 'elif isinstance(value, (list, tuple)):', 'elif False:'),
]


def run():
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS],
                          cwd=PKG, capture_output=True, text=True)


def main() -> int:
    originals = {k: p.read_text() for k, p in SRCS.items()}
    survivors, bad = [], 0
    try:
        if run().returncode != 0:
            print("the unmutated source does not pass: fix that first")
            return 2
        for name, which, old, new in MUTANTS:
            text = originals[which]
            if text.count(old) != 1:
                print(f"BAD MUTANT (pattern found {text.count(old)}x): {name}")
                bad += 1
                continue
            SRCS[which].write_text(text.replace(old, new))
            killed = run().returncode != 0
            SRCS[which].write_text(text)
            print(("killed   " if killed else "SURVIVED ") + name)
            if not killed:
                survivors.append(name)
    finally:
        for k, p in SRCS.items():
            p.write_text(originals[k])
    print(f"\n{len(MUTANTS) - len(survivors) - bad}/{len(MUTANTS)} killed, {len(survivors)} survived, {bad} bad")
    return 1 if survivors or bad else 0


if __name__ == "__main__":
    sys.exit(main())

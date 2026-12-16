"""SA2: the digest and the quiet report for the scheduled custodian agent (plan §5B.4 steps 4 and 5, row SA2).

Input is the `CrossCheck` that `custodian_agent` (SA1) produced; output is plain dicts plus a text and a JSON
rendering. PURE: no network, no clock (`run_at` is the caller's), no file, no key, and nothing here signs, approves
or files anything.

  digest(...)        for the person: counts first, then each uncovered card with its deep link, then the faults
                     (covered but still pending) and the reject matches. None on zero items.
  quiet_report(...)  for the run record and the Room banner: counts, rule uuids and refusals only, never card text.
                     None on zero items (SA5's run record carries the zero-count run on its own).
  refusal_report(...) a run that could not start (step 1 refused) says why. It is the one report that is not
                     silent on zero items, because a refused run is itself news.
  render_text / render_json   None renders as the empty string: NO output.

THE SCRUB. Everything that leaves this module passes `scrub`. It REFUSES (raises `ScrubRefusal`) a string that is
key-shaped (hex or base64 runs, PEM blocks, JWTs and bearer tokens, `mnk_` console keys, `name=value` secrets, the
words "mnemonic" or "seed phrase") or that looks like a sealed body (an envelope with ciphertext fields, a long
opaque blob). The builders turn a refusal on one card or reason into "[withheld]" plus a refusal line naming only the
item id, so one bad card never takes the digest down and never leaks. A final pass over the finished output refuses
the whole report if anything slipped past. Public SS58 addresses are shortened (`5Grwva…GKutQY`), not refused.
Heuristics are conservative: a withheld card is the safe failure. An unlabelled run of recovery words in prose is NOT
detected (it cannot be told from prose); a sealed body cannot enter at all because `InboxItem.from_record` drops it.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from .custodian_agent import COVERED_PENDING, REJECT_MATCHED, UNCOVERED, CrossCheck, Finding

CARD_LIMIT = 300
REASON_LIMIT = 240
WITHHELD = "[withheld]"

_ARCHIVE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}\Z")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z")
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?\Z")
_UUID_ANY = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SS58 = re.compile(r"\b5[1-9A-HJ-NP-Za-km-z]{46,47}\b")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")

# (name, pattern): each names WHAT matched, never the matched text.
_KEY_SHAPES = (
    ("a PEM block", re.compile(r"-----BEGIN [A-Z ]*-----")),
    ("a bearer token", re.compile(r"(?i)\bbearer\s+\S{8,}")),
    ("a token", re.compile(r"\b(?:ya29\.[\w.-]+|eyJ[\w-]{8,}\.[\w.-]+|mnk_[A-Za-z0-9_-]{6,}|sk-[A-Za-z0-9_-]{16,}|"
                           r"gh[pousr]_[A-Za-z0-9]{20,}|AIza[\w-]{20,})")),
    ("hex key material", re.compile(r"(?i)\b(?:0x)?[0-9a-f]{32,}\b")),
    ("a secret assignment", re.compile(r"(?i)\b[\w-]*(?:token|secret|password|passwd|passphrase|private[_ -]?key|api[_ -]?key|"
                                       r"credential|seed|mnemonic)[\w-]*\s*[=:]\s*\S+")),
    ("recovery words", re.compile(r"(?i)\b(?:mnemonic|seed\s+phrase|recovery\s+(?:words|phrase)|secret\s+phrase)\b")),
    ("a derivation path", re.compile(r"(?:^|\s)//[A-Za-z0-9]+(?://[A-Za-z0-9]+)*(?:///\S+)?(?=\s|$)")),
    ("a sealed body", re.compile(r"(?i)[\"']?\b(?:sealed(?:_body)?|ciphertext|wrapped_key|nonce|enc_body)\b[\"']?\s*[=:]")),
)
_OPAQUE = re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}")


class ScrubRefusal(ValueError):
    """The text is key-shaped or a sealed body. The message names the kind of thing, never the text."""


def _opaque_blob(text: str) -> bool:
    """A long base64-ish run that mixes character classes. Plain lowercase-and-hyphen names (a long book name) are
    not blobs, and neither are UUIDs (ids and rule uuids are shown on purpose); anything with a digit or mixed case in 32+ characters is, and is refused."""
    for m in _OPAQUE.finditer(_UUID_ANY.sub(" ", text)):
        run = m.group(0)
        classes = (any(c.islower() for c in run), any(c.isupper() for c in run), any(c.isdigit() for c in run))
        if sum(classes) >= 2 or "=" in run or "+" in run or "/" in run:
            return True
    return False


def shorten_address(text: str) -> str:
    """Public SS58 addresses are shown as `first6…last6`."""
    return _SS58.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-6:], text)


def scrub(text: Any, limit: Optional[int] = None) -> str:
    """The text, cleaned for display, or `ScrubRefusal`. Order matters: addresses are shortened first (they are
    public and would otherwise look like a blob), then the whole text is tested, then it is cut to `limit`, so a
    secret can never survive by sitting past the cut."""
    if not isinstance(text, str):
        raise ScrubRefusal("not text")
    clean = " ".join(_CONTROL.sub(" ", shorten_address(text)).split())
    for name, rx in _KEY_SHAPES:
        if rx.search(clean):
            raise ScrubRefusal(f"looks like {name}")
    if _opaque_blob(clean):
        raise ScrubRefusal("looks like a sealed body or an opaque secret")
    if limit is not None and len(clean) > limit:
        clean = clean[:limit - 1].rstrip() + "…"
    return clean


def _try(text: Any, limit: int) -> Optional[str]:
    try:
        return scrub(text, limit)
    except ScrubRefusal:
        return None


def _archive(name: Any) -> str:
    if not isinstance(name, str) or not _ARCHIVE_RE.match(name):
        raise ValueError("the archive must be named, in lowercase letters, digits and hyphens")
    return name


def _when(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _TIME_RE.match(value) else None


def link_for(kind: str, item_id: str) -> Optional[str]:
    """The deep link (plan §5.4): `/inbox/<uuid>`, `/inbox/join/<uuid>` for a join. None when the id is not a safe
    path segment (never build a link out of an unsafe id)."""
    if not isinstance(item_id, str) or not _ID_RE.match(item_id) or _try(item_id, 64) != item_id:
        return None
    return f"/inbox/join/{item_id}" if kind == "join_seat" else f"/inbox/{item_id}"


def _safe_id(item_id: str) -> str:
    return item_id if isinstance(item_id, str) and _ID_RE.match(item_id) and _try(item_id, 64) == item_id else WITHHELD


def _kind(value: str) -> str:
    return value if isinstance(value, str) and _KIND_RE.match(value) else "unknown"


def _rule(value: Optional[str]) -> Optional[str]:
    return value if value is None or _UUID_RE.match(value) else WITHHELD


def _entry(f: Finding, refusals: list, *, card: bool) -> dict:
    item = f.item
    entry = {"id": _safe_id(item.id), "kind": _kind(item.kind), "created": _when(item.created)}
    requester = _try(item.requester, 80)
    entry["requester"] = requester if requester else WITHHELD
    if entry["id"] == WITHHELD:
        refusals.append({"id": WITHHELD, "what": "item id withheld: not a safe identifier"})
    entry["link"] = link_for(item.kind, item.id)
    if f.verdict != UNCOVERED:
        entry["rule_uuid"] = _rule(f.rule_uuid)
        entry["rule_kind"] = f.rule_kind if f.rule_kind in ("standing", "policy") else None
    if card:
        shown = _try(item.card_text, CARD_LIMIT)
        entry["card_text"] = shown if shown is not None else None
        if shown is None:
            refusals.append({"id": entry["id"], "what": "card text withheld by the scrub"})
    if f.verdict == UNCOVERED:
        reasons = []
        for r in f.reasons:
            shown = _try(r, REASON_LIMIT)
            reasons.append(shown if shown is not None else WITHHELD)
            if shown is None:
                refusals.append({"id": entry["id"], "what": "a refusal reason withheld by the scrub"})
        entry["reasons"] = reasons
    return entry


def _counts(result: CrossCheck) -> dict:
    return result.counts()


def digest(result: CrossCheck, *, archive: str, run_at: str, last_run: Optional[str] = None) -> Optional[dict]:
    """The person's digest, or None when there is nothing pending. `run_at` and `last_run` are the caller's
    `YYYY-MM-DDTHH:MM:SSZ` strings (the digest says when the agent last ran, plan §5B.1)."""
    name = _archive(archive)
    if result.total == 0:
        return None
    withheld: list = []
    out = {"kind": "digest", "archive": name, "run_at": _when(run_at), "last_run": _when(last_run),
           "counts": _counts(result),
           "uncovered": [_entry(f, withheld, card=True) for f in result.uncovered],
           "covered_pending": [_entry(f, withheld, card=True) for f in result.covered_pending],
           "reject_matched": [_entry(f, withheld, card=True) for f in result.reject_matched],
           "withheld": withheld}
    _final_guard(out)
    return out


def quiet_report(result: CrossCheck, *, archive: str, run_at: str) -> Optional[dict]:
    """Counts, rule uuids and refusals only: no card text, no requester. None on zero items."""
    name = _archive(archive)
    if result.total == 0:
        return None
    refusals: list = []
    rule_uuids = {COVERED_PENDING: [], REJECT_MATCHED: []}
    for verdict, bin_ in ((COVERED_PENDING, result.covered_pending), (REJECT_MATCHED, result.reject_matched)):
        for f in bin_:
            uuid = _rule(f.rule_uuid)
            if uuid and uuid not in rule_uuids[verdict]:
                rule_uuids[verdict].append(uuid)
    for f in result.uncovered:
        e = _entry(f, refusals, card=False)
        refusals.append({"id": e["id"], "what": "no rule covers it", "reasons": e["reasons"]})
    out = {"kind": "quiet_report", "archive": name, "run_at": _when(run_at), "counts": _counts(result),
           "rule_uuids": rule_uuids, "refusals": refusals}
    _final_guard(out)
    return out


def refusal_report(*, archive: str, run_at: str, reasons: Any) -> dict:
    """A run that refused to start (the environment check failed): the reasons, scrubbed, always reported."""
    name = _archive(archive)
    shown = []
    for r in (reasons if isinstance(reasons, (list, tuple)) else [reasons]):
        s = _try(r, REASON_LIMIT)
        shown.append(s if s is not None else WITHHELD)
    out = {"kind": "run_refused", "archive": name, "run_at": _when(run_at), "refusals": shown or [WITHHELD]}
    _final_guard(out)
    return out


def _final_guard(report: dict) -> None:
    """Defence in depth: the finished report, as it will be written, must pass the scrub as a whole. Structural
    punctuation is fine; anything key-shaped that slipped through refuses the whole report."""
    for text in _walk_strings(report):
        scrub(text)


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _walk_strings(k)
            yield from _walk_strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _walk_strings(v)


def render_json(report: Optional[dict]) -> str:
    """Stable JSON (sorted keys, two-space indent, trailing newline); None renders as ''."""
    return "" if report is None else json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def render_text(report: Optional[dict]) -> str:
    """Plain text for the terminal, the browser pane or a banner; None renders as ''."""
    if report is None:
        return ""
    kind = report.get("kind")
    lines: list = []
    if kind == "run_refused":
        lines.append(f"Custodian agent for {report['archive']} did not run ({report['run_at']}).")
        lines.extend(f"- {r}" for r in report["refusals"])
        return "\n".join(lines) + "\n"
    c = report["counts"]
    summary = (f"{_plural(c['total'], 'pending item', 'pending items')}: {c[UNCOVERED]} for you, "
               f"{c[COVERED_PENDING]} covered but still pending, {c[REJECT_MATCHED]} matched a reject rule")
    if kind == "quiet_report":
        lines.append(f"Custodian agent, {report['archive']}, run {report['run_at']}")
        lines.append(summary)
        for label, key in (("covered but pending, rules", COVERED_PENDING), ("reject rules", REJECT_MATCHED)):
            if report["rule_uuids"][key]:
                lines.append(f"{label}: " + ", ".join(report["rule_uuids"][key]))
        for r in report["refusals"]:
            reasons = "; ".join(r.get("reasons") or ())
            lines.append(f"- {r['id']}: {r['what']}" + (f" ({reasons})" if reasons else ""))
        return "\n".join(lines) + "\n"
    lines.append(f"Custodian digest for {report['archive']}")
    lines.append(f"Run {report['run_at']}; last run {report['last_run'] or 'never recorded'}")
    lines.append(summary)

    def block(title: str, entries: list, covered: bool) -> None:
        if not entries:
            return
        lines.append("")
        lines.append(title)
        for e in entries:
            lines.append(f"- [{e['kind']}] {e['id']} from {e['requester']}" + (f" at {e['created']}" if e["created"] else ""))
            lines.append(f"  card: {e['card_text'] if e['card_text'] is not None else '(text withheld)'}")
            if covered:
                lines.append(f"  rule {e['rule_uuid']} ({e['rule_kind']})")
            else:
                for r in e["reasons"]:
                    lines.append(f"  no rule: {r}")
            if e["link"]:
                lines.append(f"  open: {e['link']}")
    block("FOR YOU (no rule covers these)", report["uncovered"], False)
    block("COVERED BUT STILL PENDING (a rule that is not working)", report["covered_pending"], True)
    block("MATCHED A REJECT RULE", report["reject_matched"], True)
    if report["withheld"]:
        lines.append("")
        lines.append("WITHHELD BY THE SCRUB")
        lines.extend(f"- {w['id']}: {w['what']}" for w in report["withheld"])
    lines.append("")
    lines.append("Nothing was approved, rejected or signed by this report.")
    return "\n".join(lines) + "\n"

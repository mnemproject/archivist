"""Shared types for the release checklist: the check context, the result record, and the evidence guard.

Stdlib only, Python 3.9+. A check returns a Result carrying only counts, file paths, rule names and short messages;
`guard_evidence` is the runner's backstop that turns a secret- or email-shaped string into an error."""
import re
from dataclasses import dataclass, field
from typing import Dict, Optional

OUTCOMES = ("pass", "fail", "error", "skipped")
MAX_EVIDENCE = 4000

# Shapes that must never appear in a record. The runner reports the RULE NAME only, never the match.
GUARD_RULES = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws-access-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("api-key-sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("assigned-secret", re.compile(
        r"(?i)\b(?:secret|token|passw(?:or)?d|api[_-]?key|mnemonic|seed)\b\s*[:=]\s*[\"']?[^\s\"',;]{8,}")),
)


@dataclass
class Ctx:
    """What a check gets: the repo root, the commit it is judging, a scratch dir it may write in, an env."""
    root: str
    commit: str
    scratch: str
    env: Dict[str, str] = field(default_factory=dict)


@dataclass
class Result:
    id: str
    commit: str
    started_at: str
    finished_at: str
    outcome: str
    evidence: str = ""

    def to_dict(self):
        return {"id": self.id, "commit": self.commit, "started_at": self.started_at,
                "finished_at": self.finished_at, "outcome": self.outcome, "evidence": self.evidence}


class Outcome:
    """What a check's `run` returns: an outcome and its evidence. The runner adds id, commit and the times."""
    def __init__(self, outcome: str, evidence: str = ""):
        self.outcome = outcome
        self.evidence = evidence


def ok(evidence=""):
    return Outcome("pass", evidence)


def fail(evidence=""):
    return Outcome("fail", evidence)


def error(evidence=""):
    return Outcome("error", evidence)


def skipped(evidence=""):
    return Outcome("skipped", evidence)


def guard_evidence(text: str) -> Optional[str]:
    """The name of the first guard rule `text` matches, or None. Never returns the matched text."""
    for name, rx in GUARD_RULES:
        if rx.search(text):
            return name
    return None

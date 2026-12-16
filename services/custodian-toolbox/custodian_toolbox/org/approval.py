"""A4 / A4b: the console's signed approval of ONE composite (person + folder + seat + invite), VERIFIED BY THE HAND.

WHAT THIS IS. The toolbox's DIRECT `create_namespace` call refuses to make a person's folder (`/parann/<archive>/<slug>`) unless the
call carries an approval that THIS process verifies (`folder_gate.FolderGate`, which calls `check_signed`, then the plan
binding, then the single-use ledger). The check runs in the hand, not in the caller: the arann CLI only reads the approval
file and passes it through, and a direct `arann tool ... run create_namespace` with no approval is refused.

WHAT IS GUARDED, AND WHAT IS NOT YET. Guarded: a DIRECT `create_namespace` call for a person's folder. NOT yet guarded (follow-up
A4c): the by-hand request route (`prepare_namespace` then `approve_request`) can still make a person's folder with only the
bearer token, and the `invite` tool can still give an actant seat with only the bearer, so the seat and invite parts of the
composite are not verified by the hand. This is therefore NOT yet "the real boundary" against a process with the bearer.

WHAT IT PROTECTS, AND WHAT IT DOES NOT. The MAC key is the CONSOLE-HAND KEY (`hand_key.py`): a separate random secret held
by the hand and the console only, NOT derived from the toolbox's bearer token. So a process that holds only the bearer (the
agent, arann's own commands) cannot mint or alter an approval. The key is as private as its file: with the hand as its own
OS user (design §4.6, §6B mitigation 1) the agent's user cannot read it; with the hand on the agent's OWN OS user, any
process of that user can read the file and mint an approval, and this check is a contract check, not a boundary. That is
the design's stated residual risk (§6B.4), not a new one.

THE WIRE SHAPE (what mnem-cloud must send; every field is required and none is optional):

    {"v": 1,
     "purpose": "person_add",
     "by": "console",
     "fresh_code": true,                   # the authenticator code was asked and checked for THIS approval (a namespace is wide)
     "deployment": "<archive>",            # the archive this approval is for
     "fingerprint": "<intent>.<chain>",    # the plan's fingerprint, exactly as `arann org people-plan --json` shows it
     "parts": ["person", "folder", "seat", "invite"],   # the card the person read: all four, in this order
     "actor": "<console user id>",         # who clicked (audit only; signed)
     "approval_id": "<16-64 chars of [A-Za-z0-9_-]>",   # one per click; never reused
     "issued_at": "2026-12-14T10:00:00Z",  # UTC, whole seconds, `Z`
     "expires_at": "2026-12-14T10:10:00Z", # at most 15 minutes after issued_at
     "mac": "<64 hex>"}                    # HMAC-SHA256 over every OTHER field (see `canonical`), under `subkey(secret, deployment)`

CANONICAL JSON (what is signed): every field but `mac`, `json.dumps(..., sort_keys=True, separators=(",", ":"),
ensure_ascii=True)`: sorted keys, no spaces, and every non-ASCII character escaped as `\\uXXXX`. JavaScript's
`JSON.stringify` does NOT sort keys and does NOT escape non-ASCII, so the cloud side must canonicalise explicitly. The
approval is read with duplicate keys refused. A known-answer test pins the bytes, the subkey and the mac.

THE KEY. `secret` is the console-hand key (64 hex characters, read as ASCII bytes, `hand_key.read`); the MAC key is
`subkey(secret, deployment)` = HMAC-SHA256(secret, "mnem/approval/person_add/v1/<deployment>"). The derivation label is
unchanged from A4 (so the cloud side changes only WHICH secret it feeds in); the secret is new, so every MAC changes: an A4
approval signed under the old bearer-derived key is refused (`signature does not check`). A4b's known-answer vector pins it.

WHAT THE TOOLBOX REFUSES, each with a plain message and nothing made: no approval, a missing/ill-typed/extra field, a wrong
purpose or source, no fresh code, another archive, a bad or missing MAC (any field changed, or a different key), a lifetime
over 15 minutes, an approval not yet issued (clock skew over a minute), an expired one, one for another plan or another
person or folder (the toolbox recomputes the plan's intent from the archive, the person and the path it is asked to make,
and the approval's fingerprint must carry it), one for other parts, and one already USED. A ledger in the hand's own state
(`approval_id` -> plan, state) makes "used" real: an approval is BEGUN when the hand starts on it (a failed make can be
retried with the same approval until it expires) and SPENT when the folder is made; a spent approval, or one id given to
two plans or two macs, is refused, and the whole verify-make-spend runs under one lock so two callers cannot both use it.
With no key or no ledger the hand cannot verify, so it refuses too. The ledger fails closed: a missing file is empty, but an
unreadable, corrupt, symlinked or ill-shaped one is refused (`ApprovalLedger`), never read as empty.

The arann CLIENT keeps only the checks that need no key (`check_form`, `bind_plan`): they fail early with a plain message
before anything is sent. They are a convenience, not the check.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import stat as _stat
from collections.abc import MutableMapping as _MM
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, MutableMapping, Optional

SCHEMA = 1
PURPOSE = "person_add"
PARTS = ["person", "folder", "seat", "invite"]
MAX_LIFETIME = timedelta(minutes=15)
SKEW = timedelta(seconds=60)
FIELDS = ("v", "purpose", "by", "fresh_code", "deployment", "fingerprint", "parts", "actor", "approval_id", "issued_at",
          "expires_at", "mac")
_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


class ApprovalRefused(PermissionError):
    """The approval is not good; the message is what the person is told. Nothing was made."""


def subkey(secret: bytes, deployment: str) -> bytes:
    """The MAC key for one archive and this purpose, derived from the shared secret (never the secret itself)."""
    return hmac.new(secret, f"mnem/approval/{PURPOSE}/v{SCHEMA}/{deployment}".encode(), hashlib.sha256).digest()


def canonical(approval: dict) -> bytes:
    """The bytes that are signed: every field but `mac`, as sorted compact JSON."""
    return json.dumps({k: v for k, v in approval.items() if k != "mac"}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode()


def sign(secret: bytes, approval: dict) -> dict:
    """What the console does (the reference for the cloud half, and the tests'): the approval with its `mac`."""
    body = {k: v for k, v in approval.items() if k != "mac"}
    return {**body, "mac": hmac.new(subkey(secret, body["deployment"]), canonical(body), hashlib.sha256).hexdigest()}


def _when(value: Any, what: str) -> datetime:
    if not (isinstance(value, str) and _TIME.fullmatch(value)):
        raise ApprovalRefused(f"the approval's {what} is not a UTC time like 2026-12-14T10:00:00Z; nothing was made")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ApprovalRefused(f"the approval's {what} is not a real date and time; nothing was made") from None


def check_form(approval: Any, *, deployment: str) -> dict:
    """What can be checked with NO key: there is one, it has the console's shape, source, a fresh code, and is for this
    archive. The arann client runs this to fail early; the hand runs it as part of `check_signed`. Returns the approval."""
    if not isinstance(approval, dict) or not approval:
        raise ApprovalRefused("a namespace is made only on the person's own click in the custodian console, with a fresh "
                              "authenticator code: there is no approval here. Nothing was made")
    if set(approval) != set(FIELDS):
        miss, extra = sorted(set(FIELDS) - set(approval)), sorted(set(approval) - set(FIELDS))
        raise ApprovalRefused("the approval is not the console's shape" + (f" (missing {', '.join(miss)})" if miss else "")
                              + (f" (not expected: {', '.join(extra)})" if extra else "") + "; nothing was made")
    if type(approval["v"]) is not int or approval["v"] != SCHEMA or approval["purpose"] != PURPOSE:
        raise ApprovalRefused("the approval is not for adding a person; nothing was made")
    if approval["by"] != "console":
        raise ApprovalRefused("only the person's click in the custodian console approves a namespace, not a standing rule, "
                              "a chat or a command; nothing was made")
    if approval["fresh_code"] is not True:
        raise ApprovalRefused("a namespace needs a fresh authenticator code with the click; this approval has none; "
                              "nothing was made")
    if not (isinstance(approval["approval_id"], str) and _ID.fullmatch(approval["approval_id"])) \
            or not isinstance(approval["actor"], str) or not approval["actor"].strip() \
            or not isinstance(approval["fingerprint"], str) or not isinstance(approval["mac"], str):
        raise ApprovalRefused("the approval has a field of the wrong kind; nothing was made")
    if approval["deployment"] != deployment:
        raise ApprovalRefused(f"the approval is for archive {approval['deployment']!r}, not {deployment!r}; nothing was made")
    return approval


def check_signed(approval: Any, *, secret: Optional[bytes], deployment: str,
                 now: Optional[Callable[[], datetime]] = None) -> dict:
    """Everything that can be checked without the plan: shape, source, archive, signature, lifetime. Returns the approval.
    Run by the HAND (it holds `secret`, the console-hand key); the client never has the key."""
    if not secret:
        raise ApprovalRefused("this machine has no key to check the console's approval with, so it cannot verify one; "
                              "nothing was made")
    check_form(approval, deployment=deployment)
    want = hmac.new(subkey(secret, deployment), canonical(approval), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want.encode(), approval["mac"].encode()):
        raise ApprovalRefused("the approval's signature does not check: it was not signed by this archive's console, or it "
                              "was changed after. Nothing was made")
    issued, expires = _when(approval["issued_at"], "issued_at"), _when(approval["expires_at"], "expires_at")
    if expires <= issued or expires - issued > MAX_LIFETIME:
        raise ApprovalRefused("the approval's lifetime is not between a moment and 15 minutes; nothing was made")
    t = (now or (lambda: datetime.now(timezone.utc)))()
    if issued - t > SKEW:
        raise ApprovalRefused("the approval is dated in the future (is this machine's clock right?); nothing was made")
    if t >= expires:
        raise ApprovalRefused("the approval has expired (they last 15 minutes): approve it again in the console. "
                              "Nothing was made")
    return approval


def bind_plan(approval: dict, *, fingerprint: str) -> None:
    """The plan-dependent checks that need no ledger: it is THIS plan and the four parts."""
    if approval["fingerprint"] != fingerprint:
        raise ApprovalRefused(f"the approval was not given to this plan (its fingerprint is {fingerprint}, the approval names "
                              f"{approval['fingerprint']!r}); nothing was made")
    if approval["parts"] != PARTS:
        raise ApprovalRefused("the approval does not cover the person, their folder, their seat and their invite as one; "
                              "nothing was made")


def bind(approval: dict, *, fingerprint: str, ledger: Optional[MutableMapping],
         now: Optional[Callable[[], datetime]] = None) -> None:
    """The plan-dependent checks, once the plan's own fingerprint is known: it is THIS plan and the four parts, and the
    approval was not used before. Marks it BEGUN. Call `finish` when the folder is made."""
    bind_plan(approval, fingerprint=fingerprint)
    if ledger is None:
        raise ApprovalRefused("this machine keeps no record of used approvals, so it cannot tell a repeat from a first use; "
                              "nothing was made")
    rec = ledger.get(approval["approval_id"])
    if rec is not None:
        if not isinstance(rec, dict):
            raise ApprovalRefused("the record of used approvals is damaged; nothing was made")
        if rec.get("fingerprint") != fingerprint or rec.get("mac") != approval["mac"]:
            raise ApprovalRefused("this approval id was already given to a different plan or approval; nothing was made")
        if rec.get("state") == "spent":
            raise ApprovalRefused("this approval was already used (the plan it approved is done): it is not good again. "
                                  "Nothing was made")
        return                                              # begun before: a retry of a part that failed, same plan
    ledger[approval["approval_id"]] = {"state": "begun", "fingerprint": fingerprint, "mac": approval["mac"],
                                       "actor": approval["actor"], "at": (now or (lambda: datetime.now(timezone.utc)))()
                                       .strftime("%Y-%m-%dT%H:%M:%SZ")}


def loads(text: str) -> Any:
    """Parse an approval's JSON, refusing a repeated key (a parser would quietly keep the last one)."""
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("a repeated key")
        return dict(items)
    try:
        return json.loads(text, object_pairs_hook=pairs)
    except ValueError:
        raise ApprovalRefused("the approval is not valid JSON (or repeats a field); nothing was made") from None


class ApprovalLedger(_MM):
    """The used approvals, in one JSON file (0600). Strict, unlike a convenience map: a MISSING file is an empty ledger (the
    first use), but a file that cannot be read, is not JSON, is a symlink or not a regular file, is not an object, or holds a
    record that is not an object is REFUSED, never read as empty (which would let a replay through). Writes go to a random
    new file opened `O_EXCL|O_NOFOLLOW`, are fsynced, then replace the ledger."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return {}
        except OSError as e:
            raise ApprovalRefused(f"the record of used approvals cannot be read ({type(e).__name__}); nothing was made") from None
        if not _stat.S_ISREG(st.st_mode):
            raise ApprovalRefused("the record of used approvals is not a plain file; nothing was made")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ApprovalRefused("the record of used approvals cannot be read or is damaged: look at it, do not delete it "
                                  "(an empty one would let a used approval through); nothing was made") from None
        if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
            raise ApprovalRefused("the record of used approvals is damaged (not a list of records); nothing was made")
        return data

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{_secrets.token_hex(8)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(d))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def __getitem__(self, k):
        return self._load()[k]

    def __setitem__(self, k, v):
        d = self._load()
        d[k] = v
        self._save(d)

    def __delitem__(self, k):
        d = self._load()
        del d[k]
        self._save(d)

    def __iter__(self):
        return iter(self._load())

    def __len__(self):
        return len(self._load())


def finish(approval: dict, ledger: MutableMapping) -> None:
    """The whole plan is done: the approval is spent."""
    rec = dict(ledger.get(approval["approval_id"]) or {})
    ledger[approval["approval_id"]] = {**rec, "state": "spent"}


__all__ = ["ApprovalLedger", "bind_plan", "check_form", "loads", "ApprovalRefused", "FIELDS", "MAX_LIFETIME", "PARTS", "PURPOSE", "SCHEMA", "bind", "canonical", "check_signed",
           "finish", "sign", "subkey"]

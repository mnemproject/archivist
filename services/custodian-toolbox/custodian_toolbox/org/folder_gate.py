"""A4b: the hand's gate on a PERSON'S folder. The toolbox's `create_namespace` runs a call through `FolderGate.make` when the
path is a person's folder; every other `create_namespace` is untouched.

WHAT IS GUARDED, AND WHAT IS NOT YET (A4c). Guarded: a DIRECT `create_namespace` call (the tool behind `/runs`, `arann tool ...
run create_namespace`) for a person's folder needs a console approval verified here. NOT guarded: (1) the by-hand request route,
`prepare_namespace` then `approve_request` (`Requests._approve_by_hand`), calls the registry's `create_namespace` itself and
can still make a person's folder with only the bearer token; (2) the `invite` tool can still give an actant seat on a folder
with only the bearer: the seat and invite parts of the composite are not verified by the hand. So this is not yet a boundary
against a process that holds the bearer token. Closing (1) is the follow-up A4c (it needs the console to sign an approval of
the request, so it waits on how the console receives the key).

HOW A PERSON'S FOLDER IS TOLD FROM THE OTHERS (by the path alone, never by the caller's word): a path whose segments are
`parann / <this archive> / <slug> [/ ...]`, at least three. The caller cannot leave the person out to get round it,
because the path IS the person's folder. What stays as it was: the archive's default namespaces (`kilai`, `kilai/<archive>`,
`parann`, `parann/<archive>`, `apps`, `system/services`, the setup template's own roots), which are made by the person's own
console clicks (a prepared request, then the by-hand route) or by `arann org apply` with the plan the person saw; a
migration's namespaces; and any dry run, which writes nothing.

WHAT THE GATE DOES, in order, all inside one exclusive lock so two callers cannot both spend an approval:
  1. the key: the console-hand key is read (`hand_key.read`); if it cannot be, nothing is made;
  2. the approval is verified (`approval.check_signed`): shape, console source, fresh code, this archive, signature under
     the console-hand key, lifetime of at most 15 minutes, not future-dated, not expired;
  3. it is for THIS folder and THIS person: the gate recomputes the plan's intent from the archive, the person's name,
     email (and the invite expiry the plan carried, if any) and the path it was asked to make (`person_add.intent`) and the approval's fingerprint must carry it; the
     request uuid must be the one `request_uuid_for` makes for that path and that person;
  4. the four parts are all covered, and the ledger (`approval.bind`) says the approval is new or BEGUN for this very plan;
  5. the namespace is made; on success the approval is SPENT; if the make fails it stays begun (a retry is allowed until it
     expires). If the ledger cannot be written after the folder was made, the result is returned with a `warning`.
Every refusal is an `ApprovalRefused` (a PermissionError) with a plain message that says nothing was made.
"""
from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from . import approval as appr
from . import hand_key
from . import person_add as pa
from . import plan as pl


@contextmanager
def _locked(path: Path):
    """An exclusive lock on `path` (made 0600), held for the whole verify-make-spend. Blocks; the kernel drops it on death."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class FolderGate:
    def __init__(self, *, deployment: str, key_file: Optional[str], ledger_path: str,
                 request_uuid_for: Callable[[str, str], str], now: Optional[Callable[[], datetime]] = None):
        self.deployment, self.key_file, self.ledger_path = deployment, key_file, Path(ledger_path)
        self.request_uuid_for, self.now = request_uuid_for, now

    def is_person_folder(self, path: Any) -> bool:
        """Whether `path` is a person's folder here: `parann/<this archive>/<slug>` or deeper (case folded, slashes loose,
        so a spelling the tool might still accept is not a way round)."""
        if not isinstance(path, str):
            return False
        segs = [x for x in path.strip().split("/") if x]
        return len(segs) >= 3 and segs[0].casefold() == "parann" and segs[1].casefold() == self.deployment.casefold()

    def make(self, params: dict, do: Callable[[], dict]) -> dict:
        """Verify the approval in `params` for this folder and person, then `do()` (the make), then spend the approval."""
        path = str(params.get("path") or "").strip()
        who = params.get("person")
        if not isinstance(who, dict) or not isinstance(who.get("name"), str) or not who["name"].strip() \
                or not all(who.get(k) is None or isinstance(who.get(k), str) for k in ("email", "expires_at")):
            raise appr.ApprovalRefused("a person's folder is made only for a person the console's approval names: say who "
                                       "it is for (name, email). Nothing was made")
        if self.key_file is None:
            raise appr.ApprovalRefused("this toolbox has no console-hand key configured, so it cannot verify the console's "
                                       "approval, so this tool makes no person's folder (the by-hand request route is not covered: A4c). Nothing was made")
        try:
            secret = hand_key.read(self.key_file)
        except hand_key.HandKeyError as e:
            raise appr.ApprovalRefused(f"{e}; the console's approval cannot be checked, so nothing was made") from None
        with _locked(self.ledger_path.with_name(self.ledger_path.name + ".lock")):
            approval = appr.check_signed(params.get("approval"), secret=secret, deployment=self.deployment, now=self.now)
            name = " ".join(who["name"].split())
            email = (who.get("email") or "").strip() or None
            seen, _ = pl.split_token(approval["fingerprint"])
            if seen is None or seen != pa.intent(self.deployment, name, email, path, self.deployment,
                                                       who.get("expires_at")):
                raise appr.ApprovalRefused("the approval was not given for this folder and this person (its plan names "
                                           "another); nothing was made")
            rids = {self.request_uuid_for(path, pa.owner_key(self.deployment, name, email)),
                    self.request_uuid_for(path, pa.legacy_owner_key(self.deployment, name, email))}
            if str(params.get("request_uuid") or "") not in rids:
                raise appr.ApprovalRefused("the folder's request is not this person's; nothing was made")
            ledger = appr.ApprovalLedger(self.ledger_path)
            appr.bind(approval, fingerprint=approval["fingerprint"], ledger=ledger, now=self.now)
            out = do()                                      # a failure here leaves the approval begun: retry until it expires
            if isinstance(out, dict) and out.get("status") == "done":
                try:
                    appr.finish(approval, ledger)
                except (appr.ApprovalRefused, OSError):
                    out = {**out, "warning": "the folder was made, but the record of used approvals could not be updated, so "
                           "this approval is not marked spent: look at that record (do not delete it) and do not use this "
                           "approval again"}
            return out


__all__ = ["FolderGate"]

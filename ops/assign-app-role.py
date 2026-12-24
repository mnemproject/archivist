#!/usr/bin/env python3
"""Grant / edit / revoke an operator's roles on an application — the ONLY mutation path for the role policy
plane (YIP-0021), CUSTODIAN side.

An application is many purpose-classified books (loops = ch15+ch17 code, ch16 data); `app_role`
(`physical.app_role`) is the operators→roles table the custodian projects into each operator's `whoami` and
consults at request-routing time. This script is the single writer of that table:
  1. ensure the book-local `app_role` type is defined (idempotent — safe every run);
  2. build + file the app_role (deterministic uuid on (app_id, operator) → a role EDIT supersedes the same
     leaf) OR revoke it (MOVES the leaf active→revoked — folder-state, no status flip);
  3. RE-PROJECT the operator's whoami (their applications block is derived from the active app_role subtree —
     so a role change is not DONE until the whoami reflects it);
  4. PRINT the reconciliation checklist — the exact `add_actant`/`add_listener` chain seats + the human
     `ops/seal-content-key.py` commands per readable sealed book. This script NEVER executes a chain call or
     seals a key: seats are operator-signed extrinsics and key sealing is a deliberate human step (the
     read-a-secret-then-encrypt-to-a-stranger shape a data-exfiltration guard blocks in-process).

Roles ⊆ {owner, editor, committer, code-editor, code-viewer, reviewer, deployer, data-editor,
data-viewer}. The
checklist EXPANDS the declared roles (`expand_roles`) before mapping them to seats — composition is a
check-time concern — but the STORED record carries the raw declared set.

  MNEM_RPC=… MNEM_KEYRING_PATH=… MNEM_OPERATOR_MNEMONIC=… [MNEM_CLOUD_STORE_REF=…|MNEM_STORE_DIR=…] \
      MNEM_INDEX_DB=… MNEM_INVENTORY_CHANNEL=… MNEM_INVENTORY_BOOK=… \
      ops/assign-app-role.py --app-id loops --operator <ss58> --roles owner
      ops/assign-app-role.py --app-id loops --operator <ss58> --revoke
  # run with the custodian venv, e.g. ~/.mnem-archivist/mnem-archives/.venv/bin/python
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_REPO, "services", _s))

# Viewer-class roles need only a listener (read) seat; editor/committer/owner-class roles need an actant
# (write) seat too. The seat is applied per readable book (an app's code* books for code* roles, data* books
# for data* roles); a SEALED book additionally needs its content key sealed to the operator (the human step).
_VIEWER_ROLES = {"code-viewer", "data-viewer"}
_WRITER_ROLES = {"owner", "editor", "committer", "code-editor", "data-editor"}
# which role classes touch which book purposes (the app's book_registrations purpose = "code" | "data").
_CODE_ROLES = {"owner", "editor", "committer", "code-editor", "code-viewer", "reviewer"}
_DATA_ROLES = {"owner", "editor", "data-editor", "data-viewer"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_seed_whoami():
    """Import the sibling `ops/seed-whoami.py` as a module (the proven importlib pattern — a hyphenated
    script name is not importable normally, and seed-whoami has no import side effects thanks to its main
    guard). Gives us `project_whoami` + `file_whoami` + `build_stack_from_env` without re-deriving them."""
    spec = importlib.util.spec_from_file_location(
        "ops_seed_whoami", os.path.join(_REPO, "ops", "seed-whoami.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _reconciliation_checklist(app_id: str, operator: str, declared_roles, registrations, *,
                              revoke: bool) -> list[str]:
    """The chain-seat + key-seal reconciliation the CUSTODIAN must apply by hand — printed, never executed.
    Expands the declared roles, joins them against the app's `book_registrations` by purpose (code|data),
    and emits the exact `add_actant`/`add_listener` calls + the per-sealed-book `ops/seal-content-key.py`
    command. Books whose purpose is neither code nor data are skipped with a WARNING. On `--revoke`, prints
    the seats/keys to REMOVE/rotate instead. `registrations` is this app's `book_registration` rows (the
    caller passes the per-project read `list_book_registrations(project_uuid=…)`); the filter by app_id
    below is a harmless guard."""
    from physical.app_role import expand_roles

    lines: list[str] = []
    app_books = [r for r in (registrations or []) if r.get("app_id") == app_id]
    code_books = [r for r in app_books if r.get("purpose") == "code"]
    data_books = [r for r in app_books if r.get("purpose") == "data"]
    other_books = [r for r in app_books if r.get("purpose") not in ("code", "data")]

    if revoke:
        lines.append(f"# REVOKED {app_id} roles for {operator} — RECONCILIATION (remove/rotate by hand):")
        for r in code_books + data_books:
            ch, b = r.get("channel_id"), r.get("book_uuid")
            lines.append(f"#   remove_actant({ch}, {operator}) ; remove_listener({ch}, {operator})   "
                         f"# book {b} (purpose {r.get('purpose')})")
            lines.append(f"#   ROTATE that book's content key + re-seal to the REMAINING readers "
                         f"(the operator held the old key): book {b}, channel {ch}")
        lines.append("# NOTE: key rotation + re-seal is ALWAYS the human step — this script never touches a key.")
        if other_books:
            purposes = sorted({r.get("purpose") for r in other_books})
            lines.append(f"# WARNING: {len(other_books)} book(s) of app {app_id} have unhandled purpose(s) "
                         f"{purposes} — reconcile them by hand (not code/data).")
        return lines

    effective = expand_roles(declared_roles)
    lines.append(f"# GRANTED {app_id} roles {sorted(declared_roles)} to {operator} "
                 f"(effective after composition: {sorted(effective)}) — RECONCILIATION (apply by hand):")

    def _emit(books, class_roles, class_label):
        held = effective & class_roles
        if not held or not books:
            return
        writes = bool(held & _WRITER_ROLES)
        for r in books:
            ch, b = r.get("channel_id"), r.get("book_uuid")
            if writes:
                lines.append(f"#   add_actant({ch}, {operator}) ; add_listener({ch}, {operator})   "
                             f"# {class_label} book {b} (write — roles {sorted(held & _WRITER_ROLES)})")
            else:
                lines.append(f"#   add_listener({ch}, {operator})   "
                             f"# {class_label} book {b} (read — roles {sorted(held & _VIEWER_ROLES)})")
            # every readable SEALED book needs its content key sealed to the operator's enc pubkey.
            lines.append(f"#     ops/seal-content-key.py --book-uuid {b} --channel {ch} "
                         f"--principal-of {operator} --seat-channel <your ch1 channel> --key-file <that book's key>"
                         f"   # the principal your seating record vouches for")

    _emit(code_books, _CODE_ROLES, "code")
    _emit(data_books, _DATA_ROLES, "data")

    if "deployer" in effective:
        lines.append("#   deployer is a WORKFLOW role (orthogonal to the access seats) — no book seat; the "
                     "request loop routes deploy asks to it.")
    if other_books:
        purposes = sorted({r.get("purpose") for r in other_books})
        lines.append(f"# WARNING: {len(other_books)} book(s) of app {app_id} have unhandled purpose(s) "
                     f"{purposes} — not code/data, so no seat was mapped; reconcile them by hand.")
    lines.append("# NOTE: key sealing is ALWAYS the human step — this script never reads or seals a key.")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Grant/edit/revoke an operator's app roles (custodian side).")
    ap.add_argument("--app-id", required=True, help="the application (app_registry app_id)")
    ap.add_argument("--operator", required=True, help="the operator's ss58 address")
    ap.add_argument("--roles", default=None,
                    help="comma-separated declared roles (required unless --revoke)")
    ap.add_argument("--revoke", action="store_true", help="revoke the operator's roles on this app")
    ap.add_argument("--dry-run", action="store_true", help="print what would be filed + the checklist, no writes")
    args = ap.parse_args(argv)

    roles = [r.strip() for r in (args.roles or "").split(",") if r.strip()]
    if not args.revoke and not roles:
        ap.error("--roles is required unless --revoke")

    from substrateinterface import Keypair
    from physical.app_role import build_app_role

    seed = _load_seed_whoami()
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = seed.build_stack_from_env(signer)
    now = _now()

    # Per-project read (O(project)): this script targets ONE app (--app-id), so read only that project's
    # grouped subfolder instead of listing ALL registrations. The grouped dir is keyed by the record's
    # `project_uuid == project_uuid(app_id)`; `_reconciliation_checklist` still filters by app_id (harmless
    # exact-match guard).
    from physical.app_registry import project_uuid
    registrations = stack.inventory.list_book_registrations(project_uuid=project_uuid(args.app_id))
    checklist = _reconciliation_checklist(args.app_id, args.operator, roles, registrations, revoke=args.revoke)

    if args.dry_run:
        if args.revoke:
            print(f"# DRY-RUN — would revoke app_role ({args.app_id}, {args.operator}) "
                  f"(move active→revoked)", file=sys.stderr)
        else:
            role_yobj = build_app_role(args.app_id, args.operator, roles, granted_at=now)
            print(f"# DRY-RUN — would file app_role ({args.app_id}, {args.operator}):", file=sys.stderr)
            print(json.dumps(role_yobj, indent=2))
        print("# DRY-RUN — would re-project + file the operator's whoami.", file=sys.stderr)
        print("\n".join(checklist), file=sys.stderr)
        return 0

    # Their request book is asked for before a GRANT writes anything: a refusal in (c) would leave the role given and the
    # whoami not. A revoke is never held up by it: taking the role away comes first.
    if not args.revoke:
        seed.request_book_for(stack, signer, args.operator)

    if args.revoke:
        print("\n".join(checklist), file=sys.stderr)       # first: whatever stops below, the seats and keys are still to be taken

    # (a) ensure the local type (idempotent) + (b) mutate the app_role table
    stack.inventory.define_app_role_type(signer=signer, committed_at=now)
    if args.revoke:
        try:
            _, path = stack.inventory.revoke_app_role(args.app_id, args.operator, signer=signer, committed_at=now)
        except KeyError as e:
            raise SystemExit(f"nothing to revoke: {e}")
        print(f"revoked app_role ({args.app_id}, {args.operator}) → {path}", file=sys.stderr)
    else:
        role_yobj = build_app_role(args.app_id, args.operator, roles, granted_at=now)
        _, path = stack.inventory.file_app_role(role_yobj, signer=signer, committed_at=now)
        print(f"filed app_role ({args.app_id}, {args.operator}) roles {roles} → {path}", file=sys.stderr)

    # (c) re-project the operator's whoami (their applications block now reflects the change)
    projected = seed.project_whoami(stack, signer, args.operator)
    seed.file_whoami(stack, signer, projected["whoami"], projected["book"], projected["key"])
    print(f"re-projected + filed /whoami.yobj for {args.operator} "
          f"(projects: {projected['whoami']['projects']})", file=sys.stderr)

    # (d) the reconciliation checklist — NEVER executed here
    if not args.revoke:
        print("\n".join(checklist), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

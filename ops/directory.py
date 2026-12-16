#!/usr/bin/env python3
"""The directory, from an operator's seat: register actants, look a sender up, read and write memory.

    ops/directory.py --deployment acme --identity projects-agent--<addr8> lookup --email alex@example.org
    ops/directory.py … register --address 5… --display-name Alex --email alex@example.org \
        --environment widgets:<codebook uuid>:7:<databook uuid>:<ch>:default --role data-editor
    ops/directory.py … memory read --address 5… --subject licensing
    ops/directory.py … memory note --address 5… --email-uuid <id> --received-at <iso> --subject "…" \
        --asked "…" --did "…" --output /uploads/alex/a.jpg --environment widgets
    ops/directory.py … memory profile --address 5… --summary "…"
    ops/directory.py … memory subject --address 5… --slug licensing --one-liner "…" --file notes.md
    ops/directory.py … ensure-types | reindex | environments --email … | tenants
    ops/directory.py … actant --address 5…      # the record as filed (read-only) — the input to
                                                 # ops/refile-actant.py, which copies it into their principal book

WHICH BOOK. The directory databook's coordinates AND its genesis come from ONE source: either all three
flags `--book/--channel/--genesis`, or the bound deployment's row in the TENANT REGISTRY
(`~/.mnem-directory/tenants.json`, or `$MNEM_DIRECTORY_TENANTS`). Mixing is refused — a book from a flag
with a genesis from another tenant's row is how one tenant's agent would read another's directory. The
registry is NON-SECRET (no keys, no tokens, nested included): it says which vault identity and which
mailbox serve which deployment.

HOW IT WRITES. The agent is a remote actant with no node: a SHALLOW kilai worktree over the (relay +
gateway) origin, exactly the lane `ops/file-request-kilai.py` files requests on. Reads are `read_shallow`
(O(depth), the live root); writes are `stage` + ONE `push_shallow` per command — the anchor is signed by the
bound identity, never by a key this script was handed. `--dry-run` stages and reports without pushing.
ONE WRITER per directory at a time (the index and the profiles are read-modify-write leaves).

ONLY REGISTERED ACTANTS. `lookup` prints `null` for an unknown — or malformed, or multi-address — email and
exits 3; the caller leaves that mail unread and writes nothing. The CALLER authenticates the sender first
(DMARC/DKIM alignment on the mailbox side): a `From:` header is a claim, and an unauthenticated mail is a
stranger's whatever it says. `memory note` refuses an unregistered or retired address (the book does).
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any, Optional

_OPS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _OPS)
for _svc in ("content", "bootstrap", "physical", "mnembook"):
    sys.path.insert(0, os.path.join(os.path.dirname(_OPS), "services", _svc))

import _vault_cli as vcli   # noqa: E402 — the ONE door into the operator vault
from content import directory_actant as da  # noqa: E402

DEFAULT_TENANTS = os.path.join(os.path.expanduser("~"), ".mnem-directory", "tenants.json")
EXIT_NOT_REGISTERED = 3
EXIT_NO_ENVIRONMENT = 4

_SECRET_KEY_WORDS = ("sr25519", "mnemonic", "secret", "token", "password", "bearer", "private", "seed",
                     "credential", "refresh", "api_key", "apikey", "keyfile", "enc_")
_HEX64_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- the tenant registry ------------------------------------------------------------------------------

def tenants_path() -> str:
    return os.environ.get("MNEM_DIRECTORY_TENANTS") or DEFAULT_TENANTS


def _secret_like(node: Any, where: str) -> Optional[str]:
    """The first secret-looking key or value anywhere under `node`, or None. Walks dicts and lists."""
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k).lower()
            if any(w in kl for w in _SECRET_KEY_WORDS):
                return f"{where}.{k}"
            if kl == "genesis" and isinstance(v, str):
                continue                                   # the one 64-hex value that belongs here
            hit = _secret_like(v, f"{where}.{k}")
            if hit:
                return hit
    elif isinstance(node, list):
        for i, v in enumerate(node):
            hit = _secret_like(v, f"{where}[{i}]")
            if hit:
                return hit
    elif isinstance(node, str):
        words = node.split()
        if _HEX64_RE.match(node.strip()) or (len(words) in (12, 15, 18, 21, 24) and all(w.isalpha() for w in words)):
            return f"{where} (a 64-hex or mnemonic-shaped value)"
    return None


def load_tenants(path: Optional[str] = None) -> list:
    p = path or tenants_path()
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        doc = json.load(f)
    rows = doc.get("tenants") if isinstance(doc, dict) else doc
    if not isinstance(rows, list):
        raise SystemExit(f"{p}: expected {{\"tenants\": [...]}}")
    for i, r in enumerate(rows):
        for k in ("deployment", "identity", "genesis", "directory_databook"):
            if not r.get(k):
                raise SystemExit(f"{p}: tenant row {i} lacks {k!r}")
        hit = _secret_like(r, f"tenants[{i}]")
        if hit:
            raise SystemExit(f"{p}: the tenant registry is NON-SECRET; remove {hit}")
    return rows


def tenant_for(deployment: str, rows: list) -> Optional[dict]:
    hits = [r for r in rows if r.get("deployment") == deployment]
    if len(hits) > 1:
        raise SystemExit(f"two tenant rows for {deployment!r} — one deployment, one directory")
    return hits[0] if hits else None


# ---- the book, over a shallow kilai worktree -----------------------------------------------------------

@contextlib.contextmanager
def scoped_env(values: dict):
    """Apply the vault's wiring to `os.environ` for exactly the block `build_stacks` reads it in, then
    restore — the values include the operator's mnemonic and relay bearer, and must not outlive the call."""
    previous = {k: os.environ.get(k) for k in values}
    os.environ.update({k: v for k, v in values.items() if v is not None})
    try:
        yield
    finally:
        for k, old in previous.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


class KilaiTransport:
    """`read`/`write` for `DirectoryBook` over a shallow `KilaiLocal`; `push` lands what was staged.
    Staged-but-unpushed leaves are NOT readable back through `read_shallow` (it reads origin's live root),
    which is why `DirectoryBook` resolves types from its own docs first."""

    def __init__(self, kl: Any, signer: Any, *, now: str):
        self.kl, self.signer, self.now = kl, signer, now
        self.staged: list = []
        self.resolver = None

    def read(self, path: str) -> Optional[bytes]:
        from content.navigate import NotInTree
        try:
            return self.kl.read_shallow(path)
        except (NotInTree, KeyError):      # not in the tree / an unborn book
            return None

    def write(self, path: str, data: bytes, ytype: str) -> None:
        self.kl.stage(path, data, recorded_at=self.now, ytype=ytype, load=self.resolver)
        self.staged.append(path)

    def push(self, message: str):
        return self.kl.push_shallow(signer=self.signer, committed_at=self.now, message=message)


def resolve_coords(args, ctx) -> tuple:
    """(book_uuid, channel, genesis) from ONE source — the three flags together, or the bound deployment's
    tenant row. Refuses a mix, and refuses to guess."""
    flags = (args.book, args.channel, args.genesis)
    row = tenant_for(ctx.deployment, load_tenants(args.tenants)) if ctx is not None else None
    # THE TENANT'S AGENT, NOT A PERSON'S SEAT. A row names the identity that serves this directory; a run
    # bound to any other identity on the same deployment is refused even when every coordinate is passed by
    # flag — the directory's memory and index are written in the agent's name and nobody else's.
    if row and ctx is not None and row.get("identity") and row["identity"] != getattr(ctx, "identity", None):
        raise SystemExit(f"the tenant row for {ctx.deployment!r} names {row['identity']!r} as its agent; this run "
                         f"is bound to {getattr(ctx, 'identity', None)!r} — bind the agent, or edit the row")
    if any(v is not None for v in flags):
        if not all(v is not None for v in flags):
            raise SystemExit("pass --book, --channel AND --genesis together (a book and a genesis from two "
                             "sources is how one tenant's agent reads another's directory), or none of them")
        return args.book, int(args.channel), args.genesis
    if not row:
        raise SystemExit(f"no tenant row for {getattr(ctx, 'deployment', '?')!r} in "
                         f"{args.tenants or tenants_path()} — add one (directory_databook: {{uuid, channel}}, "
                         f"genesis), or pass --book/--channel/--genesis")
    db = row.get("directory_databook") or {}
    if not db.get("uuid") or db.get("channel") is None:
        raise SystemExit("the tenant row's directory_databook needs {uuid, channel}")
    return str(db["uuid"]), int(db["channel"]), row["genesis"]


def open_book(args, ctx, *, now: str) -> tuple:
    """(DirectoryBook, KilaiTransport) over the resolved directory databook. Live wiring."""
    from content.kilai import KilaiLocal
    import kilai as _kilai   # bootstrap.kilai — build_stacks

    book_uuid, channel, genesis = resolve_coords(args, ctx)
    dep_dir = args.dep_dir or tempfile.mkdtemp(prefix="directory-")
    os.makedirs(dep_dir, exist_ok=True)
    wiring = dict(vcli.env_from_context(ctx, os.environ)) if ctx is not None else {}
    if args.no_relay:
        for k in ("MNEM_RELAY_URL", "MNEM_RELAY_TOKEN"):
            wiring.pop(k, None)
            os.environ.pop(k, None)
    with scoped_env(wiring):
        origin, local, key, signer = _kilai.build_stacks(dep_dir, book_uuid, channel, shallow=True)
    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel, origin_stack=origin,
                          local_stack=local, key=key, project_path=os.path.join(dep_dir, "clone-project.json"),
                          signer=signer, shallow=True)
    tr = KilaiTransport(kl, signer, now=now)
    book = da.DirectoryBook(tr.read, tr.write, genesis=genesis)
    tr.resolver = book.resolver()
    return book, tr


# ---- the commands, over any DirectoryBook (pure: tested with an in-memory book) -----------------------

def parse_environment(spec: str) -> dict:
    """`project_id:codebook_uuid:codebook_ch:databook_uuid:databook_ch[:default][:/Instructions.md]`."""
    parts = spec.split(":")
    if len(parts) < 5:
        raise SystemExit(f"--environment wants project:codebook_uuid:codebook_ch:databook_uuid:databook_ch"
                         f"[:default][:/path], got {spec!r}")
    project, cb, cbc, db, dbc, *rest = parts
    default = "default" in rest
    paths = [r for r in rest if r.startswith("/")]
    return da.build_processing_environment(project, {"uuid": cb, "channel": int(cbc)},
                                           {"uuid": db, "channel": int(dbc)}, default=default,
                                           instructions_path=paths[0] if paths else None)


def parse_folder_environment(spec: str) -> dict:
    """`project_id@book_uuid:book_ch:/folder[:default]` — a project as a folder in a team book (Part 8)."""
    if "@" not in spec:
        raise SystemExit(f"--add-folder-environment wants project_id@book_uuid:book_ch:/folder[:default], got {spec!r}")
    project, rest = spec.split("@", 1)
    parts = rest.split(":", 2)
    if len(parts) < 3 or not parts[2].startswith("/"):
        raise SystemExit(f"--add-folder-environment wants project_id@book_uuid:book_ch:/folder[:default], got {spec!r}")
    uuid, ch, folder = parts
    default = folder.endswith(":default")
    if default:
        folder = folder[: -len(":default")]
    if ":" in folder:                       # a stray token (a typo of `default`, an extra field) is refused, not dropped
        raise SystemExit(f"--add-folder-environment: only `:default` may follow the folder, got {spec!r}")
    try:
        return da.build_folder_environment(project, {"uuid": uuid, "channel": int(ch)}, folder, default=default)
    except ValueError as e:
        raise SystemExit(f"--add-folder-environment: {e}")


def name_environments(envs: list, labels: list, aliases: list) -> list:
    """`--env-label project_id=Label` and `--env-alias project_id=alias` (C11): a label replaces the environment's
    label; the aliases given for one environment REPLACE its alias list. Naming a project the record does not
    hold is refused (a typo never files a name onto nothing)."""
    ids = {e["project_id"] for e in envs}
    lab: dict = {}
    als: dict = {}
    for flag, pairs, into in (("--env-label", labels, lab), ("--env-alias", aliases, als)):
        for p in pairs or []:
            pid, sep, value = p.partition("=")
            if not sep or not pid or not value:
                raise SystemExit(f"{flag} wants project_id=value, got {p!r}")
            if pid not in ids:
                raise SystemExit(f"{flag}: {pid!r} is not one of this record's environments ({sorted(ids)})")
            if flag == "--env-label":
                into[pid] = value
            else:
                into.setdefault(pid, []).append(value)
    out = []
    for e in envs:
        e = dict(e)
        if e["project_id"] in lab:
            e["label"] = lab[e["project_id"]]
        if e["project_id"] in als:
            e["aliases"] = als[e["project_id"]]
        try:
            da.environment_shape(e)
        except ValueError as err:
            raise SystemExit(f"environment {e['project_id']}: {err}")
        out.append(e)
    return out


def merge_environments(existing: list, added: list) -> list:
    """`added` replaces an environment with the same project_id and is appended otherwise; at most one default
    (a newly added default takes it from the others; a replaced default stays the default)."""
    was_default = {e.get("project_id") for e in existing if e.get("default")}
    added = [dict(a, default=True) if a["project_id"] in was_default and not any(x.get("default") for x in added)
             else a for a in added]
    named = {e.get("project_id"): {k: e[k] for k in ("label", "aliases") if k in e} for e in existing}
    added = [{**named.get(a["project_id"], {}), **a} for a in added]     # a re-added project keeps its names
    out = [dict(e) for e in existing if e.get("project_id") not in {a["project_id"] for a in added}] + list(added)
    if any(a.get("default") for a in added):
        out = [dict(e, default=bool(e.get("default")) and e in added) for e in out]
    return out


def _fields(pairs: list) -> dict:
    """`--field key=value` for the SCALAR person fields only; `links` has its own flag."""
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"--field wants key=value, got {p!r}")
        k, v = p.split("=", 1)
        if k not in da.PERSON_FIELDS or k in da.ARRAY_PERSON_FIELDS:
            raise SystemExit(f"--field takes one of {sorted(set(da.PERSON_FIELDS) - set(da.ARRAY_PERSON_FIELDS))}, "
                             f"got {k!r} (links: --link; emails/addresses/status have their own flags)")
        out[k] = v
    return out


def _lookup(book: da.DirectoryBook, email: str) -> Optional[dict]:
    """None for an unknown AND for a malformed or multi-address header — both are strangers."""
    try:
        return book.lookup(email)
    except ValueError:
        return None


def run(args, book: da.DirectoryBook, *, now: str, deployment: str, registered_by: str,
        list_leaves=None) -> tuple:
    """Execute one command. Returns (exit_code, result, commit_message_or_None — None means no push).
    `list_leaves(folder)` lists a folder's leaf paths (the custodian digest walks the date-sharded notes)."""
    cmd = args.cmd
    if cmd == "ensure-types":
        written = book.ensure_types()
        return 0, {"defined": written}, (f"directory: define types {', '.join(written)}" if written else None)

    if cmd == "lookup":
        rec = _lookup(book, args.email)
        return (0 if rec else EXIT_NOT_REGISTERED), rec, None

    if cmd == "actant":
        rec = book.read_actant(args.address)
        return (0 if rec else EXIT_NOT_REGISTERED), rec, None

    if cmd == "environments":
        rec = _lookup(book, args.email) if args.email else book.active_actant(args.address)
        if not rec:
            return EXIT_NOT_REGISTERED, None, None
        current = da.current_context(book.read_profile(rec["address"]))
        env = da.choose_environment(rec, args.project, current)
        return (0 if env else EXIT_NO_ENVIRONMENT), {"address": rec["address"], "display_name": rec["display_name"],
                                                     "environment": env, "current": current,
                                                     "environments": rec.get("processing_environments") or []}, None

    if cmd == "register":
        existing = book.read_actant(args.address) or {}
        if args.retire and args.reactivate:
            raise SystemExit("--retire and --reactivate are opposites")
        status = "retired" if args.retire else "active" if args.reactivate else existing.get("status") or "active"
        envs = [parse_environment(e) for e in (args.environment or [])] or existing.get("processing_environments") or []
        if args.add_folder_environment:     # ADDED to the record's environments (by project_id), the rest kept
            envs = merge_environments(envs, [parse_folder_environment(e) for e in args.add_folder_environment])
        envs = name_environments(envs, getattr(args, "env_label", None), getattr(args, "env_alias", None))
        emails = list(args.email or []) or existing.get("emails") or []
        pending = list(args.email_pending or []) or existing.get("emails_pending") or []
        if args.email:   # confirming an address moves it out of pending
            pending = [m for m in pending if da.normalize_email(m) not in {da.normalize_email(e) for e in emails}]
        extras = {k: existing[k] for k in da.PERSON_FIELDS if k in existing}
        extras.update(_fields(args.field))
        if args.role:
            extras["role"] = args.role
        if args.link:
            extras["links"] = list(args.link)
        rec = da.build_actant(
            args.display_name or existing.get("display_name"), args.address, genesis=book.genesis,
            deployment=deployment, processing_environments=envs, emails=emails, emails_pending=pending,
            registered_at=existing.get("registered_at") or now, registered_by=existing.get("registered_by") or registered_by,
            source=args.source or existing.get("source") or "manual",
            addresses=args.also_address or existing.get("addresses") or (),
            addresses_pending=existing.get("addresses_pending") or (), status=status,
            principal_book=existing.get("principal_book"), rpc=existing.get("rpc"), **extras)
        book.ensure_types()
        path = book.register(rec, now=now)
        act = "retire" if args.retire else "reactivate" if args.reactivate else "update" if existing else "register"
        out = {"path": path, "uuid": rec["uuid"], "status": rec["status"], "emails": rec["emails"],
               "emails_pending": rec.get("emails_pending", []), "environments": [e["project_id"] for e in envs]}
        if rec.get("principal_book"):
            # The seat's copy in its own principal book is now behind the directory. This seat cannot write a
            # person's principal book; the custodian re-files it (mnem-directory, "The actant's own copy").
            out["principal_copy"] = {"book": rec["principal_book"], "path": da.PRINCIPAL_COPY_PATH,
                                     "note": "behind this record once it lands, until the custodian re-files it",
                                     # two principals: the agent reads, the CUSTODIAN files (dry run first)
                                     "refile": [f"ops/directory.py … actant --address {args.address} > actant.json",
                                                f"ops/refile-actant.py --record actant.json --expect-address "
                                                f"{args.address} --dry-run",
                                                f"ops/refile-actant.py --record actant.json --expect-address "
                                                f"{args.address}"]}
        return 0, out, \
            f"directory: {act} {rec['display_name']} ({args.address[:8]}…)"

    if cmd == "reindex":
        addresses = sorted(set(args.address or []) | set(book.indexed_addresses()))
        recs = [book.read_actant(a) for a in addresses]
        missing = [a for a, r in zip(addresses, recs) if r is None]
        if missing:
            raise SystemExit(f"not registered here: {missing}")
        index = book.rebuild_index([r for r in recs if r], now=now)
        return 0, {"emails": index["emails"], "from": addresses}, "directory: rebuild the email index"

    if cmd == "memory":
        sub = args.memory_cmd
        if sub == "read":
            out = book.read_memory(args.address, subjects=args.subject or (), skills=args.skill or ())
            return 0, out, None
        if sub == "note":
            note = da.build_memory_note(args.address, email_uuid=args.email_uuid, received_at=args.received_at,
                                        status=args.status, subject=args.subject, asked=args.asked, did=args.did,
                                        outputs=args.output or (), environment=args.environment,
                                        subjects_touched=args.subject_touched or (),
                                        decisions=[json.loads(d) for d in (getattr(args, "decision", None) or [])])
            npath, ppath = book.note(note, now=now)
            return 0, {"note": npath, "profile": ppath}, f"directory: note {args.email_uuid} for {args.address[:8]}…"
        if sub == "profile":
            prefs = json.loads(args.preferences) if args.preferences else None
            path = book.update_profile(args.address, now=now, summary=args.summary, preferences=prefs)
            return 0, {"profile": path}, f"directory: profile of {args.address[:8]}…"
        if sub in ("subject", "skill"):
            text = sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8").read()
            if sub == "subject":
                path = book.write_subject(args.address, args.slug, text, one_liner=args.one_liner, now=now)
            else:
                path = book.write_skill(args.address, args.slug, text, one_liner=args.one_liner, now=now)
            return 0, {"path": path}, f"directory: {sub} {args.slug} for {args.address[:8]}…"
    if cmd == "custodian":
        from content import custodian_memory as cm
        sub, mem = args.custodian_cmd, book.custodian
        if sub == "context":
            return 0, mem.context(stories=args.stories, conversations=args.conversations,
                                  budget_chars=args.budget_chars), None
        if sub == "digest":
            if list_leaves is None:
                raise SystemExit("the digest needs a book it can list (live wiring)")
            if not 0 <= args.limit <= 500:
                raise SystemExit("--limit is 0..500")
            since = args.since
            days = cm.days_between(since, now[:10])
            if days and days[0] > since[:10]:          # clipped to the last 31 days: say from when
                since = days[0] + "T00:00:00Z"
            notes, truncated = cm.notes_since(book, list_leaves, since, now[:10], limit=args.limit)
            return 0, {"since": since, "until": now, "notes": notes, "truncated": truncated}, None
        if sub == "story":
            text = sys.stdin.read() if args.file == "-" else open(args.file, encoding="utf-8").read()
            story = cm.build_story(day=args.date, story=text, summary=args.summary, written_at=now, written_by=args.by,
                                   questions=args.question or [], asks=args.ask or [], threads=args.thread or [],
                                   sources=args.source or [], mailed=args.mailed)
            book.ensure_types()
            return 0, {"story": mem.write_story(story, now=now)}, f"custodian: the story, {args.date}"
        if sub == "conversation":
            conv = cm.build_conversation(at=args.at or now, channel=args.channel, summary=args.summary, by=args.by,
                                         decisions=args.decision or [], asks=args.ask or [],
                                         follow_ups=args.follow_up or [], thread=args.thread)
            book.ensure_types()
            return 0, {"conversation": mem.write_conversation(conv, now=now)}, f"custodian: a {args.channel} conversation"
    raise SystemExit(f"unknown command {cmd!r}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="The directory: who may reach this deployment by email, and where "
                                             "their mail is processed.")
    ap.add_argument("--book", default=None, help="the directory DATABOOK uuid (with --channel and --genesis)")
    ap.add_argument("--channel", default=None, type=int, help="its channel")
    ap.add_argument("--genesis", default=None, help="the chain genesis")
    ap.add_argument("--tenants", default=None, help=f"the tenant registry (default: {DEFAULT_TENANTS})")
    ap.add_argument("--dep-dir", default=None, help="the shallow worktree dir (default: a temp dir)")
    ap.add_argument("--no-relay", action="store_true", help="anchor over MNEM_RPC instead of the relay")
    ap.add_argument("--dry-run", action="store_true", help="stage and report, push nothing")
    vcli.add_vault_args(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("tenants", help="list the tenant registry (no vault, no chain)")
    sub.add_parser("ensure-types", help="define or upgrade the four book-local types")

    p = sub.add_parser("lookup", help="the registered actant behind an email, or null (exit 3)")
    p.add_argument("--email", required=True)

    p = sub.add_parser("actant", help="the actant record as filed, or null (exit 3) — read-only")
    p.add_argument("--address", required=True)

    p = sub.add_parser("environments", help="the processing environment a mail goes to")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--email")
    g.add_argument("--address")
    p.add_argument("--project", default=None, help="the subject tag's project_id, when the mail named one")

    p = sub.add_parser("register", help="file (or update) an actant and refresh the email index — a re-run "
                                        "keeps whatever it does not restate")
    p.add_argument("--address", required=True, help="the canonical ss58")
    p.add_argument("--display-name", default=None)
    p.add_argument("--email", action="append", help="repeatable; the first is preferred; confirms a pending one")
    p.add_argument("--email-pending", action="append", help="a declared, unconfirmed address (never a lookup key)")
    p.add_argument("--environment", action="append",
                   help="project:codebook_uuid:codebook_ch:databook_uuid:databook_ch[:default][:/Rules.md] — with "
                        "no path the rules are /CONCIERGE.md, else /PROCESSING.md")
    p.add_argument("--add-folder-environment", action="append",
                   help="project_id@book_uuid:book_ch:/folder[:default] — a team-book project, ADDED to the record's "
                        "environments (replacing one with the same project_id; the others kept)")
    p.add_argument("--env-label", action="append",
                   help="project_id=Label — the short name the concierge's footer shows for that environment")
    p.add_argument("--env-alias", action="append",
                   help="project_id=alias (repeatable; replaces that environment's aliases) — a subject tag "
                        "[alias] or a `work on <alias>` line selects it")
    p.add_argument("--also-address", action="append", help="another ss58 they sign with (confirmed seated)")
    p.add_argument("--role", default=None)
    p.add_argument("--link", action="append", help="a public link (repeatable; replaces the list)")
    p.add_argument("--field", action="append", help="a scalar person field, key=value (title, timezone, bio, …)")
    p.add_argument("--source", default=None, choices=list(da.REGISTRATION_SOURCES),
                   help="default: the existing record's, else manual")
    p.add_argument("--retire", action="store_true", help="file the record as retired (no longer looked up)")
    p.add_argument("--reactivate", action="store_true", help="a retired record becomes active again")

    p = sub.add_parser("reindex", help="rebuild /actants/index.yobj from the indexed records plus any named")
    p.add_argument("--address", action="append", help="an address to include that the index may not know")

    m = sub.add_parser("memory", help="read and write an actant's memory").add_subparsers(dest="memory_cmd",
                                                                                           required=True)
    p = m.add_parser("read")
    p.add_argument("--address", required=True)
    p.add_argument("--subject", action="append", help="a subject slug to load (repeat)")
    p.add_argument("--skill", action="append", help="a skill name to load (repeat)")
    p = m.add_parser("note")
    p.add_argument("--address", required=True)
    p.add_argument("--email-uuid", required=True)
    p.add_argument("--received-at", required=True, help="ISO 8601 — the shard key")
    p.add_argument("--status", default="processed", choices=list(da.NOTE_STATUSES))
    p.add_argument("--subject", default=None)
    p.add_argument("--asked", default=None)
    p.add_argument("--did", default=None)
    p.add_argument("--output", action="append", help="a lookup path written in the environment's databook")
    p.add_argument("--environment", default=None, help="the project_id it was processed in")
    p.add_argument("--subject-touched", action="append")
    p.add_argument("--decision", action="append", default=None,
                   help='a judgement call, as JSON {"question","answer","because","by","at"} (repeat)')
    p = m.add_parser("profile")
    p.add_argument("--address", required=True)
    p.add_argument("--summary", default=None)
    p.add_argument("--preferences", default=None, help="a JSON object")
    for name in ("subject", "skill"):
        p = m.add_parser(name)
        p.add_argument("--address", required=True)
        p.add_argument("--slug", required=True, help="the slug (subject) or name (skill)")
        p.add_argument("--one-liner", required=True)
        p.add_argument("--file", required=True, help="markdown file, or - for stdin")
    c = sub.add_parser("custodian", help="the custodian's own concierge: the story so far and its conversations "
                                         "(content.custodian_memory)").add_subparsers(dest="custodian_cmd", required=True)
    p = c.add_parser("context", help="what a session reads first: newest records whole, the rest as summaries")
    p.add_argument("--stories", type=int, default=7)
    p.add_argument("--conversations", type=int, default=10)
    p.add_argument("--budget-chars", type=int, default=60_000)
    p = c.add_parser("digest", help="every actant's memory notes since an instant")
    p.add_argument("--since", required=True, help="ISO 8601 UTC, YYYY-MM-DDTHH:MM:SSZ")
    p.add_argument("--limit", type=int, default=200)
    p = c.add_parser("story", help="file a day's chapter (re-filing a day supersedes it)")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    p.add_argument("--file", required=True, help="the chapter, markdown; - for stdin")
    p.add_argument("--summary", required=True)
    for flag in ("--question", "--ask", "--thread", "--source"):
        p.add_argument(flag, action="append")
    p.add_argument("--by", default=None, help="the writing model's id")
    p.add_argument("--mailed", default=None, help="the Gmail id of the mail that carried it")
    p = c.add_parser("conversation", help="keep a conversation's summary")
    p.add_argument("--channel", required=True, choices=["chat", "email"])
    p.add_argument("--summary", required=True)
    p.add_argument("--at", default=None, help="ISO 8601 UTC; default now")
    for flag in ("--decision", "--ask", "--follow-up"):
        p.add_argument(flag, action="append")
    p.add_argument("--thread", default=None)
    p.add_argument("--by", default=None)
    return ap


def _leaf_lister(tr):
    """`list_leaves(folder)` over the transport's shallow worktree, at origin's live root."""
    from content.navigate import NotInTree, walk_subtree_leaves

    held: dict = {}                              # ONE read of the live root per digest, on first use only

    def leaves(folder: str) -> list:
        if "root" not in held:
            held["root"] = tr.kl._origin_root()
        root = held["root"]
        if not root:
            return []
        try:
            return [p for p, _k in walk_subtree_leaves(tr.kl._proxy_store(), root, folder)]
        except NotInTree:
            return []
    return leaves


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "tenants":
        rows = load_tenants(args.tenants)
        print(json.dumps({"path": args.tenants or tenants_path(), "tenants": rows}, indent=2))
        return 0

    ctx = vcli.bind(args, required=True)
    print(vcli.describe(ctx), file=sys.stderr)
    now = _now()
    book, tr = open_book(args, ctx, now=now)
    try:
        code, result, message = run(args, book, now=now, deployment=ctx.deployment,
                                    registered_by=ctx.ss58 or getattr(tr.signer, "ss58_address", ""),
                                    list_leaves=_leaf_lister(tr))
    except ValueError as e:                          # a builder's refusal: a message, not a traceback
        print(f"refused: {e}", file=sys.stderr)
        return 2
    if message is None or not tr.staged:
        print(json.dumps(result, indent=2, sort_keys=True))
        return code
    if args.dry_run:
        print(json.dumps({"dry_run": True, "staged": tr.staged, "result": result}, indent=2, sort_keys=True))
        return code
    res = tr.push(message)
    ok = res.kind in ("fast_forward", "up_to_date")
    print(json.dumps({"push": res.kind, "origin_root": res.origin_root, "staged": tr.staged, "result": result},
                     indent=2, sort_keys=True))
    if not ok:
        print(f"push did not land ({res.kind}); conflicts={getattr(res, 'conflicts', None)}", file=sys.stderr)
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())

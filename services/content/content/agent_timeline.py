"""The agent timeline: a TEXT-FIRST timeline of what an agent did, filed in a department's data book.

`content.timeline` is the PHOTO timeline (a post needs photos). An agent's run produces text: "archived this
advisory", "ran, here is the report", "filed an issue", "scanned these codebooks". This module is that
timeline, kept beside the photo one and sharing nothing with it but the book.

Structure (yObjs through the one validate gate; the type is BOOK-LOCAL `/.ytypes/`):

    /timeline/<YYYY>/<MM>/<DD>/<HHMMSSZ>-<8hex>.yobj     agent_timeline_entry

The file name starts with the UTC time of `posted_at`, so lexical path order IS time order; the 8 hex
characters keep two entries in the same second apart.

`kind` is a closed set (`KINDS`). `refs` point at what the entry is about: book paths (`/com/example/...`)
or `metarium://` URIs. For an `archived_item` entry the first ref is the `archived_article` record at its
reverse-domain path (`content.reverse_domain`; the capture itself is the Reading Room's), and `index_path` is the
DATE-PATH index into it, `/articles/<YYYY>/<MM>/<DD>/<HHMM>-<slug>` (`article_index_path`): the timeline's way
in to the reverse-domain record. `index_path` is required on `archived_item` and optional on the other kinds.

The second half of the module is the AGENT RUN plumbing (`ops/agent-run-log.py` uses it): the identity rule
(an agent tool runs only as a disposable AGENT identity, never a person's), the vault env, and a book adapter
over kilai's SHALLOW worktree so the same filing code that runs on a `TreeBook` in tests stages into one push
on a live book.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID, uuid4, uuid5

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .navigate import NotInTree
from .schema import validate_yobj

TIMELINE_PREFIX = "/timeline/"
ENTRY_YTYPE = "/ytypes/agent_timeline_entry/"
ARCHIVED_ITEM, RUN_LOG, ISSUE_FILED, SCAN = "archived_item", "run_log", "issue_filed", "scan"
KINDS = (ARCHIVED_ITEM, RUN_LOG, ISSUE_FILED, SCAN)
CAPTION_MAX = 4000
_UUID_NS = UUID("3f0c6b2e-8d41-4a77-b5e9-1c2d7a9e0f53")
_AGENT_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_INDEX_PATH_RE = re.compile(r"/articles/\d{4}/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])/([01]\d|2[0-3])[0-5]\d-[a-z0-9-]{1,80}")
_ENTRY_NAME_RE = re.compile(r"/timeline/\d{4}/\d{2}/\d{2}/\d{6}Z-[0-9a-f]{8}\.yobj")

_ENTRY_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "agent_timeline_entry", "label": "Agent Timeline Entry",
    "description": "Book-local: one entry on an agent's text timeline: when, what kind of act, a caption, "
                   "the book paths or metarium:// URIs it is about, and which agent run posted it.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"posted_at": {"type": "string"},
                              "kind": {"type": "string", "enum": list(KINDS)},
                              "caption": {"type": "string"},
                              "refs": {"type": "array", "items": {"type": "string"}},
                              "agent": {"type": "string"},
                              "run_id": {"type": "string"},
                              "index_path": {"type": "string"}},
               "required": ["posted_at", "kind", "caption", "refs", "agent", "run_id"]},
}


class AgentTimelineError(ValueError):
    """An entry that cannot be filed as given (unknown kind, bad ref, bad agent slug or run id)."""


def _utc(when: Any) -> datetime:
    if when is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    if isinstance(when, str):
        when = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
    if not isinstance(when, datetime):
        raise AgentTimelineError(f"posted_at must be a datetime or ISO string, got {type(when).__name__}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).replace(microsecond=0)


def iso_z(when: Any) -> str:
    """`when` as the stored UTC `YYYY-MM-DDTHH:MM:SSZ` form (string order == time order)."""
    return f"{_utc(when):%Y-%m-%dT%H:%M:%SZ}"


def check_ref(ref: str) -> str:
    """A ref is an absolute book path (`/...`, no `..`) or a `metarium://` URI."""
    if not isinstance(ref, str) or not ref.strip() or any(c in ref for c in "\r\n\t"):
        raise AgentTimelineError(f"ref {ref!r} is not a book path or metarium:// URI")
    ref = ref.strip()
    if ref.startswith("metarium://") and len(ref) > len("metarium://"):
        return ref
    if ref.startswith("/") and ".." not in ref.split("/"):
        return ref
    raise AgentTimelineError(f"ref {ref!r} is not a book path (/...) or a metarium:// URI")


def check_agent(agent: str) -> str:
    if not isinstance(agent, str) or not _AGENT_RE.fullmatch(agent):
        raise AgentTimelineError(f"agent {agent!r} is not a slug ([a-z0-9-], e.g. mike-3ui2)")
    return agent


def check_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise AgentTimelineError(f"run_id {run_id!r} must be 1-128 of [A-Za-z0-9._-], starting alphanumeric")
    return run_id


def article_index_path(published_at: Any, slug: str) -> str:
    """The date-path index of an archived article: `/articles/<YYYY>/<MM>/<DD>/<HHMM>-<slug>` (UTC). The slug
    follows `content.reverse_domain`'s rule for a caller-given slug (normalised, never empty or all digits), so
    the index and the reverse-domain record end in the same name."""
    from .reverse_domain import ReverseDomainError, slug_for
    when = _utc(published_at)
    try:
        s = slug_for("http://index.invalid/", slug)
    except ReverseDomainError as e:
        raise AgentTimelineError(str(e)) from e
    return f"/articles/{when:%Y}/{when:%m}/{when:%d}/{when:%H%M}-{s}"


def check_index_path(index_path: str) -> str:
    slug = index_path.rsplit("/", 1)[-1][5:] if isinstance(index_path, str) else ""
    if (not isinstance(index_path, str) or not _INDEX_PATH_RE.fullmatch(index_path)
            or slug.isdigit() or slug != slug.strip("-")):
        raise AgentTimelineError(f"index_path {index_path!r} is not /articles/YYYY/MM/DD/<HHMM>-<slug>")
    return index_path


def ensure_local_type(book: Any, type_doc: dict, *, key: bytes, signer: Any) -> None:
    """Define `type_doc` in the book's `/.ytypes/` unless it is already there (read through `retrieve`, so
    a kilai staging adapter sees its own pending definition as well as the anchored one)."""
    try:
        book.retrieve(local_type_path(type_doc["name"]), key=key)
    except NotInTree:
        define_local_type(book, type_doc, key=key, signer=signer)


def file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any) -> str:
    """Validate (base + book-local type, schema required) then seal and file — the timeline.py convention."""
    validate_yobj(yobj, require_schema=True, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def entry_path(posted_at: Any, suffix: Optional[str] = None) -> str:
    when = _utc(posted_at)
    suffix = suffix or uuid4().hex[:8]
    return f"{TIMELINE_PREFIX}{when:%Y}/{when:%m}/{when:%d}/{when:%H%M%S}Z-{suffix}.yobj"


def post_entry(book: Any, *, kind: str, caption: str, refs: list, agent: str, run_id: str,
               posted_at: Any = None, index_path: Optional[str] = None, key: bytes, signer: Any) -> dict:
    """File one agent timeline entry. Returns `{"path", "entry"}`. Unknown kinds are refused, and an
    `archived_item` needs its `index_path` (`article_index_path`) and at least one ref (the record)."""
    if kind not in KINDS:
        raise AgentTimelineError(f"unknown timeline entry kind {kind!r} (one of {', '.join(KINDS)})")
    if index_path is not None:
        check_index_path(index_path)
    if kind == ARCHIVED_ITEM and (index_path is None or not refs):
        raise AgentTimelineError("an archived_item entry names its archived_article record in refs and its "
                                 "/articles/... index_path")
    if not isinstance(caption, str) or not caption.strip():
        raise AgentTimelineError("an entry needs a caption")
    if len(caption) > CAPTION_MAX:
        raise AgentTimelineError(f"caption is {len(caption)} characters; the most is {CAPTION_MAX}")
    refs = [check_ref(r) for r in (refs or [])]
    check_agent(agent)
    check_run_id(run_id)
    posted_iso = iso_z(posted_at)
    path = entry_path(posted_iso)
    name = path.rsplit("/", 1)[1][:-len(".yobj")]
    ensure_local_type(book, _ENTRY_TYPE_DOC, key=key, signer=signer)
    entry = {
        "ytype": ENTRY_YTYPE, "ytype_label": "Agent Timeline Entry",
        "name": name, "label": caption.strip().splitlines()[0][:120],
        "description": f"{kind} by {agent} (run {run_id})",
        "uuid": str(uuid5(_UUID_NS, f"agent_timeline_entry:{getattr(book, 'book_uuid', 'book')}:{path}")),
        "graph": [], "posted_at": posted_iso, "kind": kind, "caption": caption, "refs": refs,
        "agent": agent, "run_id": run_id, **({"index_path": index_path} if index_path else {}),
    }
    file_yobj(book, path, entry, key=key, signer=signer)
    return {"path": path, "entry": entry}


def read_entries(book: Any, *, key: bytes, newest_first: bool = True, kind: Optional[str] = None) -> list:
    """Every entry (each with its `path` added), in path order — which is time order. `kind` filters."""
    if kind is not None and kind not in KINDS:
        raise AgentTimelineError(f"unknown timeline entry kind {kind!r} (one of {', '.join(KINDS)})")
    try:
        leaves = list(book.walk(TIMELINE_PREFIX.rstrip("/")))
    except NotInTree:
        return []
    out = []
    for path, _kuri in leaves:
        if not _ENTRY_NAME_RE.fullmatch(path):
            continue                       # the photo timeline's manifest, or anything else under /timeline
        rec = json.loads(book.retrieve(path, key=key))
        if rec.get("ytype") != ENTRY_YTYPE or (kind is not None and rec.get("kind") != kind):
            continue
        out.append({**rec, "path": path})
    out.sort(key=lambda e: e["path"], reverse=newest_first)
    return out


# ---- the agent run: identity rule, env, and the shallow-worktree book ------------------------------------

class NotAnAgent(PermissionError):
    """The bound identity is not an agent; these tools never run as a person's identity."""


def require_agent(identity_json: Optional[dict], *, name: str = "the identity") -> None:
    """Refuse unless `identity_json` is an agent identity's record."""
    from . import operator_vault as ov
    is_agent = getattr(ov, "is_disposable_agent", None)
    if is_agent is not None:
        ok = bool(is_agent(identity_json))
    else:
        # fallback until mnem-core ships operator_vault.AGENT / is_disposable_agent: the record's own kind
        ok = (identity_json or {}).get("kind") == getattr(ov, "AGENT", "agent")
    if not ok:
        kind = (identity_json or {}).get("kind") or "operator"
        raise NotAnAgent(f"{name} is recorded as {kind!r}, not a disposable agent; agent tools never run as a "
                         f"person's identity. Switch the vault's active identity to the agent, or run with the "
                         f"agent's own MNEM_OPERATOR_VAULT.")


def bind_agent(root: str, deployment: Optional[str]) -> Any:
    """The vault's ACTIVE identity for `deployment` as an `OperatorContext`, refused unless it is an agent.
    No identity can be named: an agent run acts as whatever its own vault makes active."""
    from . import operator_vault as ov
    ctx = ov.choose(root, deployment, None, follow_active=True)
    require_agent(ctx.identity_json, name=f"{ctx.identity!r} on {ctx.deployment!r}")
    return ctx


#: the env values that carry WHO acts. An agent run takes them from its own vault only: one exported in the
#: calling shell (a person's seed, say) is dropped, so it can never sign an agent's push.
IDENTITY_ENV = ("MNEM_OPERATOR_MNEMONIC", "MNEM_KEYRING_PATH", "MNEM_RELAY_TOKEN", "MNEM_CONTENT_KEY_HEX")


def core_has_agent_kind(ov: Any = None) -> bool:
    """Does the installed mnem-core know the disposable agent kind (`operator_vault.AGENT` in `KINDS`, and
    `acts_as`, which lets an agent do an operator's acts)? mnem-core 0.20.0 does; 0.18.0 did not."""
    if ov is None:
        from . import operator_vault as ov
    agent = getattr(ov, "AGENT", None)
    return bool(agent) and callable(getattr(ov, "acts_as", None)) and agent in getattr(ov, "KINDS", (agent,))


def _refused_for_the_agent_kind(ov: Any, err: BaseException) -> bool:
    """Is `err` the vault layer refusing because it does not know the agent kind? Exactly when the installed core
    lacks the kind: an agent record then fails its very first check. A core that HAS the kind cannot refuse for
    want of it, so every refusal there is some other cause and is passed through as itself (K7 gate: matching
    the words "kind" and "agent" in a `BadIdentityRecord` also caught a misspelt kind, since 0.20.0's message
    lists every kind, `agent` included)."""
    return not core_has_agent_kind(ov)


def agent_env(ctx: Any, base_env: dict) -> dict:
    """The env a kilai stack is built from, filled from the agent's vault through `vault_cli.env_from_context`
    (the one vault-to-env mapping), with the identity-bearing values taken from the vault alone.

    Every refusal is `NotAnAgent` carrying the vault layer's own reason. The "predates the agent kind" advice
    is given only when that is the cause (`_refused_for_the_agent_kind`); a custodian run, a stale
    `MNEM_DEPLOYMENT` or any other refusal is passed through as itself. A vault that holds no seed for the
    agent is refused here too: its push could not be signed as the agent."""
    from mnem_core.ops import vault_cli as vc

    from . import operator_vault as ov
    base = {k: v for k, v in base_env.items() if k not in IDENTITY_ENV}
    refusal = getattr(vc, "Refusal", None)     # a SystemExit subclass: `except Exception` alone misses it
    caught = (Exception, refusal) if isinstance(refusal, type) else (Exception,)
    try:
        env = vc.env_from_context(ctx, base)
    except caught as e:  # noqa: BLE001 — every vault refusal becomes this tool's refusal, reason intact
        reason = str(e) or type(e).__name__
        if _refused_for_the_agent_kind(ov, e):
            raise NotAnAgent(
                f"the vault layer refused to build an env for agent {ctx.identity!r} ({reason}). The installed "
                f"mnem-core predates the agent identity kind (operator_vault.AGENT / acts_as); install the "
                f"mnem-core that adds it (0.20.0) to push as an agent.") from e
        raise NotAnAgent(f"the vault layer refused to build an env for agent {ctx.identity!r}: {reason}") from e
    if not env.get("MNEM_OPERATOR_MNEMONIC"):
        raise NotAnAgent(f"agent {ctx.identity!r} on {ctx.deployment!r} has no seed in its vault (no "
                         f"sr25519_mnemonic in keys/join-keys.json), so nothing could sign its push as the agent; "
                         f"an exported MNEM_OPERATOR_MNEMONIC is never used in its place.")
    return env


def signer_is(signer: Any, ss58: str) -> bool:
    """Does `signer` hold the key `ss58` names (any ss58 prefix)?"""
    from . import operator_vault as ov
    have = str(getattr(signer, "ss58_address", "") or "")
    same = getattr(ov, "_same_key", None)
    return bool(have and ss58) and (same(have, ss58) if same else have == ss58)


class KilaiStagingBook:
    """The `book` surface this module files through, over a SHALLOW kilai worktree
    (`KilaiLocal(shallow=True)`): `file` stages into the worktree's buffered log (bytes durable at origin,
    nothing anchored), `retrieve` reads the pending log first and then origin's tree, pinned to the root seen
    when the adapter was made. One `KilaiLocal.push_shallow` then lands everything as one commit."""

    def __init__(self, kl: Any, *, recorded_at: Optional[str] = None):
        self.kl = kl
        self.book_uuid = kl.origin.book_uuid
        self.recorded_at = recorded_at or iso_z(None)
        self._root = kl.root_kuri          # one chain read for the whole run

    def file(self, path: str, data: bytes, *, key: bytes = b"", signer: Any = None, ytype: Optional[str] = None,
             file_arikuri: bool = True) -> str:          # noqa: ARG002 — staging seals with the worktree's key
        kw = {"ytype": ytype} if ytype else {}
        return self.kl.stage(path, data, recorded_at=self.recorded_at, **kw)

    def retrieve(self, path: str, *, key: bytes = b"") -> bytes:   # noqa: ARG002
        from .cascade import normalize_path
        p = normalize_path(path)
        for action in reversed(self.kl.pending_log.actions):
            if action.path == p:
                if action.kind != "add" or not action.content_kuri:
                    raise NotInTree(p)
                return self.kl.read_kuri(action.content_kuri)
        if not self._root:
            raise NotInTree(f"{p} (the book has nothing anchored yet)")
        return self.kl.read_shallow(p, root=self._root)

    def staged_paths(self) -> list:
        return [a.path for a in self.kl.pending_log.actions]


def open_agent_worktree(dep_dir: str, book_uuid: str, channel_id: int):  # pragma: no cover — live wiring
    """A SHALLOW kilai clone of (book, channel) under `dep_dir`, built from the process env (`agent_env`
    applied by the caller): `(kl, key, signer)`. Copies nothing; the caller must have imported `bootstrap`
    (it registers the stack wiring `build_stacks` uses)."""
    import os

    from mnem_core.kilai import KilaiLocal
    from mnem_core.kilai_stacks import build_stacks, save_worktree
    origin_stack, local_stack, key, signer = build_stacks(dep_dir, book_uuid, channel_id, shallow=True)
    kl = KilaiLocal.clone(origin_book_uuid=book_uuid, origin_channel_id=channel_id, origin_stack=origin_stack,
                          local_stack=local_stack, key=key,
                          project_path=os.path.join(dep_dir, "clone-project.json"), signer=signer, shallow=True)
    save_worktree(dep_dir, kl)
    return kl, key, signer

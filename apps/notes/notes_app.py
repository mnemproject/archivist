"""The **notes** app — the reference minimal mnem application: the code a runtime executes over its books.

This is the payload an app-creator forks into a code book (docs/mnem-application-runtime.md). An app is just:
  1. a DATA MODEL — the book-local `note` yType its content validates against;
  2. a PARAMS contract — the closed shape of each public write kind (`create_note`);
  3. a WRITE handler — what the runtime does with an AuthorizedIntent (file a note into the data book);
  4. the WIRING — compose (1)-(3) with the §4 gate into build_app_runtime_service.

Nothing here touches infrastructure: the same code runs local or on Cloud Run, writing via the runtime's own
actant key to whatever data book its app_runtime config binds (resolved from channel_config at startup). Notes
are date-sharded (`notes/<YYYY-MM>/<DD>/<uuid>.yobj`, YFF-3) so a book scales to thousands without an
unbounded flat folder."""
from __future__ import annotations

from typing import Any, Callable, Optional
from uuid import UUID, uuid5

NOTE_YTYPE = "/ytypes/note/"
NOTE_FOLDER = "notes"
_NOTE_NS = UUID("c1a2b3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d")

# 1 · the data-model CORE — a book-local type the app's content validates against (schema-first).
NOTE_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "note", "label": "Note",
    "description": "One note in a notes app: a body, an author (the authenticated caller), a created_at "
                   "timestamp (the stable shard key), and an optional title.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object",
               "properties": {"body": {"type": "string"}, "title": {"type": "string"},
                              "author": {"type": "string"}, "created_at": {"type": "string"}},
               "required": ["body", "author", "created_at"]},
}


def note_shard_path(created_at: str, note_uuid: str) -> str:
    """The date-shard leaf path `notes/<YYYY-MM>/<DD>/<uuid>.yobj`, keyed on the STABLE created_at, so the
    book scales without an unbounded flat folder. created_at is an ISO-8601 instant (YYYY-MM-DDT…)."""
    date = created_at[:10]                                 # YYYY-MM-DD
    if len(date) < 10 or date[4] != "-" or date[7] != "-":
        raise ValueError(f"created_at must start with an ISO date (YYYY-MM-DD…), got {created_at!r}")
    return f"/{NOTE_FOLDER}/{date[:7]}/{date[8:10]}/{note_uuid}.yobj"


def build_note(body: str, author: str, created_at: str, *, title: Optional[str] = None) -> dict:
    """A schema-valid `note` yObj. `uuid` is deterministic on (author, created_at, body) so an identical
    re-submission supersedes rather than duplicates (idempotent with the gate's replay defense)."""
    if not body:
        raise ValueError("a note needs a body")
    if not author:
        raise ValueError("a note needs an author (the authenticated caller)")
    yobj: dict = {
        "ytype": NOTE_YTYPE, "ytype_label": "Note",
        "name": (title or body)[:60], "label": title or "note",
        "description": f"note by {author} at {created_at}",
        "uuid": str(uuid5(_NOTE_NS, f"note:{author}:{created_at}:{body}")),
        "graph": [],
        "body": body, "author": author, "created_at": created_at,
    }
    if title is not None:
        yobj["title"] = title
    return yobj


def notes_params_registry() -> Any:
    """The closed params contract for the notes app's one public write kind, `create_note`."""
    from app_runtime.params import Field, ParamsRegistry, ParamsSpec
    r = ParamsRegistry()
    r.register(ParamsSpec("create_note", {"body": Field("string", required=True),
                                          "title": Field("string")}))
    return r


def _ensure_note_type(book: Any, *, key: bytes, signer: Any) -> None:
    """Lazily register the book-local `note` yType (idempotent) — the same `_ensure_type` pattern as
    `content.session`. Runs once per book (subsequent writes find it already resolved)."""
    from content.book_local_types import define_local_type, local_type_path
    from content.navigate import NotInTree

    try:
        book.resolve(local_type_path("note"))
    except NotInTree:
        define_local_type(book, NOTE_LOCAL_TYPE, key=key, signer=signer)


def make_notes_write(data_book: Any, *, key: bytes, signer: Any,
                     now_fn: Callable[[], str]) -> Callable[[Any], dict]:
    """A `write(AuthorizedIntent) -> {root_kuri, path, note_uuid}` — the runtime's actant write for the notes
    app. Files a `note` (built from the validated params + the authenticated caller_id) date-sharded into the
    data book, returning the new anchor coordinates. `now_fn()` supplies the created_at instant (injected for
    deterministic tests). This is the whole app-specific server logic."""
    from content.book_local_types import book_local_resolver
    from content.schema import validate_yobj
    from content.tree import canonical_json

    def write(authorized: Any) -> dict:
        note = build_note(authorized.params["body"], authorized.caller_id, now_fn(),
                          title=authorized.params.get("title"))
        _ensure_note_type(data_book, key=key, signer=signer)
        validate_yobj(note, strict=True, require_schema=True,
                     load=book_local_resolver(data_book, key=key))
        path = note_shard_path(note["created_at"], note["uuid"])
        data_book.file(path, canonical_json(note).encode("utf-8"), key=key, signer=signer, ytype=NOTE_YTYPE)
        return {"root_kuri": data_book.root_kuri, "path": path, "note_uuid": note["uuid"]}

    return write


def build_notes_service(app_runtime: dict, env: str, *, data_book: Any, key: bytes, signer: Any,
                        data_book_uuid: str, authenticate: Callable, is_actant: Callable,
                        nonce_store: Any, now_ts_fn: Callable[[], int], now_iso_fn: Callable[[], str],
                        build_credential: Callable[[dict], Any]) -> Any:
    """Compose the whole notes app into a servable runtime: the §4 gate (notes params + create_note→data_book
    authority + the injected authenticate/is_actant/nonce) driving the notes write. Returns a FastAPI app."""
    from app_runtime.gate import RuntimeGate
    from app_runtime.service import build_app_runtime_service

    gate = RuntimeGate(app_runtime, notes_params_registry(), nonce_store, env=env,
                       kind_targets={"create_note": {data_book_uuid}},
                       authenticate=authenticate, is_actant=is_actant)
    write = make_notes_write(data_book, key=key, signer=signer, now_fn=now_iso_fn)
    return build_app_runtime_service(app_runtime, env, gate=gate, write=write,
                                     build_credential=build_credential, now_fn=now_ts_fn)

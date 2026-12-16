"""The index PROJECTION-write endpoint (W2) — the master side of custodian write-through.

    POST /books/{book}/projection        {token, delegation, root_kuri, paths}  → 200
    POST /books/{book}/projection/stamp  {token, delegation, rows, commit, added} → 200  (IX1b round 3)

A book's lookup-path projection (`root_kuri` + every logical path → its kuri) is NON-SECRET and fully
rebuildable, so the master index accepts it from a remote ACTANT rather than forcing the writer to run on
the node. Auth is the SAME R3 write pair as `/ingest` (`content.reqauth.authorize_write` — the proven
address must be an ACTANT of the book's channel; reads gate on listeners, writes on actants), PLUS a
content-binding check (`token.kuri == projection_kuri(root_kuri, paths)`) so a signed push cannot be
replayed onto a different projection — exactly mirroring the ingest surface's `expected_kuri` guard.

On success it `put_book`s the projection into the master repository. This is what closes the joiner-read
403: the custodian's local write-through (via `TeeRepository`/`RemoteIndexRepository`) now lands the
projection here too, so a granted remote reader resolves path→kuri off the index it actually reads."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

#: Stamped on THIS route's refusals: the refusing revision understands the IX1b row facts. A pusher whose
#: facts-bearing push is refused degrades to a facts-less retry ONLY when this marker is absent — i.e. when
#: an index revision older than IX1b refused it (see `content.index_sync.RemoteIndexRepository.put_book`).
ROW_FACTS_MARKER = "row_facts"
from pydantic import BaseModel

from .app import DelegationModel, TokenModel


class ProjectionRequest(BaseModel):
    token: TokenModel
    delegation: DelegationModel
    root_kuri: str
    paths: Dict[str, str]
    # The carried per-path facts (see `Repository.put_book`). Optional so a pusher that predates them
    # still validates: `projection_kuri` omits an absent map's key, giving the same digest both sides
    # computed before these fields existed.
    ytypes: Optional[Dict[str, str]] = None
    sizes: Optional[Dict[str, int]] = None
    # The IX1b row facts, signed in the same digest when present: the leaves' type ancestry, and the
    # landed commit this projection is at (`{kuri, committed_at}`). A push that lands BEFORE the adopt
    # task sets the root, so the adopt then answers `current` — without these its rows would stay
    # unstamped for good.
    ancestry: Optional[Dict[str, List[str]]] = None
    commit: Optional[Dict[str, Optional[str]]] = None


class StampRequest(BaseModel):
    """`POST /books/{book}/projection/stamp` (IX1b gate round 3): stamp `rows` (`{path: kuri}` — each
    row only while still at that kuri) with `commit` (`{kuri, committed_at}`), fill-if-absent; `added` names
    the rows this commit ADDED (the only ones whose unknown `created_*` fills). All three are signed in the
    token's digest (`content.index_sync.stamp_kuri`)."""
    token: TokenModel
    delegation: DelegationModel
    rows: Dict[str, str]
    commit: Dict[str, str]
    added: List[str] = []


def add_projection_route(app: FastAPI, repository: Any,
                         authorize_projection: Callable[[Any, Any], bool],
                         routing_check: Callable[[str], None] | None = None,
                         metrics: Any = None) -> None:
    """Mount `POST /books/{book}/projection`. `repository` is the master `Repository` (`put_book`);
    `authorize_projection(token, delegation) -> bool` is the injected R3 write verdict (bound to the
    channel's ACTANT set) — the same closure `/ingest` uses, so the wall lives in one place.
    `routing_check` (optional) is the app's routing pre-gate: a custodian pushing a MOVED channel's
    projection to the old master is exactly the traffic that must learn the new endpoint (421).
    `metrics` (optional, Stage 3) counts the projection push as a `write` verdict (accepted ok / 403
    deny); the 421 pre-gate raises before any count."""

    @app.post("/books/{book_uuid}/projection")
    def put_projection(book_uuid: str, req: ProjectionRequest) -> dict:
        if routing_check is not None:
            routing_check(book_uuid)                  # 421 raises here → uncounted (not this index's)
        from content.index_sync import projection_kuri  # lazy: content is a sibling service
        from content.reqauth import Delegation, RequestToken

        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        # signature must be over THIS book and THIS projection (checked before the actant verdict); uniform
        # 403, no leak of why.
        # the carried facts are INSIDE the digest, so a push cannot have its ytype labels rewritten while
        # its paths stay signed
        ok = (token.book == book_uuid
              and token.kuri == projection_kuri(req.root_kuri, req.paths, req.ytypes, req.sizes,
                                                req.ancestry, req.commit)
              and authorize_projection(token, delegation))
        if metrics is not None:
            metrics.record(book_uuid, "write", bool(ok))
        if not ok:
            # the same uniform refusal (no leak of why), plus the marker that this revision takes the
            # row facts — so a refused pusher never mistakes it for an old index and drops them
            return JSONResponse(status_code=403,
                                content={"detail": "not authorized", ROW_FACTS_MARKER: "supported"})
        from content.index_refresh import row_fact_kwargs, valid_committed_at
        commit = None
        if req.commit and isinstance(req.commit.get("kuri"), str):
            # signed by an actant, still writer-controlled: an unusable time is UNKNOWN, never a wedge
            commit = {"kuri": req.commit["kuri"],
                      "committed_at": valid_committed_at(req.commit.get("committed_at"))}
        repository.put_book(book_uuid, root_kuri=req.root_kuri, paths=req.paths,
                            ytypes=req.ytypes, sizes=req.sizes,
                            **row_fact_kwargs(repository, req.ancestry, commit))
        return {"status": "written", "book_uuid": book_uuid, "paths": len(req.paths)}

    from content.index_refresh import supports_stamp  # lazy: content is a sibling service
    if not supports_stamp(repository):
        return                  # no stamp route: a pusher's stamp is a 404, "this index cannot stamp"

    @app.post("/books/{book_uuid}/projection/stamp")
    def stamp_projection(book_uuid: str, req: StampRequest) -> dict:
        """STAMP rows the custodian's write-through projected before their commit was known (IX1b gate
        round 3) — the master side of `RemoteIndexRepository.stamp_rows`. The custodian's tee reports no
        delta (the mirror has none), so its write-through lands here WHOLESALE with no commit and sets
        the root; the adopt then answers `current`, and a later wholesale push never fills. So the commit
        is brought here by name, and applied by the SAME `stamp_rows` every backend has: fill-if-absent,
        conditional on each row's current kuri, touching nothing else. Signed and authorized exactly as
        the projection push above (the digest `stamp_kuri` covers rows, commit and `added`; the same
        actant verdict), and a refusal carries the same `row_facts` marker.

        THE STAMP'S CONTENTS ARE PUSHER-TRUSTED. `commit.kuri` and `committed_at` are checked for shape
        only — not against a commit object, the store or the chain. Any actant of the book can stamp any
        of its unstamped rows, at their current kuri, with any well-formed commit. That is bounded by
        fill-if-absent (a stamp never overwrites one that is present) and restated by the backfill
        (`ops/backfill-index-facts.py`), which replays the chain and states the rows outright; and the
        pushers are actants, the same hands that write the chain. A cross-book push is refused by
        `token.book == book_uuid` below: `authorize_projection` proves the actant seat for `token.book`,
        so without that check an actant of X could stamp Y. A failed stamp POST is NOT retried by the
        pusher: through the tee it is a warning, and the backfill is the repair."""
        if routing_check is not None:
            routing_check(book_uuid)                  # 421 raises here → uncounted (not this index's)
        from content.index_sync import stamp_kuri
        from content.reqauth import Delegation, RequestToken

        token = RequestToken(**req.token.model_dump())
        delegation = Delegation(**req.delegation.model_dump())
        ok = (token.book == book_uuid
              and token.kuri == stamp_kuri(req.rows, req.commit, req.added)
              and authorize_projection(token, delegation))
        if metrics is not None:
            metrics.record(book_uuid, "write", bool(ok))
        if not ok:
            return JSONResponse(status_code=403,
                                content={"detail": "not authorized", ROW_FACTS_MARKER: "supported"})
        from content.index_refresh import valid_committed_at
        kuri = req.commit.get("kuri")
        if not isinstance(kuri, str) or not kuri:
            return JSONResponse(status_code=422, content={"detail": "commit.kuri required",
                                                          ROW_FACTS_MARKER: "supported"})
        # signed by an actant, still writer-controlled: an unusable time is UNKNOWN, never a wedge
        commit = {"kuri": kuri, "committed_at": valid_committed_at(req.commit.get("committed_at"))}
        n = repository.stamp_rows(book_uuid, req.rows, commit=commit, added=req.added)
        return {"status": "stamped", "book_uuid": book_uuid, "stamped": n}

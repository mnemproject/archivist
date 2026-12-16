"""The new side becomes the archive: the mirror, the index, and the switch-over (A8.5b,
docs/arann-move-build-plan.md §3.5).

THE MIRROR. Before the switch-over the new side runs everything but its processor (there is one processor
per archive, and until the switch-over it is the old side's). A service is held back by a PAUSE marker,
`{data}/paused/<service>` (`launch.paused_marker`): `up` leaves it waiting, saying why. `pause` writes the
marker and stops the service; `resume` removes it.

THE INDEX. The new index is filled from the chain and the copied content: for each book, its projection is
the keyless walk of its tree at the root the chain holds (`content.index_refresh.projection_rows`, the walk
`ops/sync-index-projection.py` uses), put through the index's own actant-gated write (a pusher signed with
the custodian's key). It is checked by the index's public `GET /books/<uuid>/root_kuri`: every book's root
there must be the chain's.

THE SWITCH-OVER (`switch_over`), in the plan's order (§3.5), each part idempotent and saved as it ends:
   1. pause the old side's writers (the person's step on a remote side; `pause` on this machine's);
   2. a final content delta, until settled;
   3. the INDEX, settled against the chain: read every book's root AT FINALITY, check every book whole on
      the new store, re-project the index, then read the roots again — if any moved (the Reading Room
      still files to the old side until step 6), go round again with the new roots, a few times at most —
      and check the index holds the chain's roots;
   4. refresh the keyring from the escrow (a book made during the move), BEFORE the processor starts;
   5. lift the new processor's pause and bring the new side fully up (the watcher depends on the
      processor, so it waited too);
   6. re-join the Reading Room to the new side (`arann room`): new filings go to the new store from here;
   7. a last delta, while the old store is still up (what landed there before the re-join), and the
      index settled again for any book whose root moved;
   8. stop the old side's services (their data stays; `arann retire` removes it later, on the person's word).
Reads keep working throughout. The journal keeps only small summaries per part.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from .launch import paused_marker

Say = Callable[[str], None]


class SwitchError(RuntimeError):
    """A check of the switch-over failed; the message says which and what."""


# ---- pause / resume --------------------------------------------------------------------------------

def pause(data: Path, service: str, *, why: str, stop: Optional[Callable[[], Any]] = None) -> None:
    """Hold `service` back: the marker first (so nothing restarts it), then stop it if it runs. A RUNNING
    service must be paused with its `stop` (which unloads its unit): left running, launchd/systemd would
    restart it into the pause every few seconds."""
    marker = paused_marker(data, service)
    marker.parent.mkdir(parents=True, exist_ok=True)
    tmp = marker.with_name(f".{service}.tmp")
    tmp.write_text(why.replace("\n", " ") + "\n")
    os.replace(tmp, marker)
    if stop is not None:
        stop()


def resume(data: Path, service: str) -> None:
    paused_marker(data, service).unlink(missing_ok=True)


def is_paused(data: Path, service: str) -> bool:
    return paused_marker(data, service).exists()


# ---- the chain's books -----------------------------------------------------------------------------

def chain_books(mb: Any) -> list[dict]:
    """Every book on the chain with a root, read AT GRANDPA FINALITY in one pinned read per channel
    (`channel_state_finalized`): `{channel, book_uuid, root_kuri, commit, block, attested, attested_error}`.
    `attested` is None when the chain client cannot list them; `attested_error` then says why, and the
    book check covers the tree."""
    from content.book_id import book_uuid
    from content.replicate import list_attested
    genesis = mb.genesis_hash()
    out = []
    for ch in range(1, int(mb.total_channels() or 0) + 1):
        st = mb.channel_state_finalized(ch) if hasattr(mb, "channel_state_finalized") else {
            "root": mb.channel_custodian_metadata(ch), "commit_kuri": mb.channel_commit_head(ch),
            "block_number": None, "finalized": False}
        root = st.get("root")
        if not root:
            continue
        uuid = book_uuid(genesis, ch)
        attested, err = list_attested(mb, ch, book=uuid, covers=root, quiet=True)
        out.append({"channel": ch, "book_uuid": uuid, "root_kuri": root, "commit": st.get("commit_kuri"),
                    "block": st.get("block_number"), "attested": attested, "attested_error": err})
    return out


# ---- the index -------------------------------------------------------------------------------------

def reproject(client: Any, books: list[dict], pusher: Any, *, say: Say = print) -> dict:
    """Put every book's projection (the keyless walk of its tree on the new store) into the new index.
    A book whose write the index REFUSES (403: the custodian is not an actant of that book's channel,
    such as another seat's own principal book) is listed, not fatal: its owner's next filing projects
    it, as on any index. Any other failure stops."""
    from content.index_refresh import projection_rows, row_fact_kwargs
    from content.index_sync import IndexPushError

    from .contentsync import book_store
    done, refused = {}, []
    for b in books:
        rows = projection_rows(book_store(client, b["book_uuid"]), b["root_kuri"], head_commit_kuri=b.get("commit"))
        try:
            pusher.put_book(b["book_uuid"], root_kuri=b["root_kuri"], paths=rows["upserts"], ytypes=rows["ytypes"],
                            sizes=rows["sizes"], **row_fact_kwargs(pusher, rows.get("ancestry"), rows.get("commit")))
        except IndexPushError as e:
            if "403" not in str(e):
                raise
            refused.append(b["book_uuid"])
            continue
        done[b["book_uuid"]] = len(rows["upserts"])
    say(f"  index: {len(done)} books re-projected" + (f", {len(refused)} not ours to project" if refused else ""))
    return {"projected": done, "refused": refused}


def _get_json(url: str, timeout: float = 10.0) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SwitchError(f"the new index did not answer at {url} ({type(e).__name__})") from None


def check_index(index_url: str, books: list[dict], *, get: Callable[[str], tuple[int, dict]] = _get_json) -> dict:
    """Every book's root in the new index is the chain's (`GET /books/<uuid>/root_kuri`)."""
    base = index_url.rstrip("/")
    wrong = []
    for b in books:
        code, body = get(f"{base}/books/{b['book_uuid']}/root_kuri")
        have = body.get("root_kuri") if code == 200 else None
        if have != b["root_kuri"]:
            wrong.append(f"{b['book_uuid']} (index {have or 'none'}, chain {b['root_kuri']})")
    if wrong:
        raise SwitchError(f"the new index disagrees with the chain for {len(wrong)} book(s): {'; '.join(wrong[:3])}")
    return {"books": len(books)}


# ---- the switch-over -------------------------------------------------------------------------------

class SwitchOps(Protocol):
    def pause_old(self) -> dict: ...
    def delta(self) -> dict: ...
    def books(self) -> list[dict]: ...                 # every book's root, read AT FINALITY
    def check_books(self, books: list[dict]) -> dict: ...
    def reproject(self, books: list[dict]) -> dict: ...
    def check_index(self, books: list[dict]) -> dict: ...
    def refresh_keyring(self) -> dict: ...
    def start_new_side(self) -> dict: ...              # lift the processor's pause; a full `up`
    def room_join(self) -> dict: ...
    def stop_old(self) -> dict: ...


ORDER = ("pause-old", "final-delta", "index", "refresh-keyring", "start-new-side", "room-join", "last-delta",
         "last-index", "stop-old")
SETTLE_ROUNDS = 4


def _roots(books: list[dict]) -> dict:
    return {b["book_uuid"]: b["root_kuri"] for b in books}


def settle_index(ops: SwitchOps, *, only_moved_since: Optional[dict] = None, refused: Optional[list] = None,
                 say: Say = print) -> dict:
    """Books checked whole, the index re-projected and checked, against roots that did not move meanwhile.
    `only_moved_since` (roots from an earlier settle) limits the work to books whose root moved since."""
    for round_ in range(1, SETTLE_ROUNDS + 1):
        books = ops.books()
        todo = [b for b in books if only_moved_since is None or only_moved_since.get(b["book_uuid"]) != b["root_kuri"]]
        skip = set(refused or [])
        if todo:
            ops.check_books(todo)
            skip |= set((ops.reproject(todo) or {}).get("refused") or [])
        refused = sorted(skip)
        again = ops.books()
        if _roots(again) == _roots(books):
            ops.check_index([b for b in again if b["book_uuid"] not in skip])
            return {"books": len(again), "reprojected": len(todo) - len(refused), "refused": refused,
                    "rounds": round_, "roots": _roots(again)}
        say(f"  index: roots moved while settling (round {round_}); again")
        only_moved_since = _roots(books)
    raise SwitchError(f"the books kept changing through {SETTLE_ROUNDS} rounds; is the old side still filing? "
                      f"(its writers should be paused)")


@dataclass
class SwitchState:
    """What is done, saved by the caller after each part (`on_done`, e.g. into the move journal), so a
    killed switch-over continues where it stopped."""
    done: dict
    on_done: Optional[Callable[[str, Any], None]] = None

    def run(self, name: str, fn: Callable[[], Any]) -> Any:
        if name in self.done:
            return self.done[name]
        out = fn()
        self.done[name] = out
        if self.on_done is not None:
            self.on_done(name, out)
        return out


def switch_over(ops: SwitchOps, state: Optional[SwitchState] = None, *, say: Say = print) -> dict:
    """The switch-over, part by part (`ORDER`). Parts already in `state.done` are not run again."""
    st = state or SwitchState(done={})
    st.run("pause-old", ops.pause_old)
    st.run("final-delta", ops.delta)
    first = st.run("index", lambda: settle_index(ops, say=say))
    st.run("refresh-keyring", ops.refresh_keyring)
    st.run("start-new-side", ops.start_new_side)
    st.run("room-join", ops.room_join)
    st.run("last-delta", ops.delta)                    # the old store is still up here
    st.run("last-index", lambda: settle_index(ops, only_moved_since=first["roots"], refused=first.get("refused"),
                                              say=say))
    st.run("stop-old", ops.stop_old)
    say("  switch-over: the new side is the archive")
    return {k: ({kk: vv for kk, vv in st.done[k].items() if kk != "roots"} if isinstance(st.done[k], dict)
                else st.done[k]) for k in ORDER}

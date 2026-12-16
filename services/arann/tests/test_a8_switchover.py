"""A8.5b: the mirror (a paused processor), the index (re-projected from the copied content, checked
against the chain's roots) and the switch-over's order, which resumes after a kill without repeating a
part that finished."""
import json

import pytest

from arann import cli, launch, switchover as so
from content.cloud_store import CloudObjectStoreBackend, InMemoryObjectStore
from content.store import ContentStore

BOOK = "11111111-1111-4111-8111-111111111111"


# ---- pause -----------------------------------------------------------------------------------------

def test_a_paused_service_waits_with_the_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert cli.main(["init", "home"]) == 0
    m = cli.open_manifest("home")
    stopped = []
    so.pause(m.data, "processor", why="the switch-over has not happened yet", stop=lambda: stopped.append(1))
    assert stopped == [1] and so.is_paused(m.data, "processor")
    why = launch.not_ready(m, m.service("processor"), {"PATH": "/usr/bin"})
    assert "processor is paused (the switch-over has not happened yet)" in why
    so.resume(m.data, "processor")
    assert not so.is_paused(m.data, "processor")
    after = launch.not_ready(m, m.service("processor"), {"PATH": "/usr/bin"}) or ""
    assert "paused" not in after


# ---- the chain's books -----------------------------------------------------------------------------

class FakeMnembook:
    def __init__(self, roots, commits=None):
        self.roots, self.commits = roots, commits or {}

    def genesis_hash(self):
        return "0x" + "11" * 32

    def total_channels(self):
        return max(self.roots) if self.roots else 0

    def channel_state_finalized(self, ch):
        return {"root": self.roots.get(ch), "commit_kuri": self.commits.get(ch), "block_number": 40, "finalized": True}

    def list_arikuris(self, ch, **_kw):
        return []


def test_chain_books_lists_every_book_with_a_root_at_finality():
    from content.book_id import book_uuid
    books = so.chain_books(FakeMnembook({1: "blake3://" + "a" * 64, 3: "blake3://" + "b" * 64}, {3: "blake3://" + "c" * 64}))
    assert [b["channel"] for b in books] == [1, 3] and all(b["block"] == 40 for b in books)
    assert books[1]["book_uuid"] == book_uuid("0x" + "11" * 32, 3) and books[1]["commit"] == "blake3://" + "c" * 64


# ---- the index -------------------------------------------------------------------------------------

def a_book(client):
    from content.tree import Entry, build_list_yobj, canonical_json
    st = ContentStore(CloudObjectStoreBackend(client, prefix=f"{BOOK}/"))
    leaf = st.put(b"a sealed leaf")
    folder = build_list_yobj("/", [Entry(name="hello.txt", ytype="/ytypes/file/", yobj="hello.txt", kuri=leaf,
                                         size=13)])
    root = st.put(canonical_json(folder).encode())
    return {"channel": 3, "book_uuid": BOOK, "root_kuri": root, "commit": None, "attested": []}


class Pusher:
    def __init__(self, refuse=()):
        self.books, self.refuse = {}, set(refuse)

    def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None, **_facts):
        from content.index_sync import IndexPushError
        if book_uuid in self.refuse:
            raise IndexPushError(f"projection push for {book_uuid} rejected (403): not an actant")
        self.books[book_uuid] = {"root_kuri": root_kuri, "paths": dict(paths)}


def test_reproject_puts_each_books_walk_at_the_chains_root():
    client = InMemoryObjectStore()
    b = a_book(client)
    p = Pusher()
    out = so.reproject(client, [b], p, say=lambda s: None)
    assert p.books[BOOK]["root_kuri"] == b["root_kuri"] and out["projected"][BOOK] == len(p.books[BOOK]["paths"]) > 0


def test_a_book_the_index_refuses_is_listed_not_fatal():
    client = InMemoryObjectStore()
    b = a_book(client)
    out = so.reproject(client, [b], Pusher(refuse=[BOOK]), say=lambda s: None)
    assert out == {"projected": {}, "refused": [BOOK]}


def test_an_unreachable_index_is_a_switch_error():
    with pytest.raises(so.SwitchError, match="did not answer"):
        so._get_json("http://127.0.0.1:1/books/x/root_kuri", timeout=1)


def test_check_index_compares_every_root_with_the_chains():
    b = {"book_uuid": BOOK, "root_kuri": "blake3://" + "a" * 64}
    good = lambda url: (200, {"root_kuri": b["root_kuri"]})  # noqa: E731
    assert so.check_index("http://127.0.0.1:8067", [b], get=good) == {"books": 1}
    stale = lambda url: (200, {"root_kuri": "blake3://" + "f" * 64})  # noqa: E731
    with pytest.raises(so.SwitchError, match="disagrees with the chain"):
        so.check_index("http://127.0.0.1:8067", [b], get=stale)
    with pytest.raises(so.SwitchError, match="index none"):
        so.check_index("http://127.0.0.1:8067", [b], get=lambda url: (404, {}))


# ---- the switch-over -------------------------------------------------------------------------------

class Ops:
    """The switch-over's parts, recorded. `roots` is the chain: `file(book, root)` moves one, as a filing
    from the Reading Room does while the old side is still where it files."""
    def __init__(self, fail_at=None, file_during=None):
        self.calls, self.fail_at = [], fail_at
        self.roots = {BOOK: "r1"}
        self.index = {}
        self.file_during = dict(file_during or {})       # part name -> new root, filed when that part runs

    def _do(self, name, out=None):
        if name == self.fail_at:
            self.fail_at = None
            raise RuntimeError(f"killed at {name}")
        self.calls.append(name)
        if name in self.file_during:
            self.roots[BOOK] = self.file_during.pop(name)
        return out if out is not None else {"ok": name}

    def pause_old(self):
        return self._do("pause-old")

    def delta(self):
        return self._do("delta")

    def books(self):
        self._do("books")
        return [{"book_uuid": b, "root_kuri": r} for b, r in self.roots.items()]

    def check_books(self, books):
        return self._do("check-books")

    def reproject(self, books):
        out = self._do("reproject")
        for b in books:
            self.index[b["book_uuid"]] = b["root_kuri"]
        return out

    def check_index(self, books):
        self._do("check-index")
        return so.check_index("http://i", books, get=lambda url: (200, {"root_kuri": self.index.get(url.split("/")[-2])}))

    def refresh_keyring(self):
        return self._do("refresh-keyring")

    def start_new_side(self):
        return self._do("start-new-side")

    def room_join(self):
        return self._do("room-join")

    def stop_old(self):
        return self._do("stop-old")


def parts(calls):
    return [c for c in calls if c not in ("books", "check-books", "reproject", "check-index", "delta")]


def test_the_switch_over_runs_in_the_plans_order():
    ops = Ops()
    ev = so.switch_over(ops, say=lambda s: None)
    assert parts(ops.calls) == ["pause-old", "refresh-keyring", "start-new-side", "room-join", "stop-old"]
    c = ops.calls
    # the index is settled before the processor starts, the keyring refreshed before it, the room re-joined
    # only after the new side is checked and running, a last copy while the old store is still up
    assert c.index("check-index") < c.index("refresh-keyring") < c.index("start-new-side") < c.index("room-join")
    assert c.index("room-join") < len(c) - 1 - c[::-1].index("delta") < c.index("stop-old")
    assert ev["index"]["books"] == 1 and "roots" not in ev["index"]


def test_a_filing_while_the_index_is_settled_goes_round_again_and_the_index_ends_at_the_chains_root():
    ops = Ops(file_during={"reproject": "r2"})            # a filing lands while the index is being written
    so.switch_over(ops, say=lambda s: None)
    assert ops.index[BOOK] == "r2" == ops.roots[BOOK]


def test_a_filing_before_the_room_rejoins_is_caught_by_the_last_copy_and_index():
    ops = Ops(file_during={"start-new-side": "r3"})
    ev = so.switch_over(ops, say=lambda s: None)
    assert ops.index[BOOK] == "r3" and ev["last-index"]["reprojected"] == 1


def test_books_that_never_settle_stop_the_switch_over():
    class Busy(Ops):
        def books(self):
            self.roots[BOOK] = self.roots[BOOK] + "x"         # the old side is still filing
            return super().books()
    with pytest.raises(so.SwitchError, match="kept changing"):
        so.switch_over(Busy(), say=lambda s: None)


@pytest.mark.parametrize("killed_at", ["refresh-keyring", "start-new-side", "room-join", "stop-old"])
def test_a_killed_switch_over_resumes_from_its_saved_parts(killed_at):
    ops = Ops(fail_at=killed_at)
    saved = {}
    state = so.SwitchState(done={}, on_done=lambda name, out: saved.update({name: out}))
    with pytest.raises(RuntimeError, match=f"killed at {killed_at}"):
        so.switch_over(ops, state, say=lambda s: None)
    first = parts(ops.calls)
    resumed = so.SwitchState(done=dict(saved))           # a new process: only what was saved
    so.switch_over(ops, resumed, say=lambda s: None)
    second = parts(ops.calls)[len(first):]
    assert second[0] == killed_at and not set(first) & set(second)

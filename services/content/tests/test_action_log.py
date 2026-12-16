"""The action-log (content-plane-simplification §6): record-time pinning, deterministic replay,
merge-safety conflicts, JSON persistence. The replay contract under test:

  - same log, same base ⇒ same root (determinism — everything nondeterministic was pinned at record);
  - replay onto a MOVED base composes with a concurrent writer's disjoint changes;
  - a type conflict (path became a folder / an ancestor became a leaf) raises MergeConflict — never a
    silent winner;
  - converged intents (delete of already-deleted; add of the identical leaf) are no-ops, not errors;
  - the serialized log carries kuris, never bytes, and round-trips (`to_json`/`from_json`) so a
    crashed writer can re-drive the same log (§8 optimistic-ACK constraint b).
"""
import pytest

from content.action_log import ActionLog, ActionSession, MergeConflict, replay
from content.archiver import Archiver
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

KEY = generate_key()


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, name="a"):
    archiver = Archiver(ContentStore(LocalDirBackend(str(tmp_path / "shared-store"))), FakeMnembook())
    return TreeBook(archiver, channel_id=7, book_uuid="BK")


def test_session_pins_everything_and_touches_no_tree(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    a = s.add("/docs/a.txt", b"hello", recorded_at="t1")
    assert a.kind == "add" and a.path == "/docs/a.txt"
    assert a.leaf_kuri.startswith("blake3://") and a.content_kuri.startswith("blake3://")
    assert a.size == 5 and a.recorded_at == "t1"
    assert book.root_kuri is None                     # recording never moved the tree
    assert s.log.content_kuris() == [a.content_kuri]  # bytes ARE in the store already (streamed at record)
    assert book.store.get(a.leaf_kuri)                # the leaf yObj too


def test_replay_is_deterministic_and_idempotent(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.add("/docs/a.txt", b"hello", recorded_at="t1")
    s.add("/docs/b.txt", b"world", recorded_at="t2")
    docs = replay(s.log, book)
    root1 = book.root_kuri
    assert {d["path"] for d in docs} == {"/docs/a.txt", "/docs/b.txt"}
    assert all(d["change"] == "added" for d in docs)
    assert replay(s.log, book) == []                  # converged: identical leaves already there
    assert book.root_kuri == root1                    # same actions ⇒ same root


def test_replay_composes_on_a_moved_base(tmp_path):
    """Two writers, disjoint subtrees: B's log (recorded before A landed) replays onto A's root and
    BOTH contributions survive — the §6 compose-instead-of-clobber property."""
    book = _book(tmp_path)
    sb = ActionSession(book, key=KEY)
    sb.add("/b/leaf.txt", b"from B", recorded_at="t1")   # recorded against the empty base
    book.ingest("/a/leaf.txt", b"from A", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)   # A lands first (the base moves)
    docs = replay(sb.log, book)
    assert [d["path"] for d in docs] == ["/b/leaf.txt"]
    assert book.retrieve("/a/leaf.txt", key=KEY) == b"from A"
    assert book.retrieve("/b/leaf.txt", key=KEY) == b"from B"


def test_replay_same_leaf_is_last_writer_wins(tmp_path):
    """§8's same-leaf rule: a concurrent add at the SAME path is LWW (a replace), not a conflict."""
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.add("/x.txt", b"mine", recorded_at="t1")
    book.ingest("/x.txt", b"theirs", key=KEY, signer="A", mime_type="text/plain", file_arikuri=False)
    docs = replay(s.log, book)
    assert docs == [{"path": "/x.txt", "kuri": s.log.actions[0].content_kuri, "change": "modified"}]
    assert book.retrieve("/x.txt", key=KEY) == b"mine"


def test_replay_type_conflict_path_became_a_folder(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.add("/docs", b"a leaf named docs", recorded_at="t1")
    book.ingest("/docs/inner.txt", b"now /docs is a folder", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    with pytest.raises(MergeConflict, match="FOLDER"):
        replay(s.log, book)


def test_replay_type_conflict_ancestor_became_a_leaf(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.add("/docs/inner.txt", b"beneath docs", recorded_at="t1")
    book.ingest("/docs", b"now /docs is a leaf", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    with pytest.raises(MergeConflict, match="LEAF"):
        replay(s.log, book)


def test_delete_replays_and_converges(tmp_path):
    book = _book(tmp_path)
    book.ingest("/gone.txt", b"bye", key=KEY, signer="A", mime_type="text/plain", file_arikuri=False)
    s = ActionSession(book, key=KEY)
    s.delete("/gone.txt", recorded_at="t1")
    docs = replay(s.log, book)
    assert docs[0]["change"] == "removed" and docs[0]["path"] == "/gone.txt"
    assert not book.has_path("/gone.txt")
    assert replay(s.log, book) == []                  # the other writer's delete already converged


def test_add_then_delete_coalesces_to_net_intent(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.add("/tmp.txt", b"transient", recorded_at="t1")
    s.delete("/tmp.txt", recorded_at="t2")            # retires the session's own pending add
    assert replay(s.log, book) == []                  # net effect on an empty base: nothing
    assert book.root_kuri is None
    assert s.log.content_kuris() == []                # the coalesced-away add files NO arikuri


def test_delete_vs_modify_is_a_conflict_never_silent(tmp_path):
    """A delete pins the leaf it saw; a concurrent MODIFY of that leaf makes the replayed delete a
    MergeConflict — deleting someone else's edit would silently pick a winner."""
    book = _book(tmp_path)
    book.ingest("/x.txt", b"original", key=KEY, signer="A", mime_type="text/plain", file_arikuri=False)
    s = ActionSession(book, key=KEY)
    s.delete("/x.txt", recorded_at="t1")
    book.ingest("/x.txt", b"edited meanwhile", key=KEY, signer="B",
                mime_type="text/plain", file_arikuri=False)     # the concurrent edit lands first
    with pytest.raises(MergeConflict, match="delete-vs-modify"):
        replay(s.log, book)
    assert book.retrieve("/x.txt", key=KEY) == b"edited meanwhile"   # the edit survives


def test_own_delete_then_add_beneath_is_one_legitimate_write(tmp_path):
    """One log deleting a leaf and adding beneath the freed path is a replace-leaf-with-folder write,
    not a self-conflict — type checks run against the EFFECTIVE base (current − this log's removes)."""
    book = _book(tmp_path)
    book.ingest("/docs", b"a leaf named docs", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    s = ActionSession(book, key=KEY)
    s.delete("/docs", recorded_at="t1")
    s.add("/docs/readme.txt", b"now a folder", recorded_at="t2")
    docs = replay(s.log, book)
    assert {d["change"] for d in docs} == {"removed", "added"}
    assert book.retrieve("/docs/readme.txt", key=KEY) == b"now a folder"


def test_delete_of_a_path_that_never_existed_errors_at_record(tmp_path):
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    with pytest.raises(ValueError, match="nothing to delete"):
        s.delete("/never-there.txt", recorded_at="t1")


def test_log_round_trips_json_without_bytes(tmp_path):
    book = _book(tmp_path)
    book.ingest("/old.txt", b"stale", key=KEY, signer="A", mime_type="text/plain", file_arikuri=False)
    s = ActionSession(book, key=KEY)
    s.add("/a.txt", b"hello", recorded_at="t1")
    s.delete("/old.txt", recorded_at="t2")
    payload = s.log.to_json()
    assert b"hello" not in payload.encode()           # kuris travel, bytes stay in the store
    log2 = ActionLog.from_json(payload)
    assert log2.actions == s.log.actions              # the re-drive log is the same recorded intent


def test_replay_occ_update_applies_on_matching_base_and_drops_on_moved_base(tmp_path):
    """§8 optimistic concurrency: an add carrying `base_kuri` is a compare-and-swap. It applies when the
    path still holds `base_kuri` on the rebased base; when a concurrent write moved that leaf first, the
    update is STALE → dropped into `rejected` (first-writer-wins), or raises if no `rejected` sink."""
    book = _book(tmp_path)
    s0 = ActionSession(book, key=KEY)
    s0.add("/card", b'{"status":"pending"}', recorded_at="t0", mime_type="application/json")
    replay(s0.log, book)
    base = book.resolve("/card")                        # the committed base leaf

    def _update(new_bytes, base_kuri):                  # a file-leaf OCC update (mirrors the app's do_checkin)
        kuri = book.archiver.archive(new_bytes, book.channel_id, key=KEY)
        log = ActionLog()
        log.record_add("/card", leaf_kuri=kuri, ytype="/ytypes/x/", size=len(new_bytes),
                       content_kuri=kuri, recorded_at="t1", base_kuri=base_kuri)
        return log

    # (1) base matches the current leaf → the update APPLIES
    docs = replay(_update(b'{"status":"checked_in","who":"A"}', base), book)
    assert any(d["path"] == "/card" and d["change"] == "modified" for d in docs)
    after_a = book.resolve("/card")
    assert after_a != base

    # (2) a concurrent update computed from the now-STALE base → dropped, the batch survives
    rejected = []
    docs2 = replay(_update(b'{"status":"checked_in","who":"C"}', base), book, rejected=rejected)
    assert docs2 == [] and len(rejected) == 1 and rejected[0].path == "/card"
    assert book.resolve("/card") == after_a             # A's version stands; C dropped, no clobber

    # (3) same stale-base collision with NO rejected sink → strict callers get a MergeConflict
    with pytest.raises(MergeConflict):
        replay(_update(b'{"status":"checked_in","who":"C2"}', base), book)

    # (4) an add WITHOUT base_kuri still last-writer-wins (unconditioned — existing callers unchanged)
    kuri = book.archiver.archive(b'{"status":"checked_in","who":"D"}', book.channel_id, key=KEY)
    log = ActionLog()
    log.record_add("/card", leaf_kuri=kuri, ytype="/ytypes/x/", size=1, content_kuri=kuri, recorded_at="t2")
    replay(log, book)
    assert book.resolve("/card") == kuri                # clobbered, as the same-leaf rule allows


# ---- MOUNT: publishing is an action a window sweeps ------------------------------------------------
#
# Grafting used to be a call that stood OUTSIDE the pipeline — a publish could not be recorded as intent,
# so it could not be coalesced, could not be replayed onto a moved base, and paid its own anchor. These
# pin the fold: one `apply_mounts` for any N, the same coalescing rule as leaves, and every mount/leaf
# collision refused at replay's boundary rather than mid-apply.

from content.cascade import Leaf, cascade                          # noqa: E402


def _sub(book, body=b"<html>the stick</html>"):
    """A standalone subtree in this book's store, addressed by its folder kuri."""
    return cascade([Leaf(path="/frame.html", kuri=book.store.put(body), size=len(body))],
                   book.store).root_kuri


def test_a_mount_is_recorded_intent_and_replays_onto_a_MOVED_base(tmp_path):
    """The whole point: a publish becomes an action, so it replays onto whatever base the CAS demands,
    composing with a concurrent writer's disjoint changes instead of clobbering them."""
    book = _book(tmp_path)
    sub = _sub(book)
    s = ActionSession(book, key=KEY)
    s.mount("/feed/reel-1", sub, recorded_at="t1")
    book.ingest("/notes/other.txt", b"someone else wrote this", key=KEY, signer="B",
                mime_type="text/plain", file_arikuri=False)        # the base MOVES under the session

    docs = replay(s.log, book)

    assert book.mounts["/feed/reel-1"].kuri == sub
    assert book.retrieve("/notes/other.txt", key=KEY) == b"someone else wrote this"
    assert docs == [{"path": "/feed/reel-1", "change": "added"}]


def test_a_mount_changelog_entry_carries_NO_kuri(tmp_path):
    """`documents[].kuri` is a promise every non-removed entry is anchored as an arikuri on this channel
    (`verify_book`). A graft's kuri was attested by the ORIGIN book and this book files nothing for it, so
    naming it here would make the commit promise an attestation that will never exist."""
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.mount("/feed/reel-1", _sub(book), recorded_at="t1")
    docs = replay(s.log, book)
    assert "kuri" not in docs[0], "a graft's folder kuri must not be promised as an arikuri"
    assert s.log.content_kuris() == [], "a graft files nothing on chain — the origin book did"


def test_MANY_mounts_in_one_window_cost_ONE_apply_mounts(tmp_path):
    """The economy the fold exists for, pinned ABSOLUTELY: one call for any N, never one per action.
    A relative assertion ("fewer than serial") would still pass if both sides regressed together."""
    book = _book(tmp_path)
    subs = [_sub(book, f"<html>reel {i}</html>".encode()) for i in range(6)]
    s = ActionSession(book, key=KEY)
    for i, k in enumerate(subs):
        s.mount(f"/feed/{i:02x}/reel-{i}", k, recorded_at=f"t{i}")
    s.add("/feed/index.txt", b"a leaf in the same window", recorded_at="tz")

    calls = {"mounts": 0, "leaves": 0}
    real_mounts, real_leaves = book.apply_mounts, book.apply_leaves
    book.apply_mounts = lambda **kw: (calls.__setitem__("mounts", calls["mounts"] + 1),
                                      real_mounts(**kw))[1]
    book.apply_leaves = lambda **kw: (calls.__setitem__("leaves", calls["leaves"] + 1),
                                      real_leaves(**kw))[1]
    replay(s.log, book)

    assert calls == {"mounts": 1, "leaves": 1}, f"6 mounts + 1 add took {calls} calls"
    assert len(book.mounts) == 6


def test_mount_then_delete_of_one_path_is_the_DELETE(tmp_path):
    """The same path-keyed coalescing add-then-delete gets: the graft never happens. On a base holding no
    such graft that is a no-op; on a base that does, it un-links it."""
    book = _book(tmp_path)
    sub = _sub(book)

    s = ActionSession(book, key=KEY)                    # (a) mount then delete, on a base with no graft
    s.mount("/feed/reel-1", sub, recorded_at="t1")
    s.delete("/feed/reel-1", recorded_at="t2")
    assert replay(s.log, book) == []
    assert book.mounts == {}

    book.mount_folder("/feed/reel-1", sub)              # (b) the same log against a base that HAS it
    s2 = ActionSession(book, key=KEY)
    s2.mount("/feed/reel-1", sub, recorded_at="t3")
    s2.delete("/feed/reel-1", recorded_at="t4")
    docs = replay(s2.log, book)
    assert book.mounts == {}, "the retraction must un-link the graft on the base"
    assert docs == [{"path": "/feed/reel-1", "change": "removed"}]


def test_unmount_leaves_the_BYTES_and_only_removes_reachability(tmp_path):
    book = _book(tmp_path)
    sub = _sub(book)
    book.mount_folder("/feed/reel-1", sub)
    leaf = book.resolve("/feed/reel-1/frame.html")

    s = ActionSession(book, key=KEY)
    s.delete("/feed/reel-1", recorded_at="t1")          # a plain delete: replay reads the base to see
    replay(s.log, book)                                 # that the path holds a graft, not a leaf

    assert book.mounts == {}
    assert bytes(book.store.get(leaf)) == b"<html>the stick</html>"


def test_unmount_vs_REMOUNT_is_a_conflict_never_silent(tmp_path):
    """The graft twin of delete-vs-modify: retiring a graft that was re-pointed since the retraction was
    recorded would silently retract someone else's publish."""
    book = _book(tmp_path)
    a, b = _sub(book), _sub(book, b"<html>another reel</html>")
    book.mount_folder("/feed/reel-1", a)
    s = ActionSession(book, key=KEY)
    s.delete("/feed/reel-1", recorded_at="t1")
    book.mount_folder("/feed/reel-1", b)                # the concurrent re-publish lands first

    with pytest.raises(MergeConflict, match="delete-vs-remount"):
        replay(s.log, book)
    assert book.mounts["/feed/reel-1"].kuri == b, "the concurrent publish survives"


def test_re_grafting_the_SAME_subtree_is_converged_not_a_move(tmp_path):
    """A redelivered publish task must not move the root, or every retry costs an anchor."""
    book = _book(tmp_path)
    sub = _sub(book)
    s = ActionSession(book, key=KEY)
    s.mount("/feed/reel-1", sub, recorded_at="t1")
    replay(s.log, book)
    root = book.root_kuri

    assert replay(s.log, book) == []
    assert book.root_kuri == root


def test_a_leaf_and_a_mount_claiming_one_path_is_refused_AT_REPLAY(tmp_path):
    """`apply_mounts` already refuses this — but mid-apply, as a ValueError, after the leaf half of the
    window has landed. Replay refuses it at the same boundary as every other type conflict, so the caller
    sees a MergeConflict and the book is untouched."""
    book = _book(tmp_path)
    book.ingest("/feed/reel-1", b"a leaf named reel-1", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    root = book.root_kuri
    log = ActionLog()
    log.record_mount("/feed/reel-1", folder_kuri=_sub(book), recorded_at="t1")

    with pytest.raises(MergeConflict, match="LEAF"):
        replay(log, book)
    assert book.root_kuri == root and book.mounts == {}


def test_grafting_over_a_subtree_the_BASE_OWNS_is_refused(tmp_path):
    """The silent one. A mounted child and an owned child are byte-identical entries, so the cascade
    cannot tell them apart — mounting over an owned subtree would unlink every leaf under it and leave a
    perfectly valid root that nothing reports. This boundary is where the two are still distinguishable."""
    book = _book(tmp_path)
    book.ingest("/feed/reel-1/notes.txt", b"mine", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    log = ActionLog()
    log.record_mount("/feed/reel-1", folder_kuri=_sub(book), recorded_at="t1")

    with pytest.raises(MergeConflict, match="BENEATH"):
        replay(log, book)
    assert book.retrieve("/feed/reel-1/notes.txt", key=KEY) == b"mine"


def test_a_leaf_AT_a_graft_path_is_refused(tmp_path):
    """The mirror of the leaf-then-mount refusal, and it needs its own check: filing a leaf at a grafted
    path reaches `apply_leaves`, which knows nothing about the mount set and would happily record it —
    leaving the cascade to refuse a tree the book had already accepted."""
    book = _book(tmp_path)
    sub = _sub(book)
    book.mount_folder("/feed/reel-1", sub)

    s = ActionSession(book, key=KEY)
    s.add("/feed/reel-1", b"a leaf named reel-1", recorded_at="t1")
    with pytest.raises(MergeConflict, match="GRAFTED"):
        replay(s.log, book)

    # Within ONE log the collision cannot arise at all: `_final_intent` keeps one action per path, so a
    # mount and an add at the same path coalesce to whichever came last — recorded intent, not a clash.
    fresh = _book(tmp_path / "second")
    log = ActionLog()
    log.record_mount("/feed/reel-2", folder_kuri=sub, recorded_at="t1")
    log.record_add("/feed/reel-2", leaf_kuri=fresh.store.put(b"x"), ytype="/ytypes/x/", size=1,
                   content_kuri="", recorded_at="t2")
    replay(log, fresh)
    assert fresh.mounts == {} and fresh.has_path("/feed/reel-2")


def test_a_leaf_BENEATH_a_graft_is_refused_on_the_base_and_within_one_log(tmp_path):
    """Inside a graft this book owns nothing, so a leaf written there would simply vanish."""
    book = _book(tmp_path)
    sub = _sub(book)
    book.mount_folder("/feed/reel-1", sub)

    s = ActionSession(book, key=KEY)                    # (a) the graft is on the BASE
    s.add("/feed/reel-1/extra.txt", b"x", recorded_at="t1")
    with pytest.raises(MergeConflict, match="GRAFTED"):
        replay(s.log, book)

    fresh = _book(tmp_path / "second")                  # (b) the graft is in the SAME log
    log = ActionLog()
    log.record_mount("/feed/reel-2", folder_kuri=sub, recorded_at="t1")
    log.record_add("/feed/reel-2/extra.txt", leaf_kuri=fresh.store.put(b"x"), ytype="/ytypes/x/",
                   size=1, content_kuri="", recorded_at="t2")
    with pytest.raises(MergeConflict, match="GRAFTED"):
        replay(log, fresh)


def test_a_graft_BENEATH_a_graft_is_refused(tmp_path):
    book = _book(tmp_path)
    sub = _sub(book)
    book.mount_folder("/feed/reel-1", sub)
    log = ActionLog()
    log.record_mount("/feed/reel-1/inner", folder_kuri=sub, recorded_at="t1")
    with pytest.raises(MergeConflict, match="GRAFTED"):
        replay(log, book)


def test_a_graft_beneath_a_LEAF_is_refused(tmp_path):
    book = _book(tmp_path)
    book.ingest("/feed", b"a leaf named feed", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    log = ActionLog()
    log.record_mount("/feed/reel-1", folder_kuri=_sub(book), recorded_at="t1")
    with pytest.raises(MergeConflict, match="LEAF"):
        replay(log, book)


def test_converting_a_FILED_path_into_a_GRAFTED_one_takes_TWO_windows(tmp_path):
    """A consequence of path-keyed coalescing, pinned so nobody discovers it in production.

    `_final_intent` keeps ONE action per path, so a delete followed by a mount of that same path coalesces
    to the MOUNT — the retirement is gone by the time replay runs, the graft meets the base leaf, and it is
    REFUSED. There is deliberately no single action meaning "retire what is here and graft over it": for
    leaves that overwrite is safe (a leaf replaces a leaf), for a graft it is not (a graft swallows a whole
    subtree). Converting is therefore two windows — retire, then publish — and each one is a commit."""
    book = _book(tmp_path)
    book.ingest("/feed/reel-1", b"a leaf named reel-1", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    sub = _sub(book)

    s = ActionSession(book, key=KEY)
    s.delete("/feed/reel-1", recorded_at="t1")
    s.mount("/feed/reel-1", sub, recorded_at="t2")
    with pytest.raises(MergeConflict, match="LEAF"):
        replay(s.log, book)
    assert book.has_path("/feed/reel-1"), "the refused window must leave the leaf where it was"

    first = ActionSession(book, key=KEY)                # window 1: retire
    first.delete("/feed/reel-1", recorded_at="t1")
    replay(first.log, book)
    second = ActionLog()                                # window 2: publish
    second.record_mount("/feed/reel-1", folder_kuri=sub, recorded_at="t2")
    replay(second, book)

    assert book.mounts["/feed/reel-1"].kuri == sub
    assert bytes(book.store.get(book.resolve("/feed/reel-1/frame.html"))) == b"<html>the stick</html>"


def test_LEAVES_are_applied_BEFORE_mounts(tmp_path):
    """Load-bearing ordering. This window empties a folder of its leaves and grafts a subtree AT that
    now-free path — a member's book replacing an owned reel with a published one. Applied leaves-first it
    is one clean write; applied mounts-first the book momentarily holds both a graft at `/feed/reel-1` and
    a leaf inside it, and the cascade refuses outright ("leaves placed INSIDE a mounted subtree")."""
    book = _book(tmp_path)
    book.ingest("/feed/reel-1/notes.txt", b"the owned version", key=KEY, signer="A",
                mime_type="text/plain", file_arikuri=False)
    sub = _sub(book)
    s = ActionSession(book, key=KEY)
    s.delete("/feed/reel-1/notes.txt", recorded_at="t1")
    s.mount("/feed/reel-1", sub, recorded_at="t2")

    docs = replay(s.log, book)

    assert book.mounts["/feed/reel-1"].kuri == sub
    assert {d["change"] for d in docs} == {"removed", "added"}
    assert bytes(book.store.get(book.resolve("/feed/reel-1/frame.html"))) == b"<html>the stick</html>"


def test_a_mount_log_round_trips_json(tmp_path):
    """A crashed writer re-drives the same log; the mount's pin must survive the serialization, and an
    action recorded before the field existed must still load (the default fills in)."""
    book = _book(tmp_path)
    s = ActionSession(book, key=KEY)
    s.mount("/feed/reel-1", _sub(book), recorded_at="t1")
    log2 = ActionLog.from_json(s.log.to_json())
    assert log2.actions == s.log.actions

    legacy = ActionLog.from_json('[{"kind": "add", "path": "/a.txt", "leaf_kuri": "blake3://" }]')
    assert legacy.actions[0].folder_kuri == ""

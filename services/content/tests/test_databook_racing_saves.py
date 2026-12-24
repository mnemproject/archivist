"""Two sessions saving one book: neither may silently undo the other (`Databook.anchor`)."""
import pytest

from content.archiver import Archiver
from content.crypto import generate_key
from content.databook import ANCHOR_TRIES, ChangedOnBothSides, Databook
from content.store import ContentStore, LocalDirBackend
from index.repository import InMemoryRepository

from test_databook import NOTE_TYPE, ChainedMnembook, _note

AT = "2026-12-23T00:00:00Z"


@pytest.fixture()
def two(tmp_path):
    """Two open sessions on one book that already holds `/notes/seed.yobj`."""
    chain, key = ChainedMnembook(), generate_key()
    archiver = Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain)

    def session():
        return Databook(archiver, channel_id=9, book_uuid="DBK", key=key)

    first = session()
    first.define_type(NOTE_TYPE, signer=None)
    first.file_record(_note("seed"), "/notes/seed.yobj", signer=None)
    first.anchor(signer=None, committed_at=AT)
    a, b = session(), session()
    a.list_records("notes"), b.list_records("notes")      # both read the book before either writes
    return a, b, session, chain


def _bodies(book):
    return sorted(r["body"] for r in book.list_records("notes"))


def test_a_save_from_an_older_copy_keeps_the_other_sessions_record(two):
    a, b, session, _chain = two
    b.file_record(_note("priya"), "/notes/priya.yobj", signer=None)
    b.anchor(signer=None, committed_at=AT)
    a.file_record(_note("ravi"), "/notes/ravi.yobj", signer=None)
    a.anchor(signer=None, committed_at=AT)
    assert _bodies(session()) == ["priya", "ravi", "seed"]


def _file(book, name, body=None):
    book.file_record(_note(body or name), f"/notes/{name}.yobj", signer=None)


def _save(book, **kw):
    return book.anchor(signer=None, committed_at=AT, **kw)


def _commit(book, kuri):
    import json
    return json.loads(book._tree.store.get(kuri))


def test_the_commit_names_the_live_base_and_only_this_sessions_change(two):
    a, b, _session, chain = two
    _file(b, "priya"), _save(b)
    theirs, their_head = chain.root, chain.head
    _file(a, "ravi")
    c = _commit(a, _save(a))
    assert (c["from_root_kuri"], c["previous_commit_kuri"]) == (theirs, their_head)
    assert [(d["path"], d["change"]) for d in c["documents"]] == [("/notes/ravi.yobj", "added")]
    changed = {x["path"]: x["previous_kuri"] for x in c["changed"]}
    assert changed["/"] == theirs                        # diffed against the live tree, not the old one
    assert a.pending == () and _save(a) is None


def test_the_same_record_changed_on_both_sides_is_refused_and_leaves_nothing_behind(two):
    a, b, session, chain = two
    _file(b, "seed", "theirs"), _save(b)
    live = chain.root
    _file(a, "seed", "ours"), _file(a, "other")
    with pytest.raises(ChangedOnBothSides) as e:
        _save(a)
    assert e.value.paths == ("/notes/seed.yobj",)
    assert chain.root == live and _bodies(session()) == ["theirs"]
    assert a.pending == () and _bodies(a) == ["theirs"]  # it cannot ride along on the next save
    _file(a, "later"), _save(a)
    assert _bodies(session()) == ["later", "theirs"]


def test_removed_here_and_changed_there_is_refused(two):
    a, b, session, _chain = two
    _file(b, "seed", "theirs"), _save(b)
    a.unfile_records(["/notes/seed.yobj"])
    with pytest.raises(ChangedOnBothSides):
        _save(a)
    assert _bodies(session()) == ["theirs"]


def test_a_removal_on_either_side_survives(two):
    a, b, session, _chain = two
    b.unfile_records(["/notes/seed.yobj"]), _save(b)
    _file(a, "ravi"), _save(a)
    assert _bodies(session()) == ["ravi"]
    _file(b, "priya")                                    # b is behind now
    a.unfile_records(["/notes/ravi.yobj"]), _save(a)
    _save(b)
    assert _bodies(session()) == ["priya"]


def test_both_removing_one_record_is_one_change(two):
    a, b, session, chain = two
    b.unfile_records(["/notes/seed.yobj"]), _save(b)
    live = chain.root
    a.unfile_records(["/notes/seed.yobj"])
    assert _save(a) is None and chain.root == live and a.pending == ()


def test_the_same_words_filed_on_both_sides_are_one_change(two):
    a, b, session, _chain = two
    newer = dict(NOTE_TYPE, **{"$version": "1.1.0"})
    b.define_type(newer, signer=None), _file(b, "priya"), _save(b)
    a.define_type(newer, signer=None), _file(a, "ravi"), _save(a)
    assert _bodies(session()) == ["priya", "ravi", "seed"]


def _racing(chain, other, times):
    """Land one save of `other` between this session's read of the chain and its compare, `times` times."""
    real, left = chain.update_custodian_metadata, [times]

    def update(channel_id, **kw):
        if left[0]:
            left[0] -= 1
            chain.update_custodian_metadata = real
            chain.locked, held = None, chain.locked
            _file(other, f"race{left[0]}"), _save(other)
            chain.locked, chain.update_custodian_metadata = held, update
        return real(channel_id, **kw)
    chain.update_custodian_metadata = update


def test_a_save_that_loses_the_race_at_the_chain_starts_over(two):
    a, b, session, chain = two
    _racing(chain, b, 2)
    _file(a, "ravi"), _save(a)
    assert _bodies(session()) == ["race0", "race1", "ravi", "seed"]


def test_it_gives_up_after_a_bounded_number_of_races(two):
    a, b, session, chain = two
    _racing(chain, b, 100)
    _file(a, "ravi")
    with pytest.raises(AssertionError, match="stale CAS base"):
        _save(a)
    assert len(_bodies(session())) == 1 + ANCHOR_TRIES


def test_a_refusal_with_nobody_racing_is_raised_at_once(two):
    a, _b, _session, chain = two
    calls = []

    def refuse(*_a, **_k):
        calls.append(1)
        raise RuntimeError("out of funds")
    chain.update_custodian_metadata = refuse
    _file(a, "ravi")
    with pytest.raises(RuntimeError, match="out of funds"):
        _save(a)
    assert len(calls) == 1


def test_a_pinned_save_is_still_refused_by_the_chain(two):
    a, b, session, chain = two
    base = chain.root
    _file(b, "priya"), _save(b)
    _file(a, "ravi")
    with pytest.raises(AssertionError, match="stale CAS base"):
        _save(a, from_root=base)
    assert _bodies(session()) == ["priya", "seed"]


def test_two_first_saves_of_an_unborn_book_both_land(tmp_path):
    chain, key = ChainedMnembook(), generate_key()
    archiver = Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain)
    a, b, c = (Databook(archiver, channel_id=9, book_uuid="DBK", key=key) for _ in range(3))
    for book, name in ((a, "a"), (b, "b")):
        book.define_type(NOTE_TYPE, signer=None), _file(book, name)
    _save(a), _save(b)
    assert _bodies(c) == ["a", "b"]


def test_a_reader_with_nothing_to_save_never_moves_the_book(two):
    a, b, _session, chain = two
    _file(b, "priya"), _save(b)
    live = chain.root
    assert _save(a) is None and chain.root == live


def test_a_session_that_reloaded_the_live_root_saves_from_there(two):
    a, b, session, _chain = two
    _file(b, "priya"), _save(b)
    assert a.refresh()
    _file(a, "priya", "edited"), _save(a)                # it has seen b's version: an edit, not a conflict
    assert _bodies(session()) == ["edited", "seed"]


def _warm(two):
    a, b, _s, chain = two
    repo = InMemoryRepository()                          # one process's local projection
    return b, chain, lambda: Databook(a.archiver, channel_id=9, book_uuid="DBK", key=a.key, repository=repo)


@pytest.mark.parametrize("explicit", [False, True])
def test_work_left_by_a_failed_save_is_replayed_by_the_next_session(two, explicit):
    b, chain, warm = _warm(two)
    first, real = warm(), chain.update_custodian_metadata
    _file(first, "left")

    def refuse(*_a, **_k):
        raise RuntimeError("no connection")
    chain.update_custodian_metadata, chain.locked = refuse, None
    with pytest.raises(RuntimeError):
        _save(first)
    chain.update_custodian_metadata = real
    _file(b, "priya"), _save(b)
    second = warm()
    if explicit:
        assert second.resume()
    _file(second, "ravi")
    c = _commit(second, _save(second))
    assert sorted(d["path"] for d in c["documents"]) == ["/notes/left.yobj", "/notes/ravi.yobj"]
    assert _bodies(two[2]()) == ["left", "priya", "ravi", "seed"]


def test_an_explicit_resume_of_an_old_projection_saves_from_that_old_root(two):
    b, chain, warm = _warm(two)
    warm().list_records("notes")                         # the projection holds today's root
    _file(b, "priya"), _save(b)
    late = warm()
    assert late.resume()
    _file(late, "ravi"), _save(late)
    assert _bodies(two[2]()) == ["priya", "ravi", "seed"]


def test_an_explicit_resume_with_the_chain_down_asks_again_at_the_save(two):
    b, chain, warm = _warm(two)
    warm().list_records("notes")
    _file(b, "priya"), _save(b)
    late, real = warm(), chain.channel_custodian_metadata

    def down(_ch):
        raise OSError("down")
    chain.channel_custodian_metadata = down
    assert late.resume()
    _file(late, "ravi")
    with pytest.raises(OSError):
        _save(late)
    chain.channel_custodian_metadata = real
    _save(late)
    assert _bodies(two[2]()) == ["priya", "ravi", "seed"]


def test_a_book_with_a_grafted_folder_refuses_rather_than_guesses(two):
    a, b, _session, chain = two
    folder = b._tree.folder_kuris["/notes"]
    b._tree.mount_folder("/graft", folder)
    _file(b, "priya"), _save(b)
    live = chain.root
    _file(a, "ravi")
    with pytest.raises(ChangedOnBothSides, match="grafted"):
        _save(a)
    assert chain.root == live


def test_a_node_that_answers_behind_itself_does_not_undo_our_own_last_save(two):
    a, _b, session, chain = two
    old = (chain.root, chain.head)
    _file(a, "one"), _save(a)
    real_root, real_head = chain.channel_custodian_metadata, chain.channel_commit_head
    chain.channel_custodian_metadata, chain.channel_commit_head = (lambda _c: old[0]), (lambda _c: old[1])
    _file(a, "two"), _save(a)                            # the chain itself still compares with the true root
    chain.channel_custodian_metadata, chain.channel_commit_head = real_root, real_head
    assert _bodies(session()) == ["one", "seed", "two"]


def test_a_rewound_book_is_refused_by_the_chain_and_not_rebuilt(two):
    a, _b, session, chain = two
    old = (chain.root, chain.head)
    _file(a, "one"), _save(a)
    chain.root, chain.head = old                         # a head-moving revert of what a just saved
    _file(a, "two")
    with pytest.raises(AssertionError, match="stale CAS base"):
        _save(a)
    assert chain.root == old[0] and _bodies(session()) == ["seed"]


def _refusing(chain):
    """The chain refuses every save until the returned call undoes it; `.calls` counts them."""
    real = chain.update_custodian_metadata

    def refuse(*_a, **_k):
        undo.calls += 1
        chain.locked = None
        raise RuntimeError("no connection")

    def undo():
        chain.update_custodian_metadata = real
    undo.calls, chain.update_custodian_metadata = 0, refuse
    return undo


def test_a_rewind_during_the_save_is_not_retried(two):
    a, _b, _session, chain = two
    old = (chain.root, chain.head)
    _file(a, "one"), _save(a)
    calls = []

    def rewinds(*_a, **_k):
        calls.append(1)
        chain.root, chain.head = old
        raise RuntimeError("refused")
    chain.update_custodian_metadata = rewinds
    _file(a, "two")
    with pytest.raises(RuntimeError, match="refused"):
        _save(a)
    assert len(calls) == 1


def test_a_book_the_chain_no_longer_holds_is_not_made_again(two):
    a, _b, _session, chain = two
    _file(a, "ravi")
    chain.root = chain.head = None
    with pytest.raises(AssertionError, match="stale CAS base"):
        _save(a)
    assert chain.root is None


def test_a_removal_is_replayed_too(two):
    a, b, session, _chain = two
    _file(b, "priya"), _save(b)
    a.unfile_records(["/notes/seed.yobj"])
    c = _commit(a, _save(a))
    assert [(d["path"], d["change"]) for d in c["documents"]] == [("/notes/seed.yobj", "removed")]
    assert _bodies(session()) == ["priya"]


def test_a_grafted_folder_on_this_side_refuses_as_well(two):
    a, b, _session, _chain = two
    _file(b, "priya"), _save(b)
    a._tree.mount_folder("/graft", a._tree.folder_kuris["/notes"])
    with pytest.raises(ChangedOnBothSides, match="grafted"):
        _save(a)


@pytest.mark.parametrize("next_session", [False, True])
def test_what_was_replayed_and_then_refused_does_not_bring_a_removed_record_back(two, next_session):
    b, chain, warm = _warm(two)
    a = warm()
    a.list_records("notes")
    _file(b, "priya"), _save(b)
    _file(a, "ravi")
    undo = _refusing(chain)
    with pytest.raises(RuntimeError):
        _save(a)                                         # now built on priya's version, and not landed
    assert undo.calls == 1
    undo()
    b.unfile_records(["/notes/priya.yobj"]), _save(b)
    if next_session:
        a = warm()
    _file(a, "later"), _save(a)
    assert _bodies(two[2]()) == ["later", "ravi", "seed"]


def test_a_session_resumed_again_forgets_the_root_it_started_from(two):
    b, chain, warm = _warm(two)
    s1, s2 = warm(), warm()
    s1.list_records("notes")
    _file(s2, "priya"), _save(s2)
    real = chain.channel_custodian_metadata

    def down(_ch):
        raise OSError("down")
    chain.channel_custodian_metadata = down
    assert s1.resume()                                   # priya's version, and nobody to ask about it
    chain.channel_custodian_metadata = real
    b.refresh(), b.unfile_records(["/notes/priya.yobj"]), _save(b)
    _file(s1, "ravi"), _save(s1)
    assert _bodies(two[2]()) == ["ravi", "seed"]


def test_a_refresh_of_an_unborn_book_is_a_base_too(tmp_path):
    chain, key = ChainedMnembook(), generate_key()
    archiver = Archiver(ContentStore(LocalDirBackend(str(tmp_path))), chain)
    a, b, c = (Databook(archiver, channel_id=9, book_uuid="DBK", key=key) for _ in range(3))
    a.refresh()
    for book, name in ((b, "b"), (a, "a")):
        book.define_type(NOTE_TYPE, signer=None), _file(book, name), _save(book)
    assert _bodies(c) == ["a", "b"]


# ---- what an independent review found ------------------------------------------------------------------------------

def _paths(session):
    s = session()
    s.list_records("notes")
    return {p for p in s.leaf_map() if not p.startswith("/.ytypes/")}


@pytest.mark.parametrize("more", [False, True])
def test_filed_in_one_session_and_saved_in_another(two, more):
    """The toolbox opens the book anew for each step: file, file, anchor."""
    b, _chain, warm = _warm(two)
    _file(warm(), "ours")
    _file(b, "priya"), _save(b)
    later = warm()
    if more:
        _file(later, "more")
    _save(later)
    assert _bodies(two[2]()) == sorted(["ours", "priya", "seed"] + ["more"] * more)


def test_a_pinned_save_that_lost_does_not_overwrite_the_winner_later(two):
    b, chain, warm = _warm(two)
    s, base = warm(), chain.root
    _file(s, "left")
    _file(b, "priya"), _save(b)
    with pytest.raises(AssertionError, match="stale CAS base"):
        _save(s, from_root=base)
    chain.locked, later = None, warm()
    _file(later, "later"), _save(later)
    assert _bodies(two[2]()) == ["later", "left", "priya", "seed"]


def _lands_then_raises(chain):
    real = chain.update_custodian_metadata

    def update(*a, **k):
        chain.update_custodian_metadata = real
        real(*a, **k)
        raise TimeoutError("no answer")
    chain.update_custodian_metadata = update


@pytest.mark.parametrize("how", ["save", "pinned", "rolled back", "chain down", "next session", "filed on"])
def test_a_record_removed_after_a_save_that_landed_and_raised_stays_removed(two, how):
    b, chain, warm = _warm(two)
    a = warm()
    _file(a, "x")
    _lands_then_raises(chain)
    real = chain.channel_commit_head
    if how == "chain down":
        inner = chain.update_custodian_metadata

        def then_down(*x, **k):
            def down(_c):
                raise OSError("down")
            try:
                inner(*x, **k)
            finally:
                chain.channel_commit_head = down
        chain.update_custodian_metadata = then_down
    with pytest.raises(TimeoutError):
        _save(a, **({"from_root": chain.root} if how == "pinned" else {}))
    chain.channel_commit_head = real
    if how == "rolled back":
        a.roll_back_to_anchored()
    if how == "filed on":
        _file(a, "y")
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    if how in ("next session", "filed on"):
        a = warm()
    _file(a, "later"), _save(a)
    assert _bodies(two[2]()) == sorted(["later", "seed"] + ["y"] * (how == "filed on"))


def test_a_save_that_landed_and_raised_has_nothing_left_to_save(two):
    a, _b, _session, chain = two
    _file(a, "x")
    _lands_then_raises(chain)
    with pytest.raises(TimeoutError):
        _save(a)
    head = chain.head
    assert a.pending == () and _save(a) is None and chain.head == head


def test_a_root_read_behind_the_head_does_not_drop_our_removal(two):
    a, _b, session, chain = two
    old = chain.root
    _file(a, "x"), _save(a)
    a.unfile_records(["/notes/x.yobj"])
    real, lag = chain.channel_custodian_metadata, [old]
    chain.channel_custodian_metadata = lambda c: lag.pop() if lag else real(c)
    _save(a)
    assert _bodies(session()) == ["seed"]


def test_a_root_read_that_stays_behind_the_head_is_not_merged_with(two):
    a, _b, session, chain = two
    old = chain.root
    _file(a, "x"), _save(a)
    a.unfile_records(["/notes/x.yobj"])
    real = chain.channel_custodian_metadata
    chain.channel_custodian_metadata = lambda _c: old
    _save(a)                                             # the chain's own compare is with the true root
    chain.channel_custodian_metadata = real
    assert _bodies(session()) == ["seed"]


def test_a_store_that_fails_anywhere_in_the_replay_loses_nothing(two):
    a, b, session, _chain = two
    store, failed = a._tree.store, 0
    for n in range(40):
        _file(b, f"theirs{n}"), _save(b)
        _file(a, f"ours{n}")
        left, put, get = [n], store.put, store.get

        def fails(real):
            def call(*x, **k):
                left[0] -= 1
                if left[0] == -1:
                    raise OSError("503")
                return real(*x, **k)
            return call
        store.put, store.get = fails(put), fails(get)
        try:
            _save(a)
        except (OSError, AssertionError):                # the store's error, or the chain's refusal after one
            failed += 1
            store.put, store.get = put, get
            _save(a)
        finally:
            store.put, store.get = put, get
        b.refresh()
        got = _bodies(session())
        assert f"ours{n}" in got and f"theirs{n}" in got, n
    assert failed > 5


def test_a_file_where_the_other_side_made_a_folder_is_refused(two):
    a, b, session, _chain = two
    for ours, theirs in (("/docs/a", "/docs/a/part"), ("/docs/b/part", "/docs/b")):
        b.refresh(), a.refresh()
        b.file_leaf(theirs, b"theirs", signer=None), _save(b)
        a.file_leaf(ours, b"ours", signer=None)
        with pytest.raises(ChangedOnBothSides) as e:
            _save(a)
        assert e.value.paths == (ours,) and theirs in _paths(session) and ours not in _paths(session)


def test_a_file_replaced_by_a_folder_on_our_side_is_not_a_clash(two):
    a, b, session, _chain = two
    a.file_leaf("/docs/a", b"x", signer=None), _save(a), b.refresh()
    _file(b, "priya"), _save(b)
    a.unfile_records(["/docs/a"]), a.file_leaf("/docs/a/part", b"y", signer=None), _save(a)
    assert _paths(session) == {"/docs/a/part", "/notes/priya.yobj", "/notes/seed.yobj"}


def test_an_old_copy_nobody_could_judge_when_it_was_opened(two):
    b, chain, warm = _warm(two)
    warm().list_records("notes")
    _file(b, "priya"), _save(b)
    late, store, head = warm(), b._tree.store, chain.head
    real = store.get

    def get(kuri, *a, **k):
        if kuri == head:
            raise OSError("503")
        return real(kuri, *a, **k)
    store.get = get
    late.list_records("notes")
    store.get = real
    _file(late, "ours"), _save(late)
    assert _bodies(two[2]()) == ["ours", "priya", "seed"]


def _unnoted(two, change):
    """A projection another process wrote and never saved: no note says what it was built on."""
    b, chain, warm = _warm(two)
    s = warm()
    change(s)
    s._tree._repository._mnem_freshen_memo.clear()
    return b, warm()


def test_unnoted_work_that_only_adds_is_saved(two):
    _b, late = _unnoted(two, lambda s: _file(s, "left"))
    _file(late, "more"), _save(late)
    assert _bodies(two[2]()) == ["left", "more", "seed"]


def test_unnoted_work_that_lacks_a_live_record_is_refused_and_then_dropped(two):
    b, late = _unnoted(two, lambda s: _file(s, "left"))
    _file(b, "priya"), _save(b)
    with pytest.raises(ChangedOnBothSides, match="not known"):
        _save(late)
    assert _bodies(two[2]()) == ["priya", "seed"]
    _file(late, "again"), _save(late)
    assert _bodies(two[2]()) == ["again", "priya", "seed"]


def test_an_error_while_asking_why_does_not_hide_the_error_itself(two):
    a, _b, _session, chain = two
    _file(a, "x")

    def refuse(*_a, **_k):
        def down(_c):
            raise OSError("down")
        chain.channel_commit_head = down
        raise RuntimeError("out of funds")
    chain.update_custodian_metadata = refuse
    with pytest.raises(RuntimeError, match="out of funds"):
        _save(a)


def test_an_uncontended_save_reads_the_live_root_once(two):
    a, _b, _session, chain = two
    real, n = chain.channel_custodian_metadata, []
    chain.channel_custodian_metadata = lambda c: n.append(1) or real(c)
    _file(a, "x"), _save(a)
    assert len(n) == 1


def test_a_landed_save_undone_and_then_followed_by_others(two):
    """x landed, was removed again (the very root this session started from), and the book went on from there."""
    a, b, session, chain = two
    _file(a, "x")
    _lands_then_raises(chain)
    real, landing = chain.channel_commit_head, chain.update_custodian_metadata

    def then_down(*args, **k):
        def down(_c):
            raise OSError("down")
        try:
            landing(*args, **k)
        finally:
            chain.channel_commit_head = down
    chain.update_custodian_metadata = then_down
    with pytest.raises(TimeoutError):
        _save(a)
    chain.channel_commit_head = real
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    _file(b, "priya"), _save(b)
    _file(a, "later"), _save(a)
    assert _bodies(session()) == ["later", "priya", "seed"]


def test_a_save_that_never_landed_is_sent_again(two):
    a, b, session, chain = two
    _file(a, "x")
    undo = _refusing(chain)
    with pytest.raises(RuntimeError):
        _save(a)
    undo()
    _save(a)
    assert _bodies(session()) == ["seed", "x"]


def _chain_down_after_landing(chain):
    """The next save lands, raises, and nobody can ask the chain about it until the returned call."""
    _lands_then_raises(chain)
    real, landing = chain.channel_commit_head, chain.update_custodian_metadata

    def then_down(*args, **k):
        def down(_c):
            raise OSError("down")
        try:
            landing(*args, **k)
        finally:
            chain.channel_commit_head = down
    chain.update_custodian_metadata = then_down

    def up():
        chain.channel_commit_head = real
    return up


def test_the_next_session_knows_which_saves_were_sent(two):
    b, chain, warm = _warm(two)
    a = warm()
    _file(a, "x")
    up = _chain_down_after_landing(chain)
    with pytest.raises(TimeoutError):
        _save(a)
    _file(a, "y")                                        # on top of x, which nobody knows has landed
    up()
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    _save(warm())
    assert _bodies(two[2]()) == ["seed", "y"]


def test_a_note_about_another_tree_is_not_believed(two):
    """The stack writes the same projection through a bare tree, which notes nothing."""
    b, _chain, warm = _warm(two)
    s = warm()
    _file(s, "left")
    _file(b, "priya"), _save(b)
    from content.treebook import TreeBook
    bare = TreeBook(s.archiver, channel_id=9, book_uuid="DBK", repository=s.repository)
    bare.load(s.root_kuri), bare.file("/notes.txt", b"n", key=s.key, signer=None)
    with pytest.raises(ChangedOnBothSides, match="not known"):
        _save(warm())
    assert _bodies(two[2]()) == ["priya", "seed"]


def test_unnoted_work_resumed_with_the_chain_down(two):
    _b, chain, warm = _warm(two)
    s = warm()
    _file(s, "left")
    s._tree._repository._mnem_freshen_memo.clear()
    real, late = chain.channel_custodian_metadata, warm()

    def down(_c):
        raise OSError("down")
    chain.channel_custodian_metadata = down
    assert late.resume()
    chain.channel_custodian_metadata = real
    _file(late, "more"), _save(late)
    assert _bodies(two[2]()) == ["left", "more", "seed"]


def test_a_root_older_than_our_own_last_save_under_a_newer_head(two):
    """The head is another writer's and current; the root is from before our last save. Merging with it would read our
    last save as undone by them, and drop the removal of what it filed."""
    a, b, session, chain = two
    old = chain.root
    _file(a, "x"), _save(a)
    b.refresh(), _file(b, "priya"), _save(b)
    a.unfile_records(["/notes/x.yobj"])
    real, lag = chain.channel_custodian_metadata, [old, old]
    chain.channel_custodian_metadata = lambda c: lag.pop() if lag else real(c)
    _save(a)
    assert _bodies(session()) == ["priya", "seed"]


def test_a_store_that_fails_while_merging_leaves_the_projection_to_the_next_session(two):
    b, _chain, warm = _warm(two)
    a = warm()
    _file(a, "ours")
    _file(b, "priya"), _save(b)
    store = a._tree.store
    put = store.put

    def fails(*_a, **_k):
        raise OSError("503")
    store.put = fails
    with pytest.raises(OSError):
        _save(a)
    store.put = put
    _save(warm())
    assert _bodies(two[2]()) == ["ours", "priya", "seed"]


def test_one_file_added_twice_from_different_places_is_not_the_same_change(two):
    a, b, _session, _chain = two
    for book, native in ((a, "/from/a"), (b, "/from/b")):
        k = book._tree.ingest("/conv/a.md", b"same", key=book.key, signer=None, mime_type="text/markdown",
                              native_path=native)
        book._pending.append({"path": "/conv/a.md", "kuri": k, "change": "added"})
    _save(b)
    with pytest.raises(ChangedOnBothSides):
        _save(a)


@pytest.mark.parametrize("how", ["saved", "landed and raised", "rolled back", "refreshed"])
@pytest.mark.parametrize("blind", ["store", "head"])
def test_a_landed_record_stays_removed_when_the_next_session_cannot_judge(two, how, blind):
    """The projection holds x, which landed and was removed since; one read fails as the next session opens."""
    b, chain, warm = _warm(two)
    a = warm()
    _file(a, "x")
    if how == "saved":
        _save(a)
    elif how == "landed and raised":
        _lands_then_raises(chain)
        with pytest.raises(TimeoutError):
            _save(a)
    else:
        up = _chain_down_after_landing(chain)
        with pytest.raises(TimeoutError):
            _save(a)
        up()
        a.roll_back_to_anchored() if how == "rolled back" else a.refresh()
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    late, store, head = warm(), b._tree.store, chain.head
    get, read_head = store.get, chain.channel_commit_head

    def failing(kuri, *x, **k):
        if kuri == head:
            raise OSError("503")
        return get(kuri, *x, **k)
    if blind == "store":
        store.get = failing
    else:
        chain.channel_commit_head = lambda _c: None
    late.list_records("notes")
    store.get, chain.channel_commit_head = get, read_head
    _file(late, "later"), _save(late)
    assert _bodies(two[2]()) == ["later", "seed"]


@pytest.mark.parametrize("more", [False, True])
@pytest.mark.parametrize("after", [False, True])
def test_work_another_session_here_landed_is_not_ours_to_bring_back(two, more, after):
    b, chain, warm = _warm(two)
    first = warm()
    _file(first, "x")                                    # filed, not saved: the projection holds it
    second = warm()
    if more:
        _file(second, "more")
    _save(second)
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    if after:
        _file(b, "priya"), _save(b)
    _file(first, "later"), _save(first)
    assert _bodies(two[2]()) == sorted(["later", "seed"] + ["more"] * more + ["priya"] * after)


def test_a_refusal_after_others_landed_and_undid_is_raised_at_once(two):
    b, chain, warm = _warm(two)
    a = warm()
    a.list_records("notes")
    other = warm()
    _file(other, "y"), _save(other)
    b.refresh(), b.unfile_records(["/notes/y.yobj"]), _save(b)
    _file(a, "x")
    undo = _refusing(chain)
    with pytest.raises(RuntimeError, match="no connection"):
        _save(a)
    assert undo.calls == 1


def test_a_commit_names_the_work_it_carries_from_an_earlier_session(two):
    _b, _chain, warm = _warm(two)
    first = warm()
    _file(first, "x"), first.unfile_records(["/notes/seed.yobj"])
    second = warm()
    _file(second, "y")
    c = _commit(second, _save(second))
    assert {(d["path"], d["change"]) for d in c["documents"]} == {
        ("/notes/x.yobj", "added"), ("/notes/y.yobj", "added"), ("/notes/seed.yobj", "removed")}
    assert all(d["kuri"] for d in c["documents"])


def test_a_commit_does_not_name_again_what_landed_before_it(two):
    a, _b, _session, chain = two
    _file(a, "x")
    up = _chain_down_after_landing(chain)
    with pytest.raises(TimeoutError):
        _save(a)
    up()
    _file(a, "y")
    c = _commit(a, _save(a))
    assert [d["path"] for d in c["documents"]] == ["/notes/y.yobj"]


def _public(book, body=b"same bytes"):
    book.file_leaf("/pub/x", body, signer=None, public=True)


def _has_public(fresh):
    fresh.refresh()                                      # a new session has read nothing yet
    return fresh.has_path("/pub/x")


def _filed_and_removed(book):
    _public(book), _save(book)
    book.unfile_records(["/pub/x"]), _file(book, "after"), _save(book)


def test_the_same_public_bytes_filed_by_two_processes_are_not_one_piece_of_work(two):
    """They filed and removed it; ours was never landed by anyone, so it is ours to add."""
    a, b, session, _chain = two
    _filed_and_removed(b)
    _public(a), _file(a, "mine"), _save(a)
    assert _has_public(session())


def test_what_was_filed_and_removed_before_our_base_does_not_undo_our_filing(two):
    b, _chain, warm = _warm(two)
    first = warm()
    _file(first, "p"), _save(first)                      # this process has seen the thread up to here
    b.refresh(), _filed_and_removed(b)
    a = warm()
    a.refresh()                                          # the root alone: the head it knows is older
    assert not a.has_path("/pub/x")
    _public(a)
    warm()._ensure_current()                             # another session reads the thread
    _save(a)
    assert _has_public(two[2]())


def test_work_resumed_with_the_chain_down_is_named_and_recognised(two):
    b, chain, warm = _warm(two)
    first = warm()
    _file(first, "x")
    second, read = warm(), chain.channel_custodian_metadata

    def down(_c):
        raise OSError("down")
    chain.channel_custodian_metadata = down
    second.resume()
    chain.channel_custodian_metadata = read
    _file(second, "y")
    c = _commit(second, _save(second))
    assert {d["path"] for d in c["documents"]} == {"/notes/x.yobj", "/notes/y.yobj"}
    b.refresh(), b.unfile_records(["/notes/x.yobj"]), _save(b)
    _file(first, "later"), _save(first)
    assert _bodies(two[2]()) == ["later", "seed", "y"]

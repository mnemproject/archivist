"""`path_history` — one leaf's versions across the commit chain (docs/kilai-pr-design.md §11 PR G).

PURE apart from `store.get`: no chain, no keys. Every field comes off the commit yObjs, which are
cleartext, so a leaf's history is readable by anyone who can read the book's structure even without the
content key — the property that makes it usable for reviewing a contribution to a book you cannot unseal.

WHAT EACH PROPERTY IS PINNED BY, AND THE MUTATION THAT PROVES IT:

  1. NEWEST FIRST, ONE PATH   `test_only_the_asked_for_path_comes_back_newest_first`
                              mutation: drop the path comparison -> RED (every leaf's rows return).
  2. NORMALIZED BOTH SIDES    `test_a_caller_without_the_leading_slash_gets_the_same_history`
                              mutation: compare raw strings -> RED. Otherwise "docs/a.txt" answers an
                              empty history, which reads as "this file has no versions".
  3. ATTRIBUTION PER COMMIT   `test_each_version_carries_its_commits_signer_and_title`
                              mutation: read signer out of `summary` instead of the commit root -> RED.
                              THIS ENTRY WAS INVERTED for one round, and the inversion is the lesson:
                              `signer` is at the commit ROOT, the helper below fabricated a
                              `summary.signer` shape production cannot emit, and so the "mutation" that
                              went red was the CORRECT code. Two tests pinned the bug.
  4. UNCHANGED != UNRECORDED  `test_the_counts_distinguish_a_quiet_leaf_from_an_unrecording_commit`
                              mutation: stop counting `commits_recording_documents` -> RED. THE ONE
                              THAT MATTERS: a history that renders both the same invites a reader to
                              conclude a file sat still through a stretch where nothing was recorded.
  5. TRUNCATION IS VISIBLE    `test_a_bounded_walk_says_it_was_bounded`
                              mutation: return `exhausted=False` unconditionally -> RED. The OLDEST
                              versions are the ones missing, so a silent truncation makes a file look
                              newer than it is.
  6. CYCLE STILL RAISES       `test_a_cyclic_chain_raises_rather_than_looping`
                              inherited from `walk_commit_chain`; asserted here because this function is
                              the one that will be pointed at hostile history.
"""
import json

import pytest

from content.commit import MAX_HISTORY_COMMITS, path_history


class FakeStore:
    """Commit yObjs by kuri. `gets` counts reads — the bound is what point 5 is about."""

    def __init__(self, commits):
        self._raw = {k: json.dumps(v).encode() for k, v in commits.items()}
        self.gets = 0

    def get(self, kuri):
        self.gets += 1
        if kuri not in self._raw:
            raise KeyError(kuri)
        return self._raw[kuri]


def _c(seq, prev, docs, *, signer="5Alice", title=None, when=None):
    """A commit yObj IN THE SHAPE `build_commit` ACTUALLY PRODUCES.

    The first version of this helper put `signer` INSIDE `summary`. `build_commit` sets
    `commit["signer"]` at the top level (commit.py, beside `commit["signature"]`), and the
    `/ytypes/commit/` schema gives `summary` only `title`/`body`/`refs`. So the helper fabricated a
    shape the system cannot emit, `path_history` was written to read that shape, and TWO TESTS PINNED
    THE BUG — the mutation "read the signer off the commit root" went red for the correct code.

    A double that can produce shapes production cannot is worse than a permissive one: it does not fail
    to catch a bug, it certifies one. `test_the_helper_matches_what_build_commit_emits` now holds this
    honest against the real builder."""
    c = {"seq": seq, "documents": list(docs),
         "committed_at": when or f"2026-08-2{seq}T00:00:00Z"}
    if prev:
        c["previous_commit_kuri"] = prev
    if signer:
        c["signer"] = signer                      # TOP LEVEL, as build_commit writes it
    if title:
        c["summary"] = {"title": title}           # summary holds title/body/refs — never the signer
    return c


def _doc(path, kuri, change="modified"):
    """A `documents[]` row as `build_commit` emits one — which STRIPS None-valued keys
    (`{k: v for k, v in dict(d).items() if v is not None}`). The first version kept `kuri: None` on a
    removal, a shape the real builder cannot produce."""
    row = {"path": path, "change": change}
    if kuri is not None:
        row["kuri"] = kuri
    return row


# =====================================================================================================

def test_only_the_asked_for_path_comes_back_newest_first():
    """Three commits touch /a.txt, one touches only /b.txt. The answer is /a.txt's three versions in
    reverse chain order, and the /b.txt commit contributes nothing to them."""
    store = FakeStore({
        "c3": _c(3, "c2", [_doc("/a.txt", "k3"), _doc("/b.txt", "kb2")], title="third"),
        "c2": _c(2, "c1", [_doc("/b.txt", "kb1")], title="only b"),
        "c1": _c(1, None, [_doc("/a.txt", "k1", "added")], title="first"),
    })
    # a middle commit that touches /a.txt, to prove ordering is by chain not by discovery
    store._raw["c2b"] = json.dumps(_c(2, "c1", [_doc("/a.txt", "k2")], title="second")).encode()
    store._raw["c3"] = json.dumps(_c(3, "c2b", [_doc("/a.txt", "k3")], title="third")).encode()

    out = path_history(store, "c3", "/a.txt")

    assert out["path"] == "/a.txt"
    assert [v["kuri"] for v in out["versions"]] == ["k3", "k2", "k1"]
    assert [v["change"] for v in out["versions"]] == ["modified", "modified", "added"]
    assert [v["commit_kuri"] for v in out["versions"]] == ["c3", "c2b", "c1"]
    assert out["commits_walked"] == 3 and out["exhausted"] is False


def test_a_caller_without_the_leading_slash_gets_the_same_history():
    """`documents[]` rows carry the cascade's normalized path, and a caller reaching for
    `"docs/a.txt"` means the same leaf. Comparing raw strings would answer an EMPTY history, which reads
    as "this file has no versions" rather than "you spelled it differently"."""
    store = FakeStore({"c1": _c(1, None, [_doc("/docs/a.txt", "k1", "added")])})
    for spelling in ("docs/a.txt", "/docs/a.txt", "/docs/a.txt/", "docs/a.txt/"):
        out = path_history(store, "c1", spelling)
        assert [v["kuri"] for v in out["versions"]] == ["k1"], spelling
        assert out["path"] == "/docs/a.txt"


def test_each_version_carries_its_commits_signer_and_title():
    """Attribution is PER COMMIT, off the signed `summary` — `build_commit` signs over the canonical
    commit without the signature, so history is attributable object-by-object with no database. A commit
    with no summary yields None for both rather than inheriting the neighbour's author."""
    store = FakeStore({
        "c2": _c(2, "c1", [_doc("/a.txt", "k2")], signer="5Bob", title="bob edits"),
        "c1": _c(1, None, [_doc("/a.txt", "k1", "added")], signer=None, title=None),
    })
    out = path_history(store, "c2", "/a.txt")
    newest, oldest = out["versions"]
    assert newest["signer"] == "5Bob" and newest["title"] == "bob edits"
    assert oldest["signer"] is None and oldest["title"] is None
    assert newest["committed_at"] == "2026-08-22T00:00:00Z"
    assert newest["seq"] == 2 and oldest["seq"] == 1


def test_the_counts_distinguish_a_quiet_leaf_from_an_unrecording_commit():
    """THE PIN. A path absent from a commit's `documents[]` means one of two things — the leaf did not
    change, or the commit recorded no leaf rows at all — and those are "unchanged" and "unknown". A
    history that renders them identically lets a reader conclude a file sat still through a stretch
    where nothing was being recorded about it.

    Here: 4 commits, 2 with no `documents` at all, and /a.txt changed in 1 of the 2 that do record."""
    store = FakeStore({
        "c4": _c(4, "c3", [_doc("/a.txt", "k4")]),
        "c3": _c(3, "c2", []),                                  # recorded nothing
        "c2": _c(2, "c1", []),                                  # recorded nothing
        "c1": _c(1, None, [_doc("/b.txt", "kb")]),              # recorded, but not our leaf
    })
    out = path_history(store, "c4", "/a.txt")

    assert len(out["versions"]) == 1
    assert out["commits_walked"] == 4
    assert out["commits_recording_documents"] == 2, (
        "two of the four commits carried leaf rows; a reader must be able to tell the silent stretch "
        "from a genuinely unchanged leaf")


def test_a_bounded_walk_says_it_was_bounded():
    """The OLDEST versions are the ones a truncated walk drops, so silence would make a file look newer
    than it is. Asserted both ways: bounded reports `exhausted`, complete does not."""
    chain = {}
    for i in range(20, 0, -1):
        chain[f"c{i}"] = _c(i, f"c{i - 1}" if i > 1 else None, [_doc("/a.txt", f"k{i}")])
    store = FakeStore(chain)

    bounded = path_history(store, "c20", "/a.txt", max_commits=5)
    assert bounded["exhausted"] is True and bounded["commits_walked"] == 5
    assert [v["kuri"] for v in bounded["versions"]] == ["k20", "k19", "k18", "k17", "k16"]

    complete = path_history(store, "c20", "/a.txt")
    assert complete["exhausted"] is False and len(complete["versions"]) == 20

    # `limit` caps the VERSIONS and stops the walk — nothing older can enter a newest-first answer, so
    # walking on would be pure cost. It reports `exhausted` because older versions DO exist.
    store.gets = 0
    capped = path_history(store, "c20", "/a.txt", limit=3)
    assert len(capped["versions"]) == 3 and capped["exhausted"] is True
    assert store.gets == 3, "the walk must stop once `limit` versions are in hand"

    assert MAX_HISTORY_COMMITS == 5000            # hard-coded: the default bound is not a mystery


def test_a_leaf_that_was_removed_shows_the_removal_as_its_newest_version():
    """A `removed` row is part of the history, not the end of the record — "this file was deleted, by
    whom, when" is the question an audit trail exists to answer."""
    store = FakeStore({
        "c2": _c(2, "c1", [_doc("/a.txt", None, "removed")], signer="5Bob"),
        "c1": _c(1, None, [_doc("/a.txt", "k1", "added")], signer="5Alice"),
    })
    out = path_history(store, "c2", "/a.txt")
    assert [v["change"] for v in out["versions"]] == ["removed", "added"]
    assert out["versions"][0]["signer"] == "5Bob" and out["versions"][0]["kuri"] is None


def test_an_unknown_path_is_an_empty_history_not_an_error():
    """A path nothing ever wrote has no versions, and the counts prove the walk really happened — which
    is what separates "never written" from "we did not look"."""
    store = FakeStore({"c1": _c(1, None, [_doc("/a.txt", "k1", "added")])})
    out = path_history(store, "c1", "/never-existed.txt")
    assert out["versions"] == [] and out["commits_walked"] == 1
    assert out["commits_recording_documents"] == 1


def test_a_cyclic_chain_raises_rather_than_looping():
    """Inherited from `walk_commit_chain`, asserted here because this is the function that will be
    pointed at history from a book somebody else wrote."""
    import pytest

    store = FakeStore({"c1": _c(1, "c2", [_doc("/a.txt", "k1")]),
                       "c2": _c(2, "c1", [_doc("/a.txt", "k2")])})
    with pytest.raises(ValueError, match="cycle"):
        path_history(store, "c1", "/a.txt")


def test_the_helper_matches_what_build_commit_emits():
    """THE GUARD ON THE DOUBLE, which is what was missing. `_c` fabricated a `summary.signer` shape the
    real builder cannot produce, `path_history` was written against it, and the tests then certified the
    bug. So the helper is now checked against `build_commit` itself: whatever the real builder does with
    a signer, the double must do too."""
    from content.commit import build_commit

    class _Signer:
        ss58_address = "5RealAlice"

        def sign(self, msg):
            return b"\\x01" * 64

    # BOTH row shapes, because the difference between the double and the builder only manifests on a
    # row with a None value: `build_commit` strips those keys. A fixture with only an `added` row lets
    # the containment check pass while the double still emits `kuri: None` on removals — which is how
    # this guard survived its own mutation for one round.
    real = build_commit(seq=1, from_root=None, to_root="blake3://" + "aa" * 32,
                        previous_commit_kuri=None,
                        documents=[{"path": "/a.txt", "kuri": "blake3://" + "bb" * 32,
                                    "change": "added"},
                                   {"path": "/gone.txt", "kuri": None, "change": "removed"}],
                        changed=[], committed_at="2026-08-22T10:00:00Z", book="bk",
                        signer=_Signer(), summary={"title": "add a"})

    assert real.get("signer") == "5RealAlice", "build_commit puts signer at the TOP LEVEL"
    assert "signer" not in (real.get("summary") or {}), "…and never inside summary"
    assert (real.get("summary") or {}).get("title") == "add a"

    fake = _c(1, None, [_doc("/a.txt", "k1", "added"), _doc("/gone.txt", None, "removed")],
              signer="5RealAlice", title="add a")

    # KEY-SET CONTAINMENT, not two presence checks. The first version of this guard compared only
    # whether `signer` appeared in each place — which closes the INSTANCE and not the CLASS, and the
    # gate found the double still emitting a shape production cannot: `build_commit` drops None-valued
    # `documents[]` keys, the double kept `kuri: None`. That happens not to matter today, which is
    # exactly what was true of `summary.signer` until it wasn't. So every key the double emits must be
    # one the real builder also emits, at both levels.
    assert set(fake) <= set(real), f"the double emits keys build_commit does not: {set(fake) - set(real)}"
    assert set(fake.get("summary") or {}) <= set(real.get("summary") or {})
    real_rows, fake_rows = real.get("documents") or [], fake.get("documents") or []
    assert len(fake_rows) == len(real_rows)
    for f_row, r_row in zip(fake_rows, real_rows):
        assert set(f_row) <= set(r_row), (
            f"a documents[] row in the double carries {set(f_row) - set(r_row)}, which build_commit "
            f"strips — a double that can express shapes production cannot certifies bugs")

    # and the reader gets the signer off a REAL commit, which is the property the inversion broke
    store = FakeStore({"c1": real})
    out = path_history(store, "c1", "/a.txt")
    assert out["versions"][0]["signer"] == "5RealAlice"
    assert out["versions"][0]["title"] == "add a"


def test_two_paths_changed_in_the_SAME_commit_are_told_apart():
    """The path filter's real job, and the case the first suite never covered: its `/b.txt` commit sat
    off the walked chain, so "drop the path comparison" stayed GREEN. Here both leaves move in ONE
    commit, so only a working filter can return one of them."""
    store = FakeStore({
        "c2": _c(2, "c1", [_doc("/a.txt", "ka2"), _doc("/b.txt", "kb2")], title="both"),
        "c1": _c(1, None, [_doc("/a.txt", "ka1", "added"), _doc("/b.txt", "kb1", "added")]),
    })
    a = path_history(store, "c2", "/a.txt")
    b = path_history(store, "c2", "/b.txt")
    assert [v["kuri"] for v in a["versions"]] == ["ka2", "ka1"]
    assert [v["kuri"] for v in b["versions"]] == ["kb2", "kb1"]
    assert a["commits_walked"] == 2 and a["commits_recording_documents"] == 2


def test_a_complete_history_under_its_limit_is_not_reported_as_truncated():
    """`exhausted` means HISTORY REMAINS, not "the limit was hit". Asking for 3 versions of a 3-version
    leaf used to report a truncated history — a caller told there is more will go looking for it."""
    store = FakeStore({
        "c3": _c(3, "c2", [_doc("/a.txt", "k3")]),
        "c2": _c(2, "c1", [_doc("/a.txt", "k2")]),
        "c1": _c(1, None, [_doc("/a.txt", "k1", "added")]),
    })
    exact = path_history(store, "c3", "/a.txt", limit=3)
    assert len(exact["versions"]) == 3 and exact["exhausted"] is False, "nothing older exists"
    fewer = path_history(store, "c3", "/a.txt", limit=2)
    assert len(fewer["versions"]) == 2 and fewer["exhausted"] is True, "c1 is still behind us"


def test_a_limit_of_zero_returns_nothing_and_reads_nothing():
    """The bound used to be checked AFTER the append, so `limit=0` returned one version — a caller
    asking for none got some, and paid a store read for it."""
    store = FakeStore({"c1": _c(1, None, [_doc("/a.txt", "k1", "added")])})
    out = path_history(store, "c1", "/a.txt", limit=0)
    assert out["versions"] == [] and store.gets == 0


def test_the_root_is_not_a_leaf():
    """`""` and `"/"` normalize to `"/"`, which would then match every `documents[]` row with a missing
    or empty path — an answer assembled from malformed rows and presented as a history."""
    store = FakeStore({"c1": _c(1, None, [{"kuri": "k1", "change": "added"}])})
    for bad in ("", "/", "///"):
        with pytest.raises(ValueError, match="not a leaf"):
            path_history(store, "c1", bad)


def test_a_None_path_is_refused_by_the_guard_not_by_an_AttributeError():
    """The guard used to sit one line AFTER `normalize_path(path)`, so `path=None` died on
    `AttributeError: 'NoneType' has no attribute 'strip'` — and the `(path or "")` in the guard showed
    the case was anticipated and simply unreachable. A guard placed after the thing it protects is
    annotation, not prevention."""
    store = FakeStore({"c1": _c(1, None, [_doc("/a.txt", "k1", "added")])})
    with pytest.raises(ValueError, match="not a leaf"):
        path_history(store, "c1", None)
    assert store.gets == 0, "and it refuses before reading anything"

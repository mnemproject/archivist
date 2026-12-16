"""ops/ingest.py over a fake-chain stack — the GENERIC drain: a plain (non-timeline) book takes
default-filer uploads at their own paths, and a mixed spool (default + timeline envelopes) drains
through the one CLI."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from test_timeline_ops import _build_stack, _load_ops_timeline, _stack_book  # noqa: E402
from _pngfix import tiny_png  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_ops_ingest():
    spec = importlib.util.spec_from_file_location("ops_ingest", os.path.join(_REPO, "ops", "ingest.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _SpyMnembook:
    """A fake mnembook exposing only `channel_custodian_metadata` — the chain root read the drain rebases
    to. Records the calls so a test can assert the drain consulted the CHAIN before filing."""

    def __init__(self, chain_root):
        self.chain_root = chain_root
        self.reads = 0

    def channel_custodian_metadata(self, channel_id):
        self.reads += 1
        return self.chain_root


class _SpyArchiver:
    def __init__(self, mnembook):
        self.mnembook = mnembook


class _SpyTreeBook:
    """A minimal TreeBook-shaped book that records `load(root)` — no `refresh` (so the rebase takes the
    TreeBook branch), a lagging in-memory `root_kuri`, and an `archiver.mnembook` chain read."""

    def __init__(self, projection_root, chain_root, channel_id=4):
        self.channel_id = channel_id
        self.root_kuri = projection_root       # what the LOCAL projection resumed (can lag the chain)
        self.archiver = _SpyArchiver(_SpyMnembook(chain_root))
        self.loaded = []

    def load(self, root_kuri):
        self.loaded.append(root_kuri)
        self.root_kuri = root_kuri


def test_rebase_reads_the_chain_root_and_loads_it_when_the_projection_lags():
    """BUG-fix: the drain rebases its book to the CURRENT chain root before file+anchor, so the anchor's
    CAS base is live and can't clobber an intervening write (the stale-base lost-write incident)."""
    ops = _load_ops_ingest()
    book = _SpyTreeBook(projection_root="R1-stale-projection", chain_root="R2-live-chain")
    ops._rebase_to_chain_root(book)
    assert book.archiver.mnembook.reads == 1          # it consulted the CHAIN, not the projection
    assert book.loaded == ["R2-live-chain"]           # and rebased its base to the live chain root
    assert book.root_kuri == "R2-live-chain"


def test_rebase_is_a_noop_when_already_on_the_chain_root():
    ops = _load_ops_ingest()
    book = _SpyTreeBook(projection_root="R2", chain_root="R2")
    ops._rebase_to_chain_root(book)
    assert book.loaded == []                           # no needless reload when the base is already current


def test_rebase_prefers_the_books_own_refresh_when_it_has_one():
    """A PrincipalBook carries `refresh()` (reads the chain, loads, marks ensured); the drain uses it —
    and the rebase RETURNS the root refreshed to (the CAS base the anchor must be pinned to)."""
    ops = _load_ops_ingest()

    class _Principalish:
        def __init__(self):
            self.refreshed = 0
            self.root_kuri = None

        def refresh(self):
            self.refreshed += 1
            self.root_kuri = "blake3://" + "a" * 64      # refresh leaves the tree AT the anchored root
            return True

    book = _Principalish()
    base = ops._rebase_to_chain_root(book)
    assert book.refreshed == 1
    assert base == book.root_kuri                        # the pinned base IS the rebased-to root


def test_drain_files_onto_the_chain_root_not_a_stale_projection(tmp_path, capsys):
    """End-to-end through cmd_drain: a stack book whose in-memory tree is deliberately rewound to a STALE
    root drains a spooled upload; because the drain rebases to the chain's custodian-metadata root first,
    the filed content sits on top of the CURRENT chain state (the earlier commit is NOT lost)."""
    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REBASE", channel=11)

    # 1 · a first committed write advances the CHAIN root (custodian_metadata) — the "intervening" write.
    root_before = book.archiver.mnembook.channel_custodian_metadata(11)
    # file + anchor a leaf the "normal" way so the chain custodian-metadata advances
    book.file("/seed/first.txt", b"first anchored write", key=key, signer="owner")
    # anchor the root on-chain so channel_custodian_metadata reflects it (mimics a prior drain/commit)
    from content.commit import build_commit, canonical_json
    mb = book.archiver.mnembook
    mb.request_commit_lock(11, signer="owner")
    from_root = mb.channel_custodian_metadata(11) or ""
    mb.add_arikuri(book.root_kuri, 11, signer="owner")
    commit = build_commit(seq=0, from_root=from_root or None, to_root=book.root_kuri,
                          previous_commit_kuri=None, documents=[{"path": "/seed/first.txt",
                          "kuri": book.resolve("/seed/first.txt"), "change": "added"}],
                          changed=[], size_bytes=book.total_size, size_delta_bytes=book.total_size,
                          committed_at="t", book="REBASE")
    commit_kuri = book.store.put(canonical_json(commit).encode())
    receipt = mb.add_arikuri(commit_kuri, 11, signer="owner")
    mb.update_custodian_metadata(11, from_kuri=from_root, to_kuri=book.root_kuri, commit_kuri=commit_kuri,
                                 commit_receipt=receipt, commit_size=book.total_size, release_lock=True,
                                 signer="owner")
    chain_root = mb.channel_custodian_metadata(11)
    assert chain_root and chain_root != root_before

    # 2 · simulate a STALE in-memory tree (the projection-resumed drain that LAGS the chain — it never
    #     saw the intervening `/seed/first.txt` commit). Its leaf set is empty and its root is the older
    #     pre-seed root. Without the rebase, the drain would cascade a new root off THIS stale base and its
    #     anchor would clobber the seed commit (the lost-write incident). The rebase reloads the full chain
    #     tree first, so the seed leaf is present and survives.
    book._leaves = {}
    book._root_kuri = root_before            # None (empty channel before the seed) — the stale base

    # 3 · drain a spooled upload; the rebase pulls the book back to chain_root BEFORE filing.
    from content.inbox import Spool
    spool = Spool(str(tmp_path / "spool"))
    spool.submit([{"data": b"drained after", "mime_type": "text/plain", "path": "/drained/after.txt"}],
                 filer="default", now=1_780_000_000)
    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REBASE", "--channel", "11",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
    # the earlier committed write survived (not clobbered): both paths are reachable from the new root.
    paths = {p for p, _ in book.walk()}
    assert "/seed/first.txt" in paths and "/drained/after.txt" in paths
    # and the drain ANCHORED: the live chain root advanced to the book's new root (done ⟺ landed).
    assert book.archiver.mnembook.channel_custodian_metadata(11) == book.root_kuri


def test_drain_default_filer_into_a_plain_book(tmp_path, capsys):
    """No timeline required — the whole point of the generalization."""
    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="PLAIN", channel=9)

    from content.inbox import Spool
    spool = Spool(str(tmp_path / "spool"))
    spool.submit([{"data": b"field notes", "mime_type": "text/plain", "path": "/notes/day1.txt"}],
                 filer="default", now=1_780_000_000)
    a = ops.build_parser().parse_args(["drain", "--book-uuid", "PLAIN", "--channel", "9",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
    out = capsys.readouterr().out
    assert "done" in out and "/notes/day1.txt" in out
    assert {p for p, _ in book.walk()} >= {"/notes/day1.txt"}
    assert book.archiver.mnembook.channel_custodian_metadata(9) == book.root_kuri   # anchored (done ⟺ landed)


def test_drain_mixed_spool_default_and_timeline(tmp_path, capsys):
    ops = _load_ops_ingest()
    tl = _load_ops_timeline()
    stack, book, key = _build_stack(tmp_path)
    a = tl.build_parser().parse_args(["start", "--book-uuid", "TLBK", "--channel", "7", "--yff", "1"])
    tl.cmd_start(book, key, "owner", a)
    capsys.readouterr()

    from content.inbox import Spool
    spool = Spool(str(tmp_path / "spool"))
    spool.submit([{"data": b"doc", "mime_type": "text/plain", "path": "/docs/d.txt"}],
                 filer="default", now=1_780_000_000)
    spool.submit([{"data": tiny_png(4, 2), "mime_type": "image/png"}], filer="timeline",
                 params={"posted_at": "2026-07-01T10:00:00Z", "caption": "from phone"},
                 now=1_780_000_100)
    a = ops.build_parser().parse_args(["drain", "--book-uuid", "TLBK", "--channel", "7",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
    out = capsys.readouterr().out
    assert "/docs/d.txt" in out and "/post.yobj" in out
    assert book.archiver.mnembook.channel_custodian_metadata(7) == book.root_kuri   # anchored (done ⟺ landed)

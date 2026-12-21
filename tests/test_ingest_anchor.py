"""The lost-write fix: `ops/ingest.py drain` must ANCHOR the batch's root, so a drained request is
reachable from the LIVE chain root — a `done` ticket means *landed*, not merely *filed locally*.

The proven bug: the drain filed each envelope's leaf (+ its leaf arikuri) but NEVER advanced the channel's
`channel_custodian_metadata` (the root anchor). `list_requests` walks FROM that root, so a drained request
settled `done` in the spool yet was invisible on-chain (`drained:1 ≠ landed`). These tests drive the WHOLE
`cmd_drain` over the faithful `MetariumFake` (real commit-thread lock + custodian-metadata CAS) and assert:

  1. the drain anchors — the chain root advances to the book's new root, and a fresh reader (`PrincipalBook`,
     the request-loop's shape) that `refresh()`es FROM THE CHAIN finds the request via `list_requests`;
  2. NON-VACUOUS: reverting the anchor (draining with `stack=None`) leaves the chain root put and the request
     unreachable — AND the ticket is NOT settled `done` (it downgrades to `failed`, retryable);
  3. `done ⟺ landed` — when the anchor can't land (a stale CAS base: another writer anchored first), the drain
     HALTS that channel, settles the batch `failed` (not `done`), and returns non-zero.
"""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from test_timeline_ops import _build_stack  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SS58 = "5CSSZjoinerAddr"
NOW = "2026-07-05T09:00:00Z"


def _load_ops_ingest():
    spec = importlib.util.spec_from_file_location("ops_ingest", os.path.join(_REPO, "ops", "ingest.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _request_fields(**over):
    # create_book now requires an owning project (#377) — name one so a fresh filing validates at build.
    f = {"kind": "create_book", "target": "field-notes", "requester": SS58, "created_at": NOW,
         "params": {"project_id": "op-test"}}
    f.update(over)
    return f


def _request_item(fields):
    import json
    return {"data": json.dumps(fields).encode(), "mime_type": "application/json"}


def _reader(stack, book_uuid, channel):
    """A SEPARATE reader over the SAME store + chain — the resident request-loop's `PrincipalBook`, which
    `refresh()`es from the chain and walks `list_requests` from the anchored root (not the drain's process
    state). Its view is the on-chain truth: exactly what the lost-write bug made lie."""
    from content.archiver import Archiver
    from physical.inventory import PrincipalBook
    return PrincipalBook(Archiver(stack.make_store(book_uuid), stack.mnembook),
                         channel_id=channel, book_uuid=book_uuid, key=stack.key_for(book_uuid))


def _seed_anchored_root(stack, book, key, channel):
    """Give the book a NON-EMPTY anchored chain root (define the request yType + anchor it) — the realistic
    starting state (a request book that already carries its type). Returns the anchored root. A non-empty
    base is also what lets a stale-base race be DETECTABLE (an empty chain's CAS accepts any first anchor)."""
    from content.book_local_types import define_local_type
    from physical import requests as req
    define_local_type(book, req.REQUEST_LOCAL_TYPE, key=key, signer="owner")
    res = stack.anchor_book(book.book_uuid, channel, signer="owner", committed_at="seed")
    assert res.landed and stack.mnembook.channel_custodian_metadata(channel) == book.root_kuri
    return book.root_kuri


def _spool_one_request(tmp_path):
    """Spool ONE `request` envelope with the edge-authenticated `by`. Returns the spool dir."""
    from content.inbox import Spool
    spool = Spool(str(tmp_path / "spool"))
    spool.submit([_request_item(_request_fields())], filer="request", authenticated=SS58,
                 now=1_780_000_000)
    return str(tmp_path / "spool")


def test_drain_anchors_the_root_so_the_request_is_reachable_on_chain(tmp_path, capsys):
    """WITH the fix: the drain anchors, the chain root advances, and a fresh reader finds the request via
    list_requests (walked from the live chain root) — the drained request is reachable, not just filed."""
    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    root_before = _seed_anchored_root(stack, book, key, 4)              # the live chain root pre-drain
    _spool_one_request(tmp_path)

    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0        # green drain
    out = capsys.readouterr().out
    assert "done" in out and "/requests/" in out

    # the ANCHOR landed: the chain's custodian metadata advanced to the book's new root (past the seed).
    chain_root = stack.mnembook.channel_custodian_metadata(4)
    assert chain_root == book.root_kuri and chain_root != root_before

    # REACHABILITY (the real guarantee): a SEPARATE reader that refreshes FROM THE CHAIN sees the request.
    reader = _reader(stack, "REQBK", 4)
    assert reader.refresh() is True                                      # it loaded the anchored root
    reqs = reader.list_requests()
    assert len(reqs) == 1 and reqs[0]["requester"] == SS58 and reqs[0]["status"] == "pending"


def test_without_the_anchor_the_request_is_NOT_reachable_and_not_done(tmp_path, capsys):
    """NON-VACUOUS twin: revert the fix by draining with NO stack (the pre-fix behaviour — file, never
    anchor). The chain root stays put, the request is invisible to a chain reader, the ticket does NOT
    settle `done` (it downgrades to failed/retryable), and the drain returns non-zero. This is the exact
    lost-write incident the fix closes."""
    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    root_before = _seed_anchored_root(stack, book, key, 4)
    _spool_one_request(tmp_path)

    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                       "--spool", str(tmp_path / "spool")])
    rc = ops.cmd_drain(book, key, "owner", a, stack=None)                # anchor reverted
    out = capsys.readouterr().out

    assert rc != 0                                                       # a filed-but-unanchored drain is NOT green
    assert "failed" in out and "done" not in out                        # the ticket did not lie about landing
    assert stack.mnembook.channel_custodian_metadata(4) == root_before  # the chain root did NOT move
    # and the request is UNREACHABLE from the chain root (the bug): a chain reader pinned to the SEED root
    # sees only the seed content, never the drained request.
    reader = _reader(stack, "REQBK", 4)
    assert reader.refresh() is True and reader.root_kuri == root_before  # loaded the seed root, not the drain's
    assert reader.list_requests() == []                                  # the request never became reachable


def test_done_iff_landed_a_stale_base_settles_failed_not_done(tmp_path, capsys):
    """`done ⟺ landed` end-to-end: force the anchor to LOSE (a stale CAS base another writer advanced past)
    and prove the drain settles the batch `failed` — not `done` — and returns non-zero. We inject a stack
    proxy that hands `anchor_book` a deliberately-stale `from_root`, so its CAS pre-check HALTs exactly as a
    real concurrent writer would. The ticket must NOT claim `done` when the root didn't land."""
    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    root_before = _seed_anchored_root(stack, book, key, 4)              # a NON-empty base (stale is detectable)
    _spool_one_request(tmp_path)

    # advance the chain to some OTHER root after the drain will have rebased — modelled by a proxy that
    # forces anchor_book's base to a value the chain no longer holds (a lost CAS).
    class _StaleBaseStack:
        def __init__(self, inner):
            self._inner = inner
            self.mnembook = inner.mnembook

        def anchor_book(self, *a, **k):
            k["from_root"] = "blake3://" + "d" * 64      # a base the chain never had → CAS can't pass → HALT
            return self._inner.anchor_book(*a, **k)

    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                       "--spool", str(tmp_path / "spool")])
    rc = ops.cmd_drain(book, key, "owner", a, stack=_StaleBaseStack(stack))
    out = capsys.readouterr().out

    assert rc != 0                                                      # the anchor did not land → non-zero
    assert "failed" in out and "done" not in out                       # `done` NEVER claimed without landing
    assert stack.mnembook.channel_custodian_metadata(4) == root_before  # the chain root did NOT move (no clobber)
    # the request never became reachable — the failed ticket is honest.
    reader = _reader(stack, "REQBK", 4)
    reader.refresh()
    assert reader.list_requests() == []


def test_anchor_book_halts_on_a_stale_base_without_clobbering(tmp_path):
    """The HALT unit directly: anchor_book returns landed=False, halted=True when the chain moved past the
    base it was handed, and does NOT overwrite the intervening root (no lost write)."""
    _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    # file something so the book has a root to anchor
    book.file("/notes/a.txt", b"local content", key=key, signer="owner")
    stale_base = "blake3://" + "b" * 64            # a base that is NOT the chain's current metadata

    # advance the chain to a different root (another writer anchored first)
    mb = stack.mnembook
    other = "blake3://" + "c" * 64
    mb.request_commit_lock(4, signer="owner")
    mb.add_arikuri(other, 4, signer="owner")
    mb.update_custodian_metadata(4, from_kuri="", to_kuri=other, commit_kuri=other, commit_size=1,
                                 release_lock=True, signer="owner")

    res = stack.anchor_book("REQBK", 4, signer="owner", committed_at="t", from_root=stale_base)
    assert res.landed is False and res.halted is True
    assert stack.mnembook.channel_custodian_metadata(4) == other   # the intervening root was NOT clobbered


def test_anchor_book_is_idempotent_when_already_anchored(tmp_path):
    """Re-draining an already-anchored batch is a no-op: anchor_book sees `current == book.root_kuri` and
    returns landed=True with no CAS (mirrors drain_chain_writes' current==to_root skip)."""
    _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    book.file("/notes/a.txt", b"content", key=key, signer="owner")
    first = stack.anchor_book("REQBK", 4, signer="owner", committed_at="t")
    assert first.landed and first.commit_kuri is not None
    again = stack.anchor_book("REQBK", 4, signer="owner", committed_at="t2")
    assert again.landed and again.commit_kuri is None                # no second commit — idempotent no-op
    assert stack.mnembook.channel_custodian_metadata(4) == book.root_kuri


def test_the_drained_commit_carries_a_SUBJECT_for_the_seatless_lane(tmp_path, capsys):
    """THE LANE THAT HAD NO SUBJECT. `PrincipalBook.file_request` writes a `summary` and this path never
    calls it — `requests.ingest_filer` writes through `book.file`, and the drain anchors separately here —
    so every commit drained over the generic ingress reported `title: None`. `path_history`, and the
    console's PR timeline built on it, therefore showed a blank subject for exactly the contributions a
    reviewer has least context on: the ones filed by someone with no seat and no infra.

    The claim that "every request write funnels through `file_request`" stood in three places and was
    false about this one. It is corrected at the origin (`PrincipalBook.file_request`'s own docstring,
    which listed "the ingress filer") as well as here.

    Mutation: drop `summary=` from the drain's `anchor_book` call -> RED.
    """
    from content.commit import path_history

    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    _seed_anchored_root(stack, book, key, 4)
    _spool_one_request(tmp_path)

    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
    out = capsys.readouterr().out
    path = next(tok for tok in out.split() if tok.startswith("/requests/"))

    head = stack.mnembook.channel_commit_head(4)
    versions = path_history(book.store, head, path)["versions"]
    assert versions, f"no recorded version for the drained leaf {path}"
    title = versions[0]["title"]
    assert title, "the drained commit has no subject — the seatless lane's timeline rows are blank"

    # IT NAMES THE LEAF, and claims nothing about its KIND. The first version of this line said
    # "requests: …", because that is the lane it was written for — but `cmd_drain` registers the mail,
    # stream and default filers alongside the request one and ONE anchor covers the mixed batch, so a
    # plain `/notes/hello.txt` write got "requests: drained 1 filing(s)" as its subject on any book
    # using the generic ingress. A false claim in shipped DATA is worse than the null it replaced.
    assert "requests:" not in title, (
        f"the subject claims a category the batch does not have: {title!r}")
    assert path in title, f"a single-leaf drain should name its leaf: {title!r}"

    # DERIVED FROM THE COMMIT BODY — asserted against the commit's OWN `documents[]` rather than
    # against the drained record list, because those two can differ (`_documents_from` drops non-`done`
    # records and expands `paths`), and a title built from the wrong one is a count that describes
    # something the commit does not carry.
    import json
    commit = json.loads(bytes(book.store.get(head)).decode("utf-8"))
    (doc,) = commit["documents"]
    assert doc["change"] in title and doc["path"] in title, (title, doc)


def test_the_drained_subject_is_the_SAME_for_two_identical_drains(tmp_path, capsys):
    """The determinism, pinned at THIS call site rather than only at the seated one. `summary` rides
    inside the signed commit, so a title carrying anything the body does not — a clock, the spool path,
    a count taken from the record list instead of the document rows — adds body drift on top of the
    signature drift that is already unavoidable, and every one of those survived until this test.

    Two fresh stacks and two fresh spools, so anything run-scoped shows up as a difference.
    """
    from content.commit import path_history

    ops = _load_ops_ingest()
    titles = []
    for n in ("a", "b"):
        root = tmp_path / n
        root.mkdir()                      # `_build_stack` puts a sqlite db directly under it
        stack, book, key = _build_stack(root, book_uuid="REQBK", channel=4)
        _seed_anchored_root(stack, book, key, 4)
        _spool_one_request(root)
        a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                           "--spool", str(root / "spool")])
        assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
        out = capsys.readouterr().out
        leaf = next(tok for tok in out.split() if tok.startswith("/requests/"))
        head = stack.mnembook.channel_commit_head(4)
        titles.append(path_history(book.store, head, leaf)["versions"][0]["title"])
    assert titles[0] == titles[1], f"the drained subject is not deterministic: {titles}"


def test_a_MULTI_LEAF_drain_counts_the_commits_own_rows_and_claims_no_category(tmp_path, capsys):
    """The batch branch, and the two things it must get right.

    THE COUNT COMES FROM THE COMMIT'S `documents[]`, not from the drained record list. Those two can
    differ — one `default` envelope carrying N items is ONE record and N document rows — so a count taken
    from the records describes something the commit does not carry. `len(filed)` survived every other
    test in this file; this is the case that separates them.

    AND NO CATEGORY WORD. `cmd_drain` registers the request, mail, stream and default filers together and
    ONE anchor covers the whole batch, so a subject naming any one lane is false for the others. Here the
    batch is plain writes with no request in it at all — the shape that used to be titled
    "requests: drained 1 filing(s)".
    """
    import json

    from content.inbox import Spool

    ops = _load_ops_ingest()
    stack, book, key = _build_stack(tmp_path, book_uuid="REQBK", channel=4)
    _seed_anchored_root(stack, book, key, 4)
    spool = Spool(str(tmp_path / "spool"))
    spool.submit([{"data": b"one", "mime_type": "text/plain", "path": "/notes/one.txt"},
                  {"data": b"two", "mime_type": "text/plain", "path": "/notes/two.txt"}],
                 filer="default", now=1_780_000_000)

    a = ops.build_parser().parse_args(["drain", "--book-uuid", "REQBK", "--channel", "4",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a, stack=stack) == 0
    capsys.readouterr()

    head = stack.mnembook.channel_commit_head(4)
    commit = json.loads(bytes(book.store.get(head)).decode("utf-8"))
    rows = commit["documents"]
    assert len(rows) == 2, f"expected two leaf rows from a two-item envelope, got {rows}"
    title = (commit.get("summary") or {}).get("title") or ""
    assert title, "the drained commit has no subject"
    assert "requests:" not in title, f"a batch of plain writes titled as requests: {title!r}"
    assert str(len(rows)) in title, (
        f"the subject's count does not match the {len(rows)} rows the commit carries: {title!r}")


def test_documents_attest_a_superseded_mail_typedef_once(tmp_path):
    """mnem-core 0.25 `mail_filer` reports `typedef: {path, kuri, change}` when a mail 1.2.0 leaf superseded the
    mailbox's older `mail` type doc. That type leaf rides the batch's ONE anchor, so the commit's `documents[]`
    attests it beside the mail leaf (with the filer's `change`), once per path however many mails upgraded it."""
    ingest = _load_ops_ingest()
    k1, k2 = "blake3://" + "a" * 64, "blake3://" + "b" * 64
    td = {"path": "/ytypes/mail/v1/type.yobj", "kuri": k2, "change": "modified"}
    records = [{"status": "done", "path": "/mail/2026-12/18/u1.yobj", "kuri": k1, "typedef": td},
               {"status": "done", "path": "/mail/2026-12/18/u2.yobj", "kuri": k1, "typedef": dict(td)},
               {"status": "failed", "path": "/mail/2026-12/18/u3.yobj", "typedef": {"path": "/other"}},
               {"status": "done", "path": "/notes/a.txt"}]
    docs = ingest._documents_from(records)
    assert docs == [{"path": "/mail/2026-12/18/u1.yobj", "change": "added", "kuri": k1},
                    {"path": td["path"], "change": "modified", "kuri": k2},
                    {"path": "/mail/2026-12/18/u2.yobj", "change": "added", "kuri": k1},
                    {"path": "/notes/a.txt", "change": "added"}]

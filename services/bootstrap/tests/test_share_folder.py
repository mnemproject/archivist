"""`share_folder` — promoting a folder in book A to its OWN book B (SF1).

Sharing a folder does not grant sub-book access; the folder BECOMES a book and ordinary book-level
access applies from then on. Over the faithful chain double (MetariumFake — real commit-lock, custodian
CAS, arikuri set), so provisioning + both anchors run for real.

THE LOAD-BEARING TEST IS `test_the_promoted_book_is_rekeyed_*`. The whole design rests on B not sharing
A's content key: if it did, the promotion would provide no cryptographic isolation and the reference
would be decorative. That property is asserted here against generated key bytes, twice — with a keyring
path configured and with none — because a re-key that only holds in one keyring mode is a configuration
artifact, not an invariant.

MUTATION LOG — each claim below was verified by making the edit and watching the named test go RED, then
reverting. The first two entries are the ones worth reading, because in each case the WEAKER form of the
same test stayed GREEN under the identical mutation:

  N1  delete the top-of-function `if acl_kind not in ACL_KINDS` wall in `share_folder` — i.e. reproduce the
      state #454 left the function in
      RED: test_a_bogus_acl_kind_is_refused_BEFORE_ANYTHING_IS_TOUCHED, at the `_channels(s)` assertion
      GREEN, under the SAME mutation: the pre-review form of that test (`pytest.raises(ValueError,
      match="acl_kind")` and nothing else). It passed while a second channel was minted (2 -> 3) and A's
      paths went from ['/docs/private.txt', '/docs/shared/a.txt', '/docs/shared/deep/b.txt', '/readme.md']
      down to ['/docs/private.txt', '/readme.md'] — an orphan book plus a source book whose promoted leaves
      had been vacated with no reference filed. That is why the test asserts STATE, not exception type: the
      exception type was correct all along, which is how the bug reached review AND how #454 removed the
      wall without a single test complaining.
  N2  make the `AlreadyPromoted` refusal path call `provision_book` before it raises (the refusal falls
      through to provisioning, exception unchanged)
      RED: test_re_promoting_a_promoted_folder_is_refused_and_names_the_existing_book,
           test_an_origin_request_does_not_turn_a_finished_promotion_into_a_second_reference
      GREEN, under the SAME mutation: the pre-#454 form of the guard,
      `channels_before = len(s.mnembook.channels) if hasattr(s.mnembook, "channels") else None`.
      `MnembookClient` has no `channels` attribute, so `channels_before` was None, the comparison was
      `None == None`, and the "no second book was provisioned" claim never ran. It passed while the real
      count went 3 -> 4. `_channels()` reads the chain double's own counter instead, which is why N2 now
      bites.
  N3  `share_folder` stops passing `promoted_from=` to `file_book_reference`
      RED: test_a_promotion_always_records_promoted_from,
           test_promoted_from_cannot_disagree_with_the_registrations_promotion_purpose,
           test_a_resumed_drive_records_the_FIRST_drives_commit_not_its_own
  N4  `_adopt` returns `stack.mnembook.channel_commit_head(source_channel_id)` (this drive's head) instead
      of the fork's head read back out of the registration's `promotion_purpose`
      RED: test_a_resumed_drive_records_the_FIRST_drives_commit_not_its_own — and ONLY that one, which is
      the argument for its existence: nothing else in this suite advances A between the two drives, so
      nothing else can tell the two commit heads apart.
"""
import json
import sqlite3
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.share_folder import (AlreadyPromoted, LocalCopyDiffers, PromotionDiverged,  # noqa: E402
                                    parse_promotion_purpose, promotion_purpose, share_folder)
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402

KEY = generate_key()
PROJECT = "shareco"
# the governance request uuid the resume tests drive twice — `share_folder`'s at-least-once dedup key
REQ = "req-0000-share-the-folder"

# The reference yType id + the sealed-by-default acl_kind are hard-coded here ON PURPOSE: reading them
# off `content.book_reference` would make this suite agree with whatever that module says, including
# after a change nobody meant to make.
REFERENCE_YTYPE = "/ytypes/book_reference/"
SEALED_ACL_KIND = "reader"


def _stack(tmp_path, *, keyring_paths=True):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    kw = ({"keyring_paths": [str(tmp_path / "dep-keyring.json"), str(tmp_path / "backup-keyring.json")]}
          if keyring_paths else {})
    s = build_stack(cfg, chain_client=chain, content_key=KEY, escrow=False, **kw)
    s.mnembook.create_channel("cust", signer="cust")     # consume ch1 = the custodian inventory
    s.mnembook.add_actant(1, "cust", signer="cust")
    return s


def _project(s):
    """An ACTIVE project in the stack's inventory — `register_book`'s register-project-first wall."""
    from physical.app_registry import build_project
    s.inventory.define_project_type(signer="cust", committed_at="t0")
    s.inventory.file_project(build_project(PROJECT, "Share Co"), signer="cust", committed_at="t0")
    return PROJECT


def _source(s, files):
    """A writable source book seeded with `files` (one commit each). Returns (channel_id, book_uuid)."""
    ch, book = s.create_book("cust", signer="cust")
    s.mnembook.add_actant(ch, "cust", signer="cust")
    for i, (path, data) in enumerate(files):
        s.commit(book, path, data, ch, key=s.key_for(book), signer="cust", committed_at=f"t{i}")
    return ch, book


FILES = [("docs/shared/a.txt", b"alpha"), ("docs/shared/deep/b.txt", b"beta"),
         ("docs/private.txt", b"secret"), ("readme.md", b"top")]


def _channels(s):
    """How many channels the chain double has EVER created — `MetariumFake._cid`, the counter
    `channel_added` bumps. A promotion that mints a second book is visible here as a bump.

    Reached through `s.mnembook._client` because the stack wraps the fake in a `MnembookClient`: the fake's
    state is NOT on `s.mnembook`, which is why `hasattr(s.mnembook, "channels")` is False and the guard the
    already-promoted test hid behind ("and NO second book was provisioned") never actually asserted it."""
    return s.mnembook._client._cid


def _promote(s, tmp_path, *, files=None, folder="docs/shared", **kw):
    ch, book = _source(s, FILES if files is None else files)
    _project(s)
    out = share_folder(s, book, ch, folder, configurator="cust", signer="cust", committed_at="tp",
                       project_id=PROJECT, **kw)
    return ch, book, out


# ---- THE re-key proof --------------------------------------------------------------------------------

def test_the_promoted_book_is_rekeyed_it_never_shares_the_source_key(tmp_path):
    """B's content key differs from A's. Without this the promotion isolates NOTHING: a holder of A's
    key could unseal every blob in B, so "the folder is its own book now" would be a UI claim with no
    cryptographic content."""
    s = _stack(tmp_path)
    _ch, book, out = _promote(s, tmp_path)

    source_key = s.key_for(book)
    assert isinstance(out.key, bytes) and len(out.key) >= 16       # real key material, not a placeholder
    assert out.key != source_key                                  # THE property
    assert s.key_for(out.book_uuid) == out.key                    # and it is what the keyring resolves
    assert s.key_for(out.book_uuid) != source_key
    # ...and it is the key that actually unseals B — a distinct-but-wrong key would pass the != above
    assert s.retrieve(out.book_uuid, "a.txt", out.channel_id, key=out.key) == b"alpha"
    # the source key must NOT open B's blobs (the isolation the re-key buys)
    with pytest.raises(Exception):
        s.retrieve(out.book_uuid, "a.txt", out.channel_id, key=source_key)


def test_the_promoted_book_is_rekeyed_with_no_keyring_path_configured_too(tmp_path):
    """The re-key is an INVARIANT of provisioning, not an effect of running in per-book-keyring mode.
    `keyring_paths` controls PERSISTENCE (mint auto-saves); a single-key deployment with no paths must
    still hand the promoted book its own key, or the isolation would depend on deployment config."""
    s = _stack(tmp_path, keyring_paths=False)
    _ch, book, out = _promote(s, tmp_path)
    assert out.key != s.key_for(book)
    assert s.key_for(out.book_uuid) == out.key


def test_two_promotions_of_sibling_folders_get_different_keys(tmp_path):
    """Each promotion mints its own key — two promoted books are isolated from each other as well as
    from the source (a shared "promoted books" key would be the same failure one level up)."""
    s = _stack(tmp_path)
    ch, book = _source(s, [("x/one.txt", b"1"), ("y/two.txt", b"2")])
    _project(s)
    a = share_folder(s, book, ch, "x", configurator="cust", signer="cust", committed_at="t8",
                     project_id=PROJECT)
    b = share_folder(s, book, ch, "y", configurator="cust", signer="cust", committed_at="t9",
                     project_id=PROJECT)
    assert a.key != b.key and a.key != s.key_for(book) and b.key != s.key_for(book)
    assert a.book_uuid != b.book_uuid and a.channel_id != b.channel_id


# ---- what MOVED vs what was REFERENCED ---------------------------------------------------------------

def test_the_folders_leaves_move_to_the_new_books_root_repathed(tmp_path):
    s = _stack(tmp_path)
    _ch, _book, out = _promote(s, tmp_path)
    # the promoted folder becomes B's ROOT: paths are relative to it, not carried over verbatim
    assert sorted(p for p, _k in s._book(out.book_uuid, out.channel_id).walk()) == [
        "/a.txt", "/deep/b.txt"]
    assert s.retrieve(out.book_uuid, "a.txt", out.channel_id, key=out.key) == b"alpha"
    assert s.retrieve(out.book_uuid, "deep/b.txt", out.channel_id, key=out.key) == b"beta"


def test_the_source_folder_is_vacated_and_the_rest_of_the_book_is_untouched(tmp_path):
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    a = s.open_book(book, ch)
    a.refresh()
    paths = sorted(p for p, _k in a.walk())
    # the promoted leaves are GONE from A, the reference stands where the folder was, siblings survive
    assert "/docs/shared/a.txt" not in paths and "/docs/shared/deep/b.txt" not in paths
    assert "/docs/shared" in paths                       # now a LEAF (the reference), not a folder
    assert "/docs/private.txt" in paths and "/readme.md" in paths
    assert s.retrieve(book, "docs/private.txt", ch, key=s.key_for(book)) == b"secret"


def test_the_promoted_bytes_are_re_sealed_into_the_new_book_not_shared(tmp_path):
    """The promotion writes B's OWN sealed objects. It cannot adopt A's: the object key is book-scoped
    (`<book_uuid>/<schema>/<ab>/<cd>/<hash>`), so B's store cannot even address A's blobs, and a fork is
    always re-keyed so the ciphertext differs anyway. Pinned as an EXPECTATION, not smuggled in as a
    surprise: the promoted leaf kuris in B are disjoint from the ones A held."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    b_kuris = {k for _p, k in s._book(out.book_uuid, out.channel_id).walk()}
    assert b_kuris and all(not s.book_store(book).has(k) for k in b_kuris)
    # the promotion reports exactly which of A's paths it took
    assert out.promoted_paths == ("/docs/shared/a.txt", "/docs/shared/deep/b.txt")
    assert s.mnembook.channel_custodian_metadata(ch) != out.source_root_kuri   # A's root did move


def test_the_new_books_root_is_not_the_source_folders_tree_kuri(tmp_path):
    """A promoted book's root can NEVER equal the folder's tree kuri in A — re-keying moves every leaf
    kuri, folder yObjs embed their own label/uuid, and child labels are full logical paths. Pinned so
    nobody later "optimizes" the promotion into a root-kuri handoff and silently loses the re-key."""
    s = _stack(tmp_path)
    _ch, _book, out = _promote(s, tmp_path)
    assert out.source_folder_kuri and out.root_kuri
    assert out.root_kuri != out.source_folder_kuri
    assert out.root_kuri != out.source_root_kuri


# ---- the reference left behind -----------------------------------------------------------------------

def test_the_reference_is_a_book_reference_pointing_at_the_new_book(tmp_path):
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    a = s.open_book(book, ch)
    a.refresh()
    child = next(c for c in a.list("/docs") if c.label == "/docs/shared")
    assert child.ytype == REFERENCE_YTYPE and not child.is_folder
    ref = a.read_record("/docs/shared")
    assert ref["book_uuid"] == out.book_uuid and ref["channel_id"] == out.channel_id
    assert ref["display_name"] == "shared"
    assert out.at_path == "/docs/shared"


def test_the_reference_is_sealed_by_default(tmp_path):
    """A reference to a PRIVATE book is itself a disclosure — of that book's existence, uuid and channel
    — to every reader of A. So the default must be sealed, and the default `acl_kind` must be a
    non-public one. `read_public` returns the RAW stored bytes: sealed bytes are not parseable JSON."""
    import json
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    assert out.acl_kind == SEALED_ACL_KIND
    a = s.open_book(book, ch)
    a.refresh()
    with pytest.raises(Exception):
        json.loads(a.read_public("/docs/shared"))       # not plaintext → sealed
    assert a.read_record("/docs/shared")["acl_kind"] == SEALED_ACL_KIND   # and it unseals with A's key


def test_only_a_genuinely_public_target_files_a_plaintext_reference(tmp_path):
    """The one case where the leaf may be unsealed: `acl_kind="public"` says the target channel is
    directly readable, so the reference discloses nothing that is not already public. `share_folder`
    takes no `public=` flag — sealing is derived, so the mistake is unrepresentable."""
    import json
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path, acl_kind="public")
    a = s.open_book(book, ch)
    a.refresh()
    assert json.loads(a.read_public("/docs/shared"))["book_uuid"] == out.book_uuid


def test_a_bogus_acl_kind_is_refused_BEFORE_ANYTHING_IS_TOUCHED(tmp_path):
    """ORDERING PIN, and the reason it asserts state rather than just `pytest.raises` is the bug it guards.

    `acl_kind` used to be validated only inside `file_book_reference`, i.e. in step 2. By the time it fired,
    step 1 had already minted book B — channel, uuid, key, seats, project registration and a sealed copy of
    the whole subtree — and `unfile_records` had already vacated the folder from A's local projection, which
    `cascade` WRITES THROUGH, so the vacate outlived the process even though the call never reached the
    anchor. One typo therefore left an orphan B AND a corrupted-but-unanchored A, where the next unrelated
    write+anchor on that book handle would permanently commit the vacated root with the content gone.

    THE EXCEPTION TYPE WAS ALREADY CORRECT WHILE THAT BUG WAS LIVE. A test asserting only
    `raises(ValueError, match="acl_kind")` passed throughout — which is how the bug reached review in the
    first place, and how #454 was later able to delete the top-of-function wall again without a single test
    going red. So this asserts the STATE: nothing provisioned, and A intact down to the leaf bytes."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    before_channels = _channels(s)
    before_paths = _a_paths(s, book, ch)
    before_root = s.mnembook.channel_custodian_metadata(ch)

    with pytest.raises(ValueError, match="acl_kind"):
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp",
                     project_id=PROJECT, acl_kind="everyone")

    # NOTHING WAS PROVISIONED — no channel minted, no book registered to the project
    assert _channels(s) == before_channels
    assert s.inventory.list_book_registrations() == []
    # AND A IS UNTOUCHED — same leaves, same bytes, chain root unmoved. `before_paths` is compared whole, so
    # a leaf lost anywhere in A fails this, not only one under the promoted folder.
    assert _a_paths(s, book, ch) == before_paths
    assert "/docs/shared/a.txt" in before_paths                  # the guard is guarding something
    assert s.retrieve(book, "docs/shared/a.txt", ch, key=s.key_for(book)) == b"alpha"
    assert s.mnembook.channel_custodian_metadata(ch) == before_root
    # ...so the promotion is still POSSIBLE: the refusal cost nothing and did not poison the path
    out = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp",
                       project_id=PROJECT, acl_kind="reader")
    assert out.acl_kind == "reader"


# ---- `promoted_from` — the provenance edge across the promotion boundary ------------------------------
#
# The design plan (`docs/shared-folder-as-book-design-plan.md` in mnem-cloud, merged as #225) requires it of
# a reference a promotion created: "a required field, not an optional nicety". It is OPTIONAL on the yType
# (a reference to a book that already existed has no fork to describe — argued in the content suite) and
# MANDATORY here, in the only layer that knows a promotion happened. These tests are what make that split a
# guarantee rather than a comment.

def test_a_promotion_always_records_promoted_from(tmp_path):
    """UNCONDITIONAL. No `share_folder` argument switches provenance off and no path files a reference
    without it, so this asserts the whole sub-record by value — a key silently dropped from a provenance
    record is not recoverable after the fact."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    a = s.open_book(book, ch)
    a.refresh()
    prov = a.read_record("/docs/shared")["promoted_from"]
    assert prov == {"book_uuid": book, "channel_id": ch, "folder_path": "/docs/shared",
                    "commit_kuri": out.source_commit_kuri}
    # the SOURCE coordinates, never the target's — the direction of the edge is the entire point
    assert prov["book_uuid"] == book != out.book_uuid
    assert prov["channel_id"] == ch != out.channel_id


def test_promoted_from_cannot_disagree_with_the_registrations_promotion_purpose(tmp_path):
    """The same fact is recorded twice — modelled on the reference in A, free-text on B's
    `book_registration.purpose` — from ONE set of locals, precisely so the two cannot drift. Pinned by
    parsing the string back and comparing field by field: an edit that re-reads or re-observes either half
    instead of sharing the values breaks this."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    a = s.open_book(book, ch)
    a.refresh()
    prov = a.read_record("/docs/shared")["promoted_from"]
    parsed = parse_promotion_purpose(_registration(s, out.book_uuid)["purpose"])
    assert parsed is not None
    assert prov["book_uuid"] == parsed["source_book_uuid"]
    assert prov["channel_id"] == parsed["source_channel_id"]
    assert prov["folder_path"] == parsed["folder_path"]
    assert prov["commit_kuri"] == parsed["source_commit_kuri"]


def test_a_resumed_drive_records_the_FIRST_drives_commit_not_its_own(tmp_path, monkeypatch):
    """THE SUBTLE ONE. On an `origin_request` adopt, `promoted_from.commit_kuri` must name the head the FORK
    was cut from — the first drive's — not the head this drive observes. B's sealed content came from that
    earlier snapshot and A has committed again since, so stamping the current head would put a commit that
    POSTDATES the content it claims to describe into the one field whose whole job is to be trustworthy to an
    auditor years later. Plausible-looking and unfalsifiable, which is worse than absent.

    Driven at the earlier crash point so A's folder is still present and step 2 runs in full."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)

    first_book = next(r["book_uuid"] for r in s.inventory.list_book_registrations()
                      if r.get("origin_request") == REQ)
    fork_commit = parse_promotion_purpose(_registration(s, first_book)["purpose"])["source_commit_kuri"]

    # A MOVES ON between the drives, so "the first drive's head" and "the current head" are different
    # strings. Without this step the test would pass against the wrong implementation too.
    s.commit(book, "docs/private2.txt", b"later", ch, key=s.key_for(book), signer="cust",
             committed_at="t9")
    assert s.mnembook.channel_commit_head(ch) != fork_commit

    out = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                       committed_at="tp2", project_id=PROJECT, origin_request=REQ)
    assert out.adopted is True

    a = s.open_book(book, ch)
    a.refresh()
    prov = a.read_record("/docs/shared")["promoted_from"]
    assert prov["commit_kuri"] == fork_commit                       # THE property
    assert prov["commit_kuri"] != s.mnembook.channel_commit_head(ch)
    # `SharedFolder.source_commit_kuri` still describes THIS drive (its docstring says so): two different
    # answers to two different questions, pinned rather than left to drift into agreement by accident.
    assert out.source_commit_kuri != prov["commit_kuri"]


def test_a_reader_of_the_old_location_resolves_through_to_the_new_book(tmp_path):
    """The point of the reference: the promotion is non-breaking. A walk of A that meets the reference
    attaches B's tree at the old folder path."""
    from content.book_reference import attach_references
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    a = s.open_book(book, ch)
    a.refresh()

    def opener(bu, cid):
        # the opener must return a LOADED book: `attach_references` calls `.list("/")`, and a
        # freshly-constructed Databook's tree is empty until it is pointed at a root (an unloaded book
        # degrades to SKIP_UNREADABLE, which looks exactly like no access).
        b = s.open_book(bu, cid, key=out.key)
        b.refresh()
        return b

    view = attach_references(a, "/docs", opener=opener)
    assert [at.at_path for at in view.attached] == ["/docs/shared"]
    attached = view.attached[0]
    assert attached.book_uuid == out.book_uuid and attached.channel_id == out.channel_id
    assert sorted(c.label for c in attached.view.entries) == ["/a.txt", "/deep"]


# ---- the removals and the reference land in ONE commit -----------------------------------------------

def test_one_commit_attests_both_the_removals_and_the_reference(tmp_path):
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    head = s.mnembook.channel_commit_head(ch)
    commit = __import__("json").loads(bytes(s.book_store(book).get(head)).decode("utf-8"))
    docs = {d["path"]: d["change"] for d in commit["documents"]}
    assert docs["/docs/shared/a.txt"] == "removed"
    assert docs["/docs/shared/deep/b.txt"] == "removed"
    assert docs["/docs/shared"] == "added"
    assert commit["root_kuri"] == s.mnembook.channel_custodian_metadata(ch)


def test_a_writer_that_races_the_promotion_is_not_clobbered(tmp_path):
    """A promotion holds A open across a whole provisioning flow — many chain round trips — so an
    interleaved writer on A is a real window, not a theoretical one. `Databook.anchor`'s DEFAULT base is
    re-read at CAS time, which therefore can never halt: it would CAS our root (derived from the root we
    read at the start) over the racer's, silently dropping their commit. The promotion pins the base it
    observed instead, so the race FAILS LOUDLY.

    The racer is a SECOND stack over the same chain + same content store but its own index db — a second
    node, whose commit advances the chain without advancing this stack's projection. It fires inside the
    provisioning window, which is exactly where the real race lives."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    chain = s.mnembook._client
    assert isinstance(chain, MetariumFake)          # the second node must share the SAME chain double
    cfg2 = default_config("local", storage_dir=str(tmp_path / "dep"),
                          index_db_path=str(tmp_path / "other-node.db"), inventory_channel_id=1)
    s2 = build_stack(cfg2, chain_client=chain, content_key=KEY)

    real_provision = s.provision_book

    def racing(*a, **kw):
        out = real_provision(*a, **kw)
        s2.commit(book, "racer.txt", b"another node got here first", ch,
                  key=s2.key_for(book), signer="cust", committed_at="tr")
        return out

    s.provision_book = racing
    # the CAS wall itself, named — so this cannot pass on some unrelated exception
    with pytest.raises(Exception, match="ChannelCustodianMetadataMismatch"):
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                     committed_at="tp", project_id=PROJECT)

    # the racer's commit is still the chain's root, and their leaf is still reachable from it
    a = s2.open_book(book, ch)
    a.refresh()
    assert a.root_kuri == s.mnembook.channel_custodian_metadata(ch)
    assert "/racer.txt" in {p for p, _k in a.walk()}
    # NOTE the cost this makes visible: the promotion is not atomic, so the loud failure leaves B
    # provisioned and registered with no reference in A. Losing a book to a retry is recoverable;
    # silently losing another writer's commit is not. See the module docstring on `origin_request`.


# ---- registration + provenance ------------------------------------------------------------------------

def test_the_promoted_book_is_registered_to_the_project_with_the_source_coordinates(tmp_path):
    from physical.app_registry import project_uuid
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    regs = {r["book_uuid"]: r for r in s.inventory.list_book_registrations(project_uuid(PROJECT))}
    assert out.book_uuid in regs
    reg = regs[out.book_uuid]
    assert reg["channel_id"] == out.channel_id and reg["project_id"] == PROJECT
    # PROVENANCE: the only durable record of where B came from is this coordinate string. Its exact
    # shape is pinned so it stays parseable — the source book, channel, folder, root and commit head.
    assert reg["purpose"] == (f"share_folder src={book}@ch{ch} path=/docs/shared "
                             f"root={out.source_root_kuri} commit={out.source_commit_kuri}")


def test_promotion_purpose_has_a_fixed_parseable_shape():
    assert promotion_purpose("bk", 7, "/docs/shared", "blake3://rrr", "blake3://ccc") == (
        "share_folder src=bk@ch7 path=/docs/shared root=blake3://rrr commit=blake3://ccc")
    # a source with no commit head yet renders an EMPTY commit field, never the string "None"
    assert promotion_purpose("bk", 7, "/x", "blake3://rrr", None).endswith("commit=")


def test_the_new_book_does_not_inherit_the_sources_commit_chain(tmp_path):
    """What provenance is LOST: B's lineage is fresh. Its first commit chains off nothing in A, so A's
    history of the promoted leaves is not reachable from B — only the coordinate string above finds it."""
    import json
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    b_head = s.mnembook.channel_commit_head(out.channel_id)
    commit = json.loads(bytes(s.book_store(out.book_uuid).get(b_head)).decode("utf-8"))
    assert commit["seq"] == 0
    assert not commit.get("previous_commit_kuri")
    assert not commit.get("from_root")
    assert out.source_commit_kuri and out.source_commit_kuri != b_head


# ---- idempotency: REFUSED, and the refusal names the existing book ------------------------------------

@pytest.mark.parametrize("again", [None, REQ], ids=["anew", "the-same-request"])
def test_re_promoting_a_folder_shared_with_everyone_names_the_existing_book_too(tmp_path, again):
    """Its reference is in plaintext, which the sealed reader cannot open."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path, acl_kind="public", origin_request=REQ)
    before = _channels(s)
    with pytest.raises(AlreadyPromoted) as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp2",
                     project_id=PROJECT, acl_kind="public", origin_request=again)
    assert exc.value.book_uuid == out.book_uuid and exc.value.channel_id == out.channel_id
    assert _channels(s) == before


def test_re_promoting_a_promoted_folder_is_refused_and_names_the_existing_book(tmp_path):
    """The chosen semantics: REFUSE, not idempotent-adopt. A second promotion would mint a second
    channel/uuid/key before anything read the reference, and only one book can hang at the path — the
    other would be stranded and invisible. The refusal carries the existing target so a caller can adopt
    it deliberately rather than being told to trust a leaf as proof a book exists."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path)
    channels_before = _channels(s)
    with pytest.raises(AlreadyPromoted) as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp2",
                     project_id=PROJECT)
    assert exc.value.book_uuid == out.book_uuid and exc.value.channel_id == out.channel_id
    assert "already" in str(exc.value)
    assert _channels(s) == channels_before                # and NO second book was provisioned


def test_an_origin_request_does_not_turn_a_finished_promotion_into_a_second_reference(tmp_path):
    """ORDERING PIN. The `origin_request` resolution deliberately runs AFTER the already-promoted check, so
    a re-drive of a promotion that FINISHED still hears `AlreadyPromoted` — naming the very book the adopt
    would have returned. Resolve it earlier and the adopt would walk into step 2 and try to file a second
    leaf at an occupied path, reporting a duplicate-label tree complaint for "you already did this"."""
    s = _stack(tmp_path)
    ch, book, out = _promote(s, tmp_path, origin_request=REQ)
    before = _channels(s)
    with pytest.raises(AlreadyPromoted) as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp2",
                     project_id=PROJECT, origin_request=REQ)
    assert exc.value.book_uuid == out.book_uuid and exc.value.channel_id == out.channel_id
    assert _channels(s) == before


def test_promoting_a_file_leaf_is_refused_as_a_shape_error_not_as_already_promoted(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    with pytest.raises(ValueError, match="FILE leaf") as exc:
        share_folder(s, book, ch, "readme.md", configurator="cust", signer="cust", committed_at="tp",
                     project_id=PROJECT)
    assert not isinstance(exc.value, AlreadyPromoted)


def test_promoting_an_absent_folder_is_refused(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    with pytest.raises(ValueError, match="no folder at"):
        share_folder(s, book, ch, "docs/nope", configurator="cust", signer="cust", committed_at="tp",
                     project_id=PROJECT)


def test_promoting_the_book_root_is_refused(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    with pytest.raises(ValueError, match="already IS a book"):
        share_folder(s, book, ch, "/", configurator="cust", signer="cust", committed_at="tp",
                     project_id=PROJECT)


def test_a_promotion_needs_a_project(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    with pytest.raises(ValueError, match="project_id is required"):
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp",
                     project_id="")


# ---- seats ------------------------------------------------------------------------------------------

def test_the_promoted_books_channel_is_seated(tmp_path):
    s = _stack(tmp_path)
    _ch, _book, out = _promote(s, tmp_path, writers=["mate"], readers=["guest"])
    assert {"cust", "mate"} <= set(s.mnembook.channel_actants(out.channel_id))
    assert "guest" in set(s.mnembook.channel_listeners(out.channel_id))


# ---- the subtree seed on the provisioning primitive itself -------------------------------------------

def test_provision_book_source_path_seeds_only_that_subtree(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    new_ch, new_book, key = s.provision_book("cust", signer="cust", committed_at="t7",
                                             source_book_uuid=book, source_channel_id=ch,
                                             source_path="docs/shared")
    assert sorted(p for p, _k in s._book(new_book, new_ch).walk()) == ["/a.txt", "/deep/b.txt"]
    assert key != s.key_for(book)


def test_provision_book_refuses_a_source_path_that_is_not_a_folder(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    with pytest.raises(ValueError, match="not a folder"):
        s.provision_book("cust", signer="cust", committed_at="t7", source_book_uuid=book,
                         source_channel_id=ch, source_path="readme.md")
    with pytest.raises(ValueError, match="not a folder"):
        s.provision_book("cust", signer="cust", committed_at="t7", source_book_uuid=book,
                         source_channel_id=ch, source_path="docs/absent")


def test_provision_book_with_no_source_path_still_forks_the_whole_book(tmp_path):
    """The added parameter must not change the existing whole-book fork."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    new_ch, new_book, _key = s.provision_book("cust", signer="cust", committed_at="t7",
                                              source_book_uuid=book, source_channel_id=ch)
    assert sorted(p for p, _k in s._book(new_book, new_ch).walk()) == [
        "/docs/private.txt", "/docs/shared/a.txt", "/docs/shared/deep/b.txt", "/readme.md"]


# ---- RESUME: `origin_request` is the one key that survives the crash ---------------------------------
#
# The promotion is not atomic and never can be (it spans two books and a chain anchor). What it CAN do is
# converge: a re-drive of the same governance request must finish the first drive's promotion rather than
# mint a second book beside it. These tests drive the promotion twice across BOTH interesting crash points
# and assert convergence on ONE book_uuid/channel_id — and, in the no-key counterfactuals, show the
# divergence the key prevents (so the pin cannot pass by accident on a build where the adopt does nothing).

def _kill_at(monkeypatch, where):
    """Make the promotion die at `where` ("unfile" | "reference") the way a crashing process would: after
    step 1 has fully landed B, before step 3 anchors A. Returns the exception type raised."""
    class Died(RuntimeError):
        pass

    def boom(*_a, **_kw):
        raise Died("the process died here")

    if where == "unfile":
        # BEFORE A is touched at all — A's tree and its projection are exactly as the promotion found them.
        monkeypatch.setattr("content.databook.Databook.unfile_records", boom)
    else:
        # AFTER the files were taken out, in the session that is not anchored yet.
        monkeypatch.setattr("content.book_reference.file_book_reference", boom)
    return Died


def _registration(s, book_uuid):
    from physical.app_registry import project_uuid
    return next((r for r in s.inventory.list_book_registrations(project_uuid(PROJECT))
                 if r["book_uuid"] == book_uuid), None)


def _a_paths(s, book, ch):
    a = s.open_book(book, ch)
    if not a.resume():
        a.refresh()
    return sorted(p for p, _k in a.walk())


def test_the_request_uuid_is_stamped_on_the_promoted_books_registration(tmp_path):
    """The stamp is the whole mechanism — everything below reads it back. It rides
    `share_folder` → `provision_book` → `create_book` → `register_book` onto `book_registration`."""
    s = _stack(tmp_path)
    _ch, _book, out = _promote(s, tmp_path, origin_request=REQ)
    assert _registration(s, out.book_uuid)["origin_request"] == REQ
    assert out.adopted is False                       # a first drive provisions; it does not adopt


def test_a_re_drive_after_a_crash_before_the_reference_adopts_the_same_book(tmp_path, monkeypatch):
    """THE PIN: the first drive dies filing the reference, i.e. AFTER B is provisioned/keyed/registered. So the re-drive
    finds no reference to refuse on (`AlreadyPromoted` is silent by construction).

    With the key it resolves the registration the first drive filed, ADOPTS that book, and files the
    reference the dead drive owed: same book_uuid, same channel_id, NO second channel."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "reference")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)

    # what the re-drive finds: B exists and is registered, and nothing points at it from anywhere.
    orphan = _registration(s, next(r["book_uuid"] for r in s.inventory.list_book_registrations()
                                   if r.get("origin_request") == REQ))
    assert orphan is not None
    channels_after_first = _channels(s)
    assert "/docs/shared/a.txt" in _a_paths(s, book, ch)          # A is as it was, in this machine's copy too
    assert "/docs/shared" not in _a_paths(s, book, ch)            # ...and no reference filed

    out = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                       committed_at="tp2", project_id=PROJECT, origin_request=REQ)

    assert out.adopted is True
    assert out.book_uuid == orphan["book_uuid"] and out.channel_id == orphan["channel_id"]
    assert _channels(s) == channels_after_first       # NO second book was minted
    # the reference the first drive owed now stands where the folder was, pointing at the SAME book
    a = s.open_book(book, ch)
    a.refresh()
    child = next(c for c in a.list("/docs") if c.label == "/docs/shared")
    assert child.ytype == REFERENCE_YTYPE
    assert a.read_record("/docs/shared")["book_uuid"] == out.book_uuid
    # ...and the content is readable out of the adopted book under the key the FIRST drive minted
    assert s.retrieve(out.book_uuid, "a.txt", out.channel_id, key=out.key) == b"alpha"
    assert out.key == s.key_for(out.book_uuid) != s.key_for(book)
    # this drive took the files out, and its one commit says so
    assert out.promoted_paths == ("/docs/shared/a.txt", "/docs/shared/deep/b.txt") and out.source_folder_kuri
    docs = json.loads(s.make_store(book).get(s.mnembook.channel_commit_head(ch)))["documents"]
    assert {(d["path"], d["change"]) for d in docs} >= {("/docs/shared/a.txt", "removed"),
                                                        ("/docs/shared/deep/b.txt", "removed"), ("/docs/shared", "added")}
    # exactly ONE registration carries the request — the adopt filed no second one
    assert [r["book_uuid"] for r in s.inventory.list_book_registrations()
            if r.get("origin_request") == REQ] == [out.book_uuid]


def test_a_re_drive_after_a_crash_before_the_vacate_adopts_the_same_book(tmp_path, monkeypatch):
    """The same convergence at the EARLIER crash point — B provisioned, A not yet touched. Here the folder
    is still in A, so the adopt runs the full steps 2-3 against the adopted book: vacate, reference, anchor.
    The point of testing both is that the adopt must not depend on which half of step 2 ran."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)

    first_book = next(r["book_uuid"] for r in s.inventory.list_book_registrations()
                      if r.get("origin_request") == REQ)
    channels_after_first = _channels(s)
    assert "/docs/shared/a.txt" in _a_paths(s, book, ch)          # A really is untouched here

    out = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                       committed_at="tp2", project_id=PROJECT, origin_request=REQ)

    assert out.adopted is True and out.book_uuid == first_book
    assert _channels(s) == channels_after_first
    # the full step 2 ran this time: the leaves left A and the reference took their place
    assert out.promoted_paths == ("/docs/shared/a.txt", "/docs/shared/deep/b.txt")
    paths = _a_paths(s, book, ch)
    assert "/docs/shared/a.txt" not in paths and "/docs/shared" in paths
    assert s.retrieve(out.book_uuid, "deep/b.txt", out.channel_id, key=out.key) == b"beta"


def test_without_a_request_uuid_the_re_drive_mints_a_second_book_and_strands_the_first(tmp_path,
                                                                                      monkeypatch):
    """THE COUNTERFACTUAL — the failure `origin_request` exists to prevent, demonstrated rather than
    asserted about. The identical re-drive with no request key cannot know the first drive happened, so it
    provisions a SECOND book (a second channel, uuid and key, holding a second sealed copy of the subtree)
    and the first is left funded and unreachable: registered to the project with nothing pointing at it.

    This is also what stops the adopt tests above from passing vacuously on a build where the adopt branch
    is dead: without the key the two drives DIVERGE, with it they converge."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT)

    registered_before = {r["book_uuid"] for r in s.inventory.list_book_registrations()}
    channels_before = _channels(s)
    out = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                       committed_at="tp2", project_id=PROJECT)

    assert out.adopted is False
    assert out.book_uuid not in registered_before                 # a SECOND book
    assert _channels(s) > channels_before             # a second channel, funded
    # the first drive's book is still REGISTERED to the project — funded, keyed, holding a copy...
    stranded = registered_before - {out.book_uuid}
    assert stranded
    # ...and nothing in A points at it: the reference names only the second book

    a = s.open_book(book, ch)
    a.refresh()
    assert a.read_record("/docs/shared")["book_uuid"] == out.book_uuid


def test_an_adopt_that_would_strip_leaves_the_adopted_book_never_held_is_refused(tmp_path, monkeypatch):
    """The registration is filed at the TOP of `provision_book`, so it proves a channel exists — never that
    a usable book stands behind it, and never that the book still matches A. A writer who adds to the folder
    BETWEEN drives is the concrete case: vacating A would retire that leaf from A's tree while the adopted
    book has no copy of it, so it would be reachable from neither. Refused, naming the leaves."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)

    # a writer lands a new leaf in the folder while the promotion is half-done
    s.commit(book, "docs/shared/late.txt", b"after the first drive", ch, key=s.key_for(book),
             signer="cust", committed_at="tl")

    with pytest.raises(PromotionDiverged) as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                     committed_at="tp2", project_id=PROJECT, origin_request=REQ)
    assert exc.value.missing == ("/late.txt",)                    # re-pathed, as B would hold it
    assert exc.value.book_uuid and exc.value.channel_id
    # REFUSED BOTH WAYS: no second book minted, and A still holds everything it held
    assert "/docs/shared/late.txt" in _a_paths(s, book, ch)
    assert "/docs/shared/a.txt" in _a_paths(s, book, ch)


def test_an_adopt_with_no_explicit_keyring_entry_is_refused_not_silently_wrong(tmp_path, monkeypatch):
    """The registration is filed BEFORE the mint is persisted, so a crash between them leaves a real,
    seeded book with no explicit keyring entry for it. On a single-key ring (`build_stack`'s default —
    every test stack in this file is one) `key_for` does NOT raise for an unmapped book: it silently
    resolves the shared default, exactly as it is designed to for genuinely single-key deployments. Adopting
    on the strength of that resolved-but-unverified key would vacate A having possibly decrypted B with the
    WRONG key — silently voiding the promotion's whole re-key isolation guarantee, and losing A's only
    readable copy in the process. Must refuse instead of guessing."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)

    first_book = next(r["book_uuid"] for r in s.inventory.list_book_registrations()
                      if r.get("origin_request") == REQ)
    # simulate the crash landing BEFORE the mint's `keyring.set()` was ever persisted: the registration
    # exists (filed first, per provision_book's own ordering) but this stack's ring has no explicit entry
    # for it — reaching into the ring directly because KeyRing exposes no public "forget this book" verb,
    # and that is exactly the point: losing an entry is meant to be an incident, not an operation. "Never persisted"
    # means the saved files too: a key that IS in one of them is found there (the next test).
    s.keyring._keys.pop(first_book, None)
    for path in s.keyring_paths:
        saved = type(s.keyring).load(path)
        saved._keys.pop(first_book, None)
        saved.save(path)
    assert first_book not in s.keyring.book_uuids()

    with pytest.raises(PromotionDiverged) as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                     committed_at="tp2", project_id=PROJECT, origin_request=REQ)
    assert exc.value.book_uuid == first_book
    # REFUSED, not silently adopted: A must still hold everything it held
    assert "/docs/shared/a.txt" in _a_paths(s, book, ch)
    assert "/docs/shared/deep/b.txt" in _a_paths(s, book, ch)


def test_an_adopt_takes_the_key_that_another_process_saved(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    with monkeypatch.context() as mp:
        died = _kill_at(mp, "unfile")
        with pytest.raises(died):
            share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                         committed_at="tp", project_id=PROJECT, origin_request=REQ)
    first_book = next(r["book_uuid"] for r in s.inventory.list_book_registrations()
                      if r.get("origin_request") == REQ)
    key = s.keyring._keys.pop(first_book)                        # this process started before the key was made
    done = share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust",
                        committed_at="tp2", project_id=PROJECT, origin_request=REQ)
    assert done.book_uuid == first_book and s.keyring.key_for(first_book) == key != KEY


# ---- NOTHING LEAVES THE SOURCE BEFORE IT WAS READ BACK FROM THE NEW BOOK -----------------------------

def _share(s, book, ch, at="tp", req=REQ):
    return share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at=at,
                        project_id=PROJECT, origin_request=req)


def _died_at(s, monkeypatch, where):
    """A first drive that died at `where`. Returns `(source channel, source book, new book, new channel)`."""
    ch, book = _source(s, FILES)
    _project(s)
    with monkeypatch.context() as mp:
        died = _kill_at(mp, where)
        with pytest.raises(died):
            _share(s, book, ch)
    reg = next(r for r in s.inventory.list_book_registrations() if r.get("origin_request") == REQ)
    return ch, book, reg["book_uuid"], reg["channel_id"]


def _lose_key(s, book):
    s.keyring._keys.pop(book, None)
    for path in s.keyring_paths:
        saved = type(s.keyring).load(path)
        saved._keys.pop(book, None)
        saved.save(path)


def _on_chain(s, book, ch):
    """`path -> bytes` of a book as the CHAIN holds it, by no local copy."""
    from content.archiver import Archiver
    from content.databook import Databook
    b = Databook(Archiver(s.make_store(book), s.mnembook), channel_id=ch, book_uuid=book, key=s.key_for(book))
    b.load(s.mnembook.channel_custodian_metadata(ch))
    return {p: b.retrieve(p) for p, _k in b.walk() if not p.startswith("/.ytypes/")}


def _untouched(s, book, ch, root, files=None):
    assert s.mnembook.channel_custodian_metadata(ch) == root                          # nothing was saved
    assert _on_chain(s, book, ch) == (files or {"/" + p: d for p, d in FILES})
    assert set(_a_paths(s, book, ch)) >= {"/docs/shared/a.txt", "/docs/shared/deep/b.txt"}      # nor in the local copy


@pytest.mark.parametrize("where", ["unfile", "reference"])
def test_a_key_made_by_hand_for_the_new_book_does_not_empty_the_source(tmp_path, monkeypatch, where):
    """The new book has the files, its key is lost, and a person makes another one. Every path is there and none opens."""
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, where)
    root = s.mnembook.channel_custodian_metadata(ch)
    _lose_key(s, new)
    with pytest.raises(PromotionDiverged) as lost:
        _share(s, book, ch, "t1")
    assert "Do not make a new key" in str(lost.value) and "mint_book_key" not in str(lost.value)
    _untouched(s, book, ch, root)
    s.mint_book_key(new)
    with pytest.raises(PromotionDiverged) as wrong:
        _share(s, book, ch, "t2")
    assert (wrong.value.book_uuid, wrong.value.channel_id) == (new, new_ch) and new in str(wrong.value)
    assert wrong.value.unreadable == ("/a.txt", "/deep/b.txt")
    _untouched(s, book, ch, root)
    # the advice works: a request of its own makes a new book that opens
    out = _share(s, book, ch, "t3", "req-0001-again")
    assert _on_chain(s, out.book_uuid, out.channel_id) == {"/a.txt": b"alpha", "/deep/b.txt": b"beta"}


def test_putting_the_right_key_back_finishes_the_first_promotion(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, "unfile")
    right = s.key_for(new)
    s.keyring._keys[new] = generate_key()
    with pytest.raises(PromotionDiverged):
        _share(s, book, ch, "t1")
    s.keyring._keys[new] = right
    out = _share(s, book, ch, "t2")
    assert (out.book_uuid, out.key) == (new, right) and "/docs/shared/a.txt" not in _on_chain(s, book, ch)


@pytest.mark.parametrize("where", ["unfile", "reference"])
def test_one_file_that_does_not_open_keeps_them_all_in_the_source(tmp_path, monkeypatch, where):
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, where)
    root = s.mnembook.channel_custodian_metadata(ch)
    b = s.open_book(new, new_ch)
    b.refresh()
    gone = b.resolve("/deep/b.txt")
    real = s.make_store

    def make_store(uuid):
        store = real(uuid)
        if uuid == new:
            get = store.get
            store.get = lambda kuri, *a, **kw: (_ for _ in ()).throw(KeyError(kuri)) if kuri == gone else get(kuri, *a, **kw)
        return store
    s.make_store = make_store
    with pytest.raises(PromotionDiverged) as exc:
        _share(s, book, ch, "t1")
    assert (exc.value.unreadable, exc.value.missing, exc.value.different) == (("/deep/b.txt",), (), ())
    s.make_store = real
    _untouched(s, book, ch, root)


def test_a_file_changed_in_the_source_between_two_drives_stays_there(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book, new, _new_ch = _died_at(s, monkeypatch, "unfile")
    s.commit(book, "docs/shared/a.txt", b"alpha, corrected", ch, key=s.key_for(book), signer="cust", committed_at="tl")
    root = s.mnembook.channel_custodian_metadata(ch)
    with pytest.raises(PromotionDiverged) as exc:
        _share(s, book, ch, "t1")
    assert exc.value.different == ("/a.txt",) and new in str(exc.value)
    _untouched(s, book, ch, root, {**{"/" + p: d for p, d in FILES}, "/docs/shared/a.txt": b"alpha, corrected"})


def test_a_file_changed_in_the_new_book_between_two_drives_is_refused_too(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, "unfile")
    root = s.mnembook.channel_custodian_metadata(ch)
    s.commit(new, "a.txt", b"someone else's", new_ch, key=s.key_for(new), signer="cust", committed_at="tl")
    with pytest.raises(PromotionDiverged) as exc:
        _share(s, book, ch, "t1")
    assert exc.value.different == ("/a.txt",)
    _untouched(s, book, ch, root)


@pytest.mark.parametrize("req", [REQ, None])
def test_a_first_drive_reads_back_too(tmp_path, monkeypatch, req):
    """The new book's key is replaced while the first drive runs: the drive itself refuses."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    root = s.mnembook.channel_custodian_metadata(ch)
    real = s.provision_book

    def provision(*a, **kw):
        out = real(*a, **kw)
        s.keyring._keys[out[1]] = generate_key()
        return out
    s.provision_book = provision
    with pytest.raises(PromotionDiverged) as exc:
        _share(s, book, ch, req=req)
    assert exc.value.unreadable == ("/a.txt", "/deep/b.txt")
    _untouched(s, book, ch, root)


def test_a_drive_that_died_with_the_reference_filed_and_not_saved_is_finished(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    with monkeypatch.context() as mp:
        from content.databook import Databook
        real = Databook._anchor_from

        def anchor(self, *a, **kw):
            if self.book_uuid == book:
                raise RuntimeError("died")
            return real(self, *a, **kw)
        mp.setattr(Databook, "_anchor_from", anchor)
        with pytest.raises(RuntimeError, match="died"):
            _share(s, book, ch)
    _untouched(s, book, ch, s.mnembook.channel_custodian_metadata(ch))
    out = _share(s, book, ch, "t1")
    assert out.adopted and "/docs/shared/a.txt" not in _on_chain(s, book, ch)
    assert _on_chain(s, out.book_uuid, out.channel_id) == {"/a.txt": b"alpha", "/deep/b.txt": b"beta"}
    with pytest.raises(AlreadyPromoted):
        _share(s, book, ch, "t2")


def _other_machine(s, tmp_path):
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"), index_db_path=str(tmp_path / "other.db"),
                         inventory_channel_id=1)
    return build_stack(cfg, chain_client=s.mnembook._client, content_key=KEY)


def test_a_local_copy_behind_the_chain_does_not_drop_what_others_saved(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    other = _other_machine(s, tmp_path)
    for path, data in (("docs/shared/new.txt", b"new"), ("elsewhere.txt", b"other")):
        other.commit(book, path, data, ch, key=other.key_for(book), signer="cust", committed_at="to")
    out = _share(s, book, ch)
    assert _on_chain(s, out.book_uuid, out.channel_id)["/new.txt"] == b"new"
    assert _on_chain(s, book, ch).keys() >= {"/elsewhere.txt", "/docs/private.txt", "/readme.md"}


@pytest.mark.parametrize("path", ["/docs/shared/a.txt", "/docs/private.txt"])
def test_a_local_copy_that_lacks_an_anchored_file_is_refused_before_a_book_is_made(tmp_path, path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    root, channels = s.mnembook.channel_custodian_metadata(ch), _channels(s)
    a = s.open_book(book, ch)
    a._ensure_current()
    a.unfile_records([path])                                                  # taken out locally, never saved
    with pytest.raises(LocalCopyDiffers) as exc:
        _share(s, book, ch)
    assert exc.value.paths == (path,) and _channels(s) == channels
    assert s.mnembook.channel_custodian_metadata(ch) == root
    s.open_book(book, ch).base_on_anchored()                                   # what the refusal says to do
    _share(s, book, ch, "t1")
    assert (_on_chain(s, book, ch).get(path) is None) == path.startswith("/docs/shared/")


def _restart(s, tmp_path):
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"), index_db_path=str(tmp_path / "dep-i.db"),
                         inventory_channel_id=1)
    again = build_stack(cfg, chain_client=s.mnembook._client, content_key=KEY, escrow=False, keyring_paths=s.keyring_paths)
    again.refresh_keyring()
    return again


@pytest.mark.parametrize("by_hand", [False, True])
def test_the_key_that_opens_the_new_book_must_be_the_saved_one(tmp_path, monkeypatch, by_hand):
    """This process still has the right key, and the saved keyring lost it, or got another one from a second process."""
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, "unfile")
    root, right = s.mnembook.channel_custodian_metadata(ch), s.key_for(new)
    for path in s.keyring_paths:
        saved = type(s.keyring).load(path)
        saved._keys.pop(new)
        saved.save(path)
    if by_hand:
        _restart(s, tmp_path).mint_book_key(new)
        with pytest.raises(PromotionDiverged, match="different key"):
            _share(s, book, ch, "t1")
        _untouched(s, book, ch, root)
        assert s.key_for(new) == right                                         # it may be the last copy: kept
    else:
        _share(s, book, ch, "t1")
        assert _on_chain(_restart(s, tmp_path), new, new_ch) == {"/a.txt": b"alpha", "/deep/b.txt": b"beta"}


@pytest.mark.parametrize("path", ["elsewhere.txt", "readme.md", "docs/shared/a.txt", "docs/shared/new.txt"])
def test_what_others_saved_while_a_drive_died_stays_and_the_repeat_goes_on(tmp_path, monkeypatch, path):
    s = _stack(tmp_path)
    ch, book, _new, _new_ch = _died_at(s, monkeypatch, "reference")
    other = _other_machine(s, tmp_path)
    other.commit(book, path, b"theirs", ch, key=other.key_for(book), signer="cust", committed_at="to")
    root = s.mnembook.channel_custodian_metadata(ch)
    s = _restart(s, tmp_path)
    if path.startswith("docs/shared"):                                         # the new book has no such file
        with pytest.raises(PromotionDiverged):
            _share(s, book, ch, "t1")
        assert s.mnembook.channel_custodian_metadata(ch) == root
    else:
        assert _share(s, book, ch, "t1").adopted
    assert _on_chain(s, book, ch)["/" + path] == b"theirs"


def test_a_drive_that_lost_the_race_to_another_writer_can_be_repeated(tmp_path, monkeypatch):
    from content.databook import Databook
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    other, real = _other_machine(s, tmp_path), Databook._anchor_from

    def anchor(self, *a, **kw):
        if self.book_uuid == book:
            other.commit(book, "elsewhere.txt", b"x", ch, key=other.key_for(book), signer="cust", committed_at="to")
        return real(self, *a, **kw)
    with monkeypatch.context() as mp:
        mp.setattr(Databook, "_anchor_from", anchor)
        with pytest.raises(Exception, match="Mismatch"):
            _share(s, book, ch)
    assert _share(s, book, ch, "t1").adopted
    assert _on_chain(s, book, ch).keys() >= {"/elsewhere.txt", "/readme.md"}


@pytest.mark.parametrize("where", ["unfile", "reference"])
def test_a_folder_that_was_never_saved_is_still_finished(tmp_path, monkeypatch, where):
    s = _stack(tmp_path)
    ch, book = _source(s, [("readme.md", b"top")])
    _project(s)
    s.open_book(book, ch).file_leaf("/docs/shared/local.txt", b"unsaved", signer="cust")
    with monkeypatch.context() as mp:
        died = _kill_at(mp, where)
        with pytest.raises(died):
            _share(s, book, ch)
    out = _share(s, book, ch, "t1")
    assert out.adopted and _on_chain(s, out.book_uuid, out.channel_id) == {"/local.txt": b"unsaved"}


def _grafted(s, files, graft, of):
    ch, book = _source(s, files)
    _project(s)
    a = s.open_book(book, ch)
    a._ensure_current()
    folder = a.resolve(of)
    a.unfile_records([p for p in a.leaf_map() if p.startswith(of + "/")])
    a._tree.apply_mounts(add=[(graft, folder)])
    a.anchor(signer="cust", committed_at="tm")
    return ch, book


def test_a_linked_folder_elsewhere_does_not_stop_a_share(tmp_path):
    s = _stack(tmp_path)
    ch, book = _grafted(s, FILES + [("lib/x.txt", b"x")], "/linked", "/lib")
    _share(s, book, ch)
    a = s.open_book(book, ch)
    a._ensure_current()
    assert list(a._tree.mounts) == ["/linked"]


def test_a_folder_that_holds_a_linked_one_is_refused_before_a_book_is_made(tmp_path):
    s = _stack(tmp_path)
    ch, book = _grafted(s, FILES + [("lib/x.txt", b"x")], "/docs/shared/linked", "/lib")
    root, channels = s.mnembook.channel_custodian_metadata(ch), _channels(s)
    with pytest.raises(ValueError, match="linked in from elsewhere"):
        _share(s, book, ch)
    assert (s.mnembook.channel_custodian_metadata(ch), _channels(s)) == (root, channels)


def test_a_new_book_whose_list_of_files_does_not_open_is_named(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book, new, new_ch = _died_at(s, monkeypatch, "unfile")
    root, gone, real = s.mnembook.channel_custodian_metadata(ch), s.mnembook.channel_custodian_metadata(new_ch), s.make_store

    def make_store(uuid):
        store = real(uuid)
        if uuid == new:
            get = store.get
            store.get = lambda kuri, *a, **kw: (_ for _ in ()).throw(KeyError(kuri)) if kuri == gone else get(kuri, *a, **kw)
        return store
    s.make_store = make_store
    with pytest.raises(PromotionDiverged) as exc:
        _share(s, book, ch, "t1")
    assert new in str(exc.value) and "Ask again first" in str(exc.value) and len(exc.value.unreadable) == 2
    s.make_store = real
    _untouched(s, book, ch, root)


@pytest.mark.parametrize("where", ["unfile", "reference", "anchor"])
def test_a_dead_drive_leaves_nothing_for_a_later_save_to_publish(tmp_path, monkeypatch, where):
    from content.databook import Databook
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    local, real = s.repository.root_kuri(book), Databook._anchor_from

    def anchor(self, *a, **kw):
        if self.book_uuid == book:
            raise RuntimeError("died")
        return real(self, *a, **kw)
    with monkeypatch.context() as mp:
        died = RuntimeError if where == "anchor" else _kill_at(mp, where)
        if where == "anchor":
            mp.setattr(Databook, "_anchor_from", anchor)
        with pytest.raises(died):
            _share(s, book, ch)
    assert s.repository.root_kuri(book) == local                               # this machine's copy, to the byte
    s.commit(book, "note.txt", b"n", ch, key=s.key_for(book), signer="cust", committed_at="tn")
    assert _on_chain(s, book, ch) == {**{"/" + p: d for p, d in FILES}, "/note.txt": b"n"}


def test_after_a_share_this_machines_copy_is_the_saved_one(tmp_path):
    s = _stack(tmp_path)
    ch, book, _out = _promote(s, tmp_path)
    assert s.repository.root_kuri(book) == s.mnembook.channel_custodian_metadata(ch)


def test_what_this_copy_added_and_never_saved_is_named_in_the_commit(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    s.open_book(book, ch).file_leaf("/unsaved.txt", b"u", signer="cust")
    _share(s, book, ch)
    assert _on_chain(s, book, ch)["/unsaved.txt"] == b"u"
    docs = json.loads(s.make_store(book).get(s.mnembook.channel_commit_head(ch)))["documents"]
    assert ("/unsaved.txt", "added") in {(d["path"], d["change"]) for d in docs}


def test_what_others_took_out_while_a_drive_died_stays_out(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book, _new, _new_ch = _died_at(s, monkeypatch, "reference")
    a = _other_machine(s, tmp_path).open_book(book, ch)
    a._ensure_current()
    a.unfile_records(["/docs/private.txt", "/docs/shared/deep/b.txt"])
    a.anchor(signer="cust", committed_at="to")
    assert _share(s, book, ch, "t1").adopted
    assert _on_chain(s, book, ch).keys() == {"/docs/shared", "/readme.md"}


def test_a_share_that_somebody_undid_on_purpose_is_not_done_again(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    _share(s, book, ch)
    a = s.open_book(book, ch)
    a._ensure_current()
    a.unfile_records(["/docs/shared"])
    a.anchor(signer="cust", committed_at="tu")
    root = s.mnembook.channel_custodian_metadata(ch)
    with pytest.raises(ValueError, match="no folder at"):
        _share(s, book, ch, "t1")
    assert s.repository.root_kuri(book) == s.mnembook.channel_custodian_metadata(ch) == root


def test_a_public_share_that_died_at_its_save_can_be_repeated(tmp_path, monkeypatch):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)

    def share(at):
        return share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at=at,
                            project_id=PROJECT, origin_request=REQ, acl_kind="public")
    with monkeypatch.context() as mp:
        died = _kill_at(mp, "reference")
        with pytest.raises(died):
            share("tp")
    assert share("t1").adopted


def test_queued_saves_are_sent_first_as_the_refusal_says(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    s.commit(book, "docs/private.txt", b"queued", ch, key=s.key_for(book), signer="cust", committed_at="tq", async_chain=True)
    with pytest.raises(LocalCopyDiffers, match="send them first .`drain_chain_writes`"):
        _share(s, book, ch)
    s.drain_chain_writes(ch, signer="cust")
    _share(s, book, ch, "t1")
    assert _on_chain(s, book, ch)["/docs/private.txt"] == b"queued"


@pytest.mark.parametrize("by", ["databook", "stack", "read"])
def test_a_share_the_custodian_reverted_stays_reverted(tmp_path, by):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    before, commit = s.mnembook.channel_custodian_metadata(ch), s.mnembook.channel_commit_head(ch)
    _share(s, book, ch)
    s.mnembook.request_commit_lock(ch, signer="cust")
    s.mnembook.update_custodian_metadata(ch, from_kuri=s.mnembook.channel_custodian_metadata(ch), to_kuri=before,
                                         commit_kuri=commit, signer="cust", release_lock=True)
    if by == "databook":
        a = s.open_book(book, ch)
        a._ensure_current()
        a.file_leaf("/note.txt", b"n", signer="cust")
        a.anchor(signer="cust", committed_at="tn")
    elif by == "stack":
        s.commit(book, "note.txt", b"n", ch, key=s.key_for(book), signer="cust", committed_at="tn")
    else:
        assert "/docs/shared/a.txt" in {p for p, _k in s._book(book, ch).walk()}
    assert {"/docs/shared/a.txt", "/docs/shared/deep/b.txt"} <= _on_chain(s, book, ch).keys()


@pytest.mark.parametrize("local_copy_fails", [False, True])
def test_the_index_and_its_mirror_learn_of_the_share(tmp_path, monkeypatch, local_copy_fails):
    from content.databook import Databook
    from index.repository import InMemoryRepository
    base, mirror = _stack(tmp_path), InMemoryRepository()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"), index_db_path=str(tmp_path / "dep-i.db"),
                         inventory_channel_id=1)
    s = build_stack(cfg, chain_client=base.mnembook._client, content_key=KEY, escrow=False,
                    keyring_paths=base.keyring_paths, index_pusher=mirror)
    ch, book = _source(s, FILES)
    _project(s)
    before, real = s.mnembook.channel_custodian_metadata(ch), Databook.load

    def load(self, root, *a, **kw):
        if self.book_uuid == book and root == s.mnembook.channel_custodian_metadata(ch) != before:
            raise OSError("disk")
        return real(self, root, *a, **kw)
    if local_copy_fails:
        monkeypatch.setattr(Databook, "load", load)
    _share(s, book, ch)
    assert mirror.root_kuri(book) == s.mnembook.channel_custodian_metadata(ch)
    assert "/docs/shared" in mirror.paths(book) and "/docs/shared/a.txt" not in mirror.paths(book)
    rows = sqlite3.connect(str(tmp_path / "dep-i.db")).execute(
        "SELECT changed_commit FROM paths WHERE book_uuid = ? AND path = '/docs/shared'", (book,)).fetchall()
    assert rows == [(s.mnembook.channel_commit_head(ch),)]


def test_an_open_session_does_not_bring_back_what_the_share_carried_and_was_then_deleted(tmp_path):
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    mine = s.open_book(book, ch)
    mine._ensure_current()
    mine.file_leaf("/draft.txt", b"d", signer="cust")
    _share(s, book, ch)
    a = _other_machine(s, tmp_path).open_book(book, ch)
    a._ensure_current()
    a.unfile_records(["/draft.txt"])
    a.anchor(signer="cust", committed_at="td")
    mine.anchor(signer="cust", committed_at="te")
    assert "/draft.txt" not in _on_chain(s, book, ch)


@pytest.mark.parametrize("home", ["one of two files", "the hosted secret", "the hosted secret refuses"])
def test_a_key_missing_from_one_saved_home_is_saved_there_before_the_folder_is_emptied(tmp_path, monkeypatch, home):
    s = _stack(tmp_path)
    ch, book, new, _new_ch = _died_at(s, monkeypatch, "unfile")
    root, saved = s.mnembook.channel_custodian_metadata(ch), []
    if home == "one of two files":
        ring = type(s.keyring).load(s.keyring_paths[0])
        second = str(tmp_path / "second-keyring.json")
        ring.save(second)
        s.keyring_paths = (*s.keyring_paths, second)
        ring._keys.pop(new)
        ring.save(s.keyring_paths[0])
        _share(s, book, ch, "t1")
        assert all(new in type(s.keyring).load(p).book_uuids() for p in s.keyring_paths)
        return

    def saver(uuid):
        if "refuses" in home:
            raise OSError("no access")
        saved.append(uuid)
    s.keyring_saver = saver
    if "refuses" in home:
        with pytest.raises(PromotionDiverged, match="could not be saved"):
            _share(s, book, ch, "t1")
        _untouched(s, book, ch, root)
    else:
        _share(s, book, ch, "t1")
        assert saved == [new]


def test_a_request_uuid_reused_for_a_different_folder_is_refused_not_adopted(tmp_path):
    """A request uuid is just a string, and the adopt cannot be "whatever book this uuid touched". The
    registration's `purpose` records WHICH folder of WHICH book was promoted (`promotion_purpose`), and the
    adopt requires it to match — otherwise re-using a uuid for a second folder would file a reference at
    `/y` pointing at the book grown from `/x`, whose content has nothing to do with it."""
    s = _stack(tmp_path)
    ch, book = _source(s, [("x/one.txt", b"1"), ("y/two.txt", b"2")])
    _project(s)
    first = share_folder(s, book, ch, "x", configurator="cust", signer="cust", committed_at="t8",
                         project_id=PROJECT, origin_request=REQ)

    with pytest.raises(PromotionDiverged, match="path='/x'") as exc:
        share_folder(s, book, ch, "y", configurator="cust", signer="cust", committed_at="t9",
                     project_id=PROJECT, origin_request=REQ)
    assert exc.value.book_uuid == first.book_uuid
    assert "/y/two.txt" in _a_paths(s, book, ch)                  # /y untouched


def test_a_registration_from_some_other_flow_is_not_adopted_as_a_promotion(tmp_path):
    """`origin_request` is shared vocabulary — `custodian_toolbox…create_book` stamps it too. A book made
    by that flow was never seeded from a folder, so adopting it would attach a reference to unrelated
    content. Unparseable provenance ⇒ refuse, rather than treat the uuid match as sufficient."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    _project(s)
    # a book registered under the same project + request by a NON-promotion flow
    other_ch, other_book = s.create_book("cust", signer="cust")
    s.register_book(other_book, other_ch, PROJECT, signer="cust", committed_at="t5",
                    purpose="a plain project book", origin_request=REQ)

    with pytest.raises(PromotionDiverged, match="no promotion provenance") as exc:
        share_folder(s, book, ch, "docs/shared", configurator="cust", signer="cust", committed_at="tp",
                     project_id=PROJECT, origin_request=REQ)
    assert exc.value.book_uuid == other_book
    assert "/docs/shared/a.txt" in _a_paths(s, book, ch)          # nothing vacated


def test_an_unrelated_request_uuid_does_not_resolve_and_provisions_normally(tmp_path):
    """The lookup must MISS cleanly: an `origin_request` nothing has fulfilled provisions as usual (and a
    pre-#411 registration carries no `origin_request` at all, so it can never be adopted by accident)."""
    s = _stack(tmp_path)
    _ch, _book, first = _promote(s, tmp_path, folder="docs/shared", origin_request=REQ)
    ch2, book2 = _source(s, [("z/three.txt", b"3")])
    out = share_folder(s, book2, ch2, "z", configurator="cust", signer="cust", committed_at="t9",
                       project_id=PROJECT, origin_request="req-unrelated")
    assert out.adopted is False and out.book_uuid != first.book_uuid


def test_provision_book_refuses_a_request_uuid_it_could_not_stamp(tmp_path):
    """The stamp is a field ON the `book_registration`, so an UNregistered book cannot carry it. Silently
    dropping it would be the worst outcome: the caller believes the drive is deduped, and the re-drive that
    finds nothing to adopt mints the second book anyway. Loud instead."""
    s = _stack(tmp_path)
    ch, book = _source(s, FILES)
    with pytest.raises(ValueError, match="origin_request needs app_id"):
        s.provision_book("cust", signer="cust", committed_at="t7", source_book_uuid=book,
                         source_channel_id=ch, source_path="docs/shared", origin_request=REQ)


def test_parse_promotion_purpose_reads_back_what_promotion_purpose_wrote():
    """The adopt's folder/source gate rests on this round trip, so the two halves are pinned against each
    other rather than against a hand-written string."""
    got = parse_promotion_purpose(promotion_purpose("bk", 7, "/docs/shared", "blake3://rrr", "blake3://ccc"))
    assert got == {"source_book_uuid": "bk", "source_channel_id": 7, "folder_path": "/docs/shared",
                   "source_root_kuri": "blake3://rrr", "source_commit_kuri": "blake3://ccc"}
    # a path with SPACES survives (folder labels are user text; a naive split on whitespace would not)
    assert parse_promotion_purpose(
        promotion_purpose("bk", 1, "/my docs/shared stuff", "blake3://r", None)) == {
            "source_book_uuid": "bk", "source_channel_id": 1, "folder_path": "/my docs/shared stuff",
            "source_root_kuri": "blake3://r", "source_commit_kuri": None}
    # anything that is not a promotion purpose is None, never a half-parsed dict
    assert parse_promotion_purpose("a plain project book") is None
    assert parse_promotion_purpose("") is None
    assert parse_promotion_purpose("share_folder src=bk path=/x") is None

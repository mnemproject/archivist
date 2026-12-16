"""K1: content-key distribution via a per-book key-grant yObj. Each listener gets the content key wrapped
to their key; only they can unwrap it; the key is bound to the book."""
import json

import pytest

from content.keygrants import add_grant, empty_grants, grant_for, unwrap_content_key
from content.keywrap import KeyUnwrapError, generate_recipient_keypair
from content.crypto import generate_key
from content.store import ContentStore, LocalDirBackend, blake3_kuri
from content.tree import canonical_json


def test_listener_unwraps_the_content_key_from_their_grant():
    content_key = generate_key()
    priv, pub = generate_recipient_keypair()
    grants = add_grant(empty_grants("BK"), content_key, pub)
    assert grant_for(grants, pub) is not None
    assert unwrap_content_key(grants, priv, pub) == content_key       # recovers the exact content key


def test_multiple_recipients_each_recover_the_same_content_key():
    content_key = generate_key()
    (a_priv, a_pub), (b_priv, b_pub) = generate_recipient_keypair(), generate_recipient_keypair()
    grants = add_grant(add_grant(empty_grants("BK"), content_key, a_pub), content_key, b_pub)
    assert unwrap_content_key(grants, a_priv, a_pub) == content_key
    assert unwrap_content_key(grants, b_priv, b_pub) == content_key


def test_a_recipient_without_a_grant_is_denied():
    content_key = generate_key()
    _, granted_pub = generate_recipient_keypair()
    stranger_priv, stranger_pub = generate_recipient_keypair()
    grants = add_grant(empty_grants("BK"), content_key, granted_pub)
    with pytest.raises(KeyUnwrapError):
        unwrap_content_key(grants, stranger_priv, stranger_pub)       # no entry for the stranger


def test_wrong_private_key_cannot_unwrap():
    content_key = generate_key()
    _, pub = generate_recipient_keypair()
    other_priv, _ = generate_recipient_keypair()
    grants = add_grant(empty_grants("BK"), content_key, pub)
    with pytest.raises(KeyUnwrapError):
        unwrap_content_key(grants, other_priv, pub)                   # right entry, wrong key


def test_a_grant_is_bound_to_its_book():
    content_key = generate_key()
    priv, pub = generate_recipient_keypair()
    grants = add_grant(empty_grants("BookA"), content_key, pub)
    forged = {**grants, "book_uuid": "BookB"}                          # same wrapped bytes, claim another book
    with pytest.raises(KeyUnwrapError):
        unwrap_content_key(forged, priv, pub)                          # context mismatch → AEAD fails


def test_validate_grants_surfaces_the_type_def_leaf_for_pending_tracking(tmp_path):
    """F2 regression (REAL tree): `validate_grants` must RETURN the book-local type-def leaf's `_pending`
    record on the FIRST call. `_ensure_type` → `define_local_type` does a real `tree.file(.../keygrants.ytype)`;
    if that write is not surfaced, the delivery caller can't append it to `_pending`, so the anchor commit's
    `documents`/`leaf_kuris` would OMIT the type-definition leaf (an audit-completeness gap). The returned
    kuri must name a leaf ACTUALLY filed in the tree. A second call returns None — nothing new to track."""
    from content.archiver import Archiver
    from content.book_local_types import local_type_path
    from content.keygrants import validate_grants
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook

    class _FakeMnembook:
        def add_arikuri(self, *a, **k):
            pass

    tree = TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()), channel_id=7)
    key = generate_key()
    _, pub = generate_recipient_keypair()
    grants = add_grant(empty_grants("11111111-2222-4333-8444-555555555555"), generate_key(), pub)

    rec = validate_grants(tree, grants, key=key, signer="s")
    assert rec is not None
    assert rec["path"] == "/.ytypes/keygrants.ytype" and rec["change"] == "added"
    # the returned kuri names a leaf ACTUALLY filed in the tree (so it can ride the anchor's leaf_kuris)
    assert rec["kuri"] == tree.resolve(local_type_path("keygrants"))
    assert grants["ytype_version"] == "1.2.0"                 # the gate still stamps the grants yObj (B10 bump)

    grants2 = add_grant(grants, generate_key(), pub)          # type already registered
    assert validate_grants(tree, grants2, key=key, signer="s") is None


def _upgrade_tree(tmp_path):
    from content.archiver import Archiver
    from content.store import ContentStore, LocalDirBackend
    from content.treebook import TreeBook

    class _FakeMnembook:
        def add_arikuri(self, *a, **k):
            pass

    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()), channel_id=7)


def test_keygrants_type_upgrades_from_the_pre_B10_1_0_0_book(tmp_path):
    """#411 F1, THIRD instance, now LANDED: `keygrants._ensure_type` was if-absent-only, so an operator book
    provisioned by a pre-B10 build (holding the 1.0.0 `keygrants` type, no `purpose`) would REJECT the first
    grants leaf carrying `purpose`. B10 added `purpose` at $version 1.1.0; this pins that a book STUCK at
    1.0.0 is UPGRADED in place (not skipped), and — the load-bearing half — that the upgrade is exactly what
    makes a `purpose`-carrying leaf fileable. Expectations are hard-coded, not read from the code under test,
    so a silent revert of the bump is caught. Proven over a REAL tree, simulating a pre-B10 book."""
    import copy

    from content.book_local_types import book_local_resolver, read_local_type
    from content.keygrants import KEYGRANTS_TYPE_DOC, _ensure_type
    from content.schema import validate_yobj

    # a genuine pre-B10 book: the 1.0.0 type doc with NO `purpose` property (hand-built, not derived).
    old_doc = copy.deepcopy(KEYGRANTS_TYPE_DOC)
    old_doc["$version"] = "1.0.0"
    old_doc["schema"]["properties"].pop("purpose", None)

    key = generate_key()
    tree = _upgrade_tree(tmp_path)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("content.keygrants.KEYGRANTS_TYPE_DOC", old_doc)
        assert _ensure_type(tree, key=key, signer="s")["change"] == "added"   # book stuck at 1.0.0
    assert read_local_type(tree, "keygrants", key=key)["$version"] == "1.0.0"

    # a grants leaf carrying `purpose` does NOT validate against the pre-B10 1.0.0 copy (strict:
    # additionalProperties) — this is the bug the bump fixes, pinned here so the fix can't rot.
    leaf = add_grant(empty_grants("11111111-2222-4333-8444-555555555555"), generate_key(),
                     generate_recipient_keypair()[1])
    assert leaf["purpose"] == "content-key"
    with pytest.raises(ValueError):
        validate_yobj(copy.deepcopy(leaf), strict=True, require_schema=True,
                      load=book_local_resolver(tree, key=key))

    # the REAL (1.1.0) doc coming through UPGRADES the book — register-or-upgrade, not if-absent-only.
    rec = _ensure_type(tree, key=key, signer="s")
    assert rec is not None and rec["change"] == "modified"                    # UPGRADED, not skipped
    assert _ensure_type(tree, key=key, signer="s") is None                    # current now → no-op
    doc = read_local_type(tree, "keygrants", key=key)
    assert doc["$version"] == "1.2.0" and "purpose" in doc["schema"]["properties"]

    # ...and the SAME purpose-carrying leaf now validates against the upgraded copy.
    validate_yobj(copy.deepcopy(leaf), strict=True, require_schema=True,
                  load=book_local_resolver(tree, key=key))


def test_keygrants_type_ahead_book_is_not_downgraded(tmp_path):
    """A book AHEAD of this build (a hypothetical 1.3.0) is left ALONE — never downgraded, never refused."""
    import copy

    from content.book_local_types import read_local_type
    from content.keygrants import KEYGRANTS_TYPE_DOC, _ensure_type

    ahead = copy.deepcopy(KEYGRANTS_TYPE_DOC)
    ahead["$version"] = "1.3.0"
    key = generate_key()
    tree = _upgrade_tree(tmp_path)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("content.keygrants.KEYGRANTS_TYPE_DOC", ahead)
        assert _ensure_type(tree, key=key, signer="s")["change"] == "added"
    assert _ensure_type(tree, key=key, signer="s") is None                    # ours (1.2.0) < theirs → no-op
    assert read_local_type(tree, "keygrants", key=key)["$version"] == "1.3.0"


# ---- B10: purpose (one vocabulary) + role-partitioned, project-grouped layout ----------------------

def test_type_doc_declares_purpose_at_the_bumped_version():
    """Hard-coded expectations (never read from the code under test): the type doc is at $version 1.2.0 (1.1.0 added `purpose`, 1.2.0 added `schemes`) and
    declares the OPTIONAL `purpose` property. Declaring it is what lets strict validation accept it; the
    bump is what upgrades an existing book (see the upgrade test)."""
    from content.keygrants import KEYGRANTS_TYPE_DOC
    assert KEYGRANTS_TYPE_DOC["$version"] == "1.2.0"
    assert KEYGRANTS_TYPE_DOC["schema"]["properties"]["schemes"] == {"type": "object"}
    assert "schemes" not in KEYGRANTS_TYPE_DOC["schema"]["required"]
    assert KEYGRANTS_TYPE_DOC["schema"]["properties"]["purpose"] == {"type": "string"}
    assert "purpose" not in KEYGRANTS_TYPE_DOC["schema"]["required"]   # optional → additive, safe upgrade


def test_purpose_is_the_same_vocabulary_as_the_vault_content_key_purpose():
    """`purpose` is ONE vocabulary shared with `content.vault` (vault.py:75) — a grants leaf's purpose is
    the SAME word the vault stamps when it deposits that book's content key. Pinned two ways: the literal is
    hard-coded, AND the exact string threads through `vault.vault_path` to name a `…-content-key.hex` file,
    so the two homes never drift into synonyms."""
    from content.keygrants import CONTENT_KEY_PURPOSE
    from content.vault import vault_path
    assert CONTENT_KEY_PURPOSE == "content-key"
    p = vault_path(who="custodian", deployment="dep", purpose=CONTENT_KEY_PURPOSE,
                   book_uuid="d76585ea-0000-4000-8000-000000000000", ext="hex")
    assert p.endswith("-content-key.hex")


def test_envelope_functions_carry_and_preserve_purpose():
    from content.keygrants import CONTENT_KEY_PURPOSE, add_grant, empty_grants
    _, pub = generate_recipient_keypair()
    assert empty_grants("BK")["purpose"] == CONTENT_KEY_PURPOSE
    assert empty_grants("BK", purpose="runtime-key")["purpose"] == "runtime-key"
    # add_grant PRESERVES a non-default purpose rather than resetting it to the default.
    extended = add_grant(empty_grants("BK", purpose="runtime-key"), generate_key(), pub)
    assert extended["purpose"] == "runtime-key" and pub.hex() in extended["grants"]


def test_grouped_leaf_path_and_flat_fallback_shapes():
    from content.keygrants import (flat_keyring_leaf_path, keyring_group_dir, keyring_leaf_path)
    proj = "d76585ea-1111-4000-8000-000000000000"
    book = "b0000000-2222-4000-8000-000000000000"
    # /keyring/<role>/<aa>/<bb>/<project_uuid>/<book_uuid>.yobj — aa/bb are project_uuid[:2]/[2:4].
    assert keyring_leaf_path("writer", proj, book) == f"/keyring/writer/d7/65/{proj}/{book}.yobj"
    assert keyring_group_dir("reader", proj) == f"/keyring/reader/d7/65/{proj}"
    assert flat_keyring_leaf_path(book) == f"/keyring/{book}.yobj"


def test_keyring_book_of_reads_the_stem_not_the_role_segment():
    """`keyring_book_of` matches a leaf to its book by the LEAF STEM, never the `<role>` path segment — role
    is cleartext and carries no authority, so identity must not be read off it (a writer could otherwise file
    a twin under a higher-role folder and have it adopted)."""
    from content.keygrants import flat_keyring_leaf_path, keyring_book_of, keyring_leaf_path
    book = "b0000000-2222-4000-8000-000000000000"
    proj = "d76585ea-1111-4000-8000-000000000000"
    assert keyring_book_of(keyring_leaf_path("writer", proj, book)) == book
    assert keyring_book_of(keyring_leaf_path("reader", proj, book)) == book   # role differs, book is the same
    assert keyring_book_of(flat_keyring_leaf_path(book)) == book


def test_no_keyring_leaf_can_shadow_another_every_candidate_is_selected():
    """THE #407 acceptance criterion, applied correctly: selection returns EVERY leaf for the book, so no
    leaf can shadow another — not a flat twin over a grouped one, not the reverse, and not one grouped role
    over another. Any rule that PICKS one candidate (by layout OR by sort order) hides the other's grants,
    which for a rotated recipient key is a delivered-but-unreadable key (F1/F2).

    THE FIXTURE IS BUILT SO THE FLAT TWIN SORTS **LAST**. With lowercase role words and hex book uuids a
    flat leaf can never sort after `reader/`/`writer/` (`[0-9a-f]` < `r`), so a last-wins path-sorted dict
    comprehension would pass unnoticed — the very mutant #407 is about. Role `Admin` ('A' = 0x41 sorts
    after the digits and before lowercase hex) puts the flat `/keyring/b0…` leaf genuinely last, so BOTH
    the first-wins and the last-wins mutants lose a candidate here and fail."""
    from content.keygrants import flat_keyring_leaf_path, keyring_leaf_path, select_grants_paths
    book = "b0000000-2222-4000-8000-000000000000"
    proj = "d76585ea-1111-4000-8000-000000000000"
    grouped = keyring_leaf_path("Admin", proj, book)
    flat = flat_keyring_leaf_path(book)
    assert sorted([flat, grouped])[-1] == flat, "fixture must make the FLAT twin sort last"

    for order in ([flat, grouped], [grouped, flat]):                  # order-independent
        assert select_grants_paths(order, book) == [flat, grouped]    # both, flat first (merge order)
    # only a flat leaf present → still resolved (legacy fallback); an unrelated book → nothing.
    assert select_grants_paths([flat], book) == [flat]
    assert select_grants_paths([flat, grouped], "other-book") == []


def test_a_read_grant_then_a_write_grant_does_not_lose_the_write_grant():
    """F2: `role` is recomputed from mutable chain state on EVERY delivery, and `execute.py` supports
    `grant_read` (role `reader`) followed later by `grant_write` (role `writer`) for the same recipient and
    book — so two GROUPED leaves for one book is normal, not pathological. Both must count.

    The previous `sorted(grouped)[0]` tie-break made `reader/` win ('reader' < 'writer'), stranding the
    write grant behind the stale leaf AND using that stale leaf as the extend base. Pinned here as the
    behaviour that MUST hold: both leaves are selected and their grants MERGE, so the later grant survives.
    Role is still not authority — the merge is symmetric, so swapping which role holds which grant changes
    nothing."""
    from content.keygrants import (add_grant, empty_grants, keyring_leaf_path, merge_grants,
                                   select_grants_paths, unwrap_content_key)
    book = "b0000000-2222-4000-8000-000000000000"
    proj = "d76585ea-1111-4000-8000-000000000000"
    reader, writer = keyring_leaf_path("reader", proj, book), keyring_leaf_path("writer", proj, book)
    assert select_grants_paths([writer, reader], book) == [reader, writer]   # BOTH, deterministically

    content_key = generate_key()
    (old_priv, old_pub), (new_priv, new_pub) = generate_recipient_keypair(), generate_recipient_keypair()
    reader_leaf = add_grant(empty_grants(book), content_key, old_pub)        # delivery 1, role reader
    writer_leaf = add_grant(empty_grants(book), content_key, new_pub)        # delivery 2 after a rotation
    merged = merge_grants([reader_leaf, writer_leaf], book)
    # the ROTATED recipient recovers the key — the assertion the old `[0]` pick failed — and so does the old
    # one. Neither leaf out-ranks the other; the roles could be swapped with the same result.
    assert unwrap_content_key(merged, new_priv, new_pub) == content_key
    assert unwrap_content_key(merged, old_priv, old_pub) == content_key
    assert merge_grants([writer_leaf, reader_leaf], book)["grants"] == merged["grants"]


def test_an_arbitrary_unknown_role_string_round_trips_no_role_whitelist():
    """THE AUTHORITY PIN WITH TEETH. "Nothing derives authority from the role segment" must fail when code
    READS the role and acts on it — not merely when the leaf stem is misread. An UNKNOWN role string must
    build a leaf, be recognised as grouped, and be selected exactly like `reader`/`writer`, which is what a
    role whitelist (`segs[1] in ("reader","writer","admin")`) cannot do: under a whitelist the unknown role's
    leaf silently degrades to "not grouped" and its grants stop being found."""
    from content.keygrants import (is_grouped_keyring_path, keyring_book_of, keyring_leaf_path,
                                   select_grants_paths)
    book = "b0000000-2222-4000-8000-000000000000"
    proj = "d76585ea-1111-4000-8000-000000000000"
    for role in ("zz-unknown-role", "reader", "writer", "Admin", "custodian-delegate", "x"):
        leaf = keyring_leaf_path(role, proj, book)
        assert is_grouped_keyring_path(leaf), f"role {role!r} must not need to be a known word"
        assert keyring_book_of(leaf) == book
        assert select_grants_paths([leaf], book) == [leaf]


def test_keyring_paths_reject_a_component_that_escapes_the_subtree():
    """`role` comes from a best-effort chain lookup and `project_uuid`/`book_uuid` from the custody ledger —
    externally influenced values interpolated into a path. A `/` or `..` must fail LOUDLY, not write a grant
    outside `/keyring`."""
    from content.keygrants import flat_keyring_leaf_path, keyring_group_dir, keyring_leaf_path
    proj = "d76585ea-1111-4000-8000-000000000000"
    book = "b0000000-2222-4000-8000-000000000000"
    for bad in ("..", "../../etc", "a/b", "", None, ".hidden", " writer", "back\\slash"):
        with pytest.raises(ValueError):
            keyring_leaf_path(bad, proj, book)
        with pytest.raises(ValueError):
            keyring_group_dir("writer", bad)
        with pytest.raises(ValueError):
            keyring_leaf_path("writer", proj, bad)
        with pytest.raises(ValueError):
            flat_keyring_leaf_path(bad)


def test_merge_grants_skips_other_books_and_reports_nothing_on_file():
    """A merge only ever unions grants for the NAMED book: a leaf for another book is skipped (its entries
    are sealed under a different keywrap context, so adopting them would produce entries that cannot
    unwrap), as is non-dict junk. Nothing merged → None, so a caller still tells "no grant on file" from
    "an empty grant"."""
    from content.keygrants import CONTENT_KEY_PURPOSE, add_grant, empty_grants, merge_grants
    book, other = "b0000000-2222-4000-8000-000000000000", "c0000000-2222-4000-8000-000000000000"
    _, pub = generate_recipient_keypair()
    mine = add_grant(empty_grants(book), generate_key(), pub)
    theirs = add_grant(empty_grants(other), generate_key(), generate_recipient_keypair()[1])
    merged = merge_grants([theirs, mine, "not-a-leaf", None, {"book_uuid": book, "grants": "junk"}], book)
    assert merged["book_uuid"] == book and merged["grants"] == mine["grants"]
    assert merged["purpose"] == CONTENT_KEY_PURPOSE
    assert merge_grants([theirs], book) is None and merge_grants([], book) is None
    # an empty-but-present leaf is NOT "nothing on file"
    assert merge_grants([empty_grants(book)], book)["grants"] == {}


def test_grants_yobj_is_cleartext_and_content_addressable(tmp_path):
    # the entries are pre-wrapped, so the yObj is safe to store cleartext + content-addressed + serve openly
    content_key = generate_key()
    _, pub = generate_recipient_keypair()
    grants = add_grant(empty_grants("BK"), content_key, pub)
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(canonical_json(grants).encode("utf-8"))
    assert kuri.startswith("blake3://")
    assert json.loads(store.get(kuri).decode("utf-8"))["ytype"] == "/ytypes/keygrants/"


# ---- Packet-2 keyring unwrap (the joiner side of ops/seal-content-key.py) --------------------------
import base64  # noqa: E402
import hashlib  # noqa: E402

from content.keygrants import _context, unwrap_join_keyring, unwrap_keyring_entry  # noqa: E402
from content.keywrap import seal_key_to  # noqa: E402


def _seal_entry(book_uuid, channel, content_key, recipient_public):
    """Mirror ops/seal-content-key.py::seal_book_key_entry — the custodian-built Packet-2 keyring entry."""
    sealed = seal_key_to(content_key, recipient_public, context=_context(book_uuid))
    return {"bookUUID": book_uuid, "channel": channel,
            "sealed_key_b64": base64.b64encode(sealed).decode("ascii"),
            "sha256": hashlib.sha256(sealed).hexdigest()}


def test_unwrap_keyring_entry_roundtrips():
    key = generate_key()
    priv, pub = generate_recipient_keypair()
    entry = _seal_entry("cb894feb", 9, key, pub)
    assert unwrap_keyring_entry(entry, priv) == key                      # exact bootstrap key recovered


def test_keyring_entry_sha256_is_the_wrapped_blob_not_the_plaintext_key():
    key = generate_key()
    _, pub = generate_recipient_keypair()
    entry = _seal_entry("BK", 9, key, pub)
    assert entry["sha256"] == hashlib.sha256(base64.b64decode(entry["sealed_key_b64"])).hexdigest()
    assert entry["sha256"] != hashlib.sha256(key).hexdigest()            # the documented gotcha


def test_unwrap_keyring_entry_rejects_tampered_blob():
    key = generate_key()
    priv, pub = generate_recipient_keypair()
    entry = _seal_entry("BK", 9, key, pub)
    entry["sha256"] = "0" * 64                                           # corrupted delivery checksum
    with pytest.raises(KeyUnwrapError):
        unwrap_keyring_entry(entry, priv)


def test_unwrap_keyring_entry_wrong_book_context_fails():
    key = generate_key()
    priv, pub = generate_recipient_keypair()
    entry = _seal_entry("BOOK_A", 9, key, pub)
    entry["bookUUID"] = "BOOK_B"                                         # cross-book replay → AEAD fails
    with pytest.raises(KeyUnwrapError):
        unwrap_keyring_entry(entry, priv)


def test_unwrap_join_keyring_maps_every_book():
    ka, kb = generate_key(), generate_key()
    priv, pub = generate_recipient_keypair()
    resp = {"keyring": [_seal_entry("A", 9, ka, pub), _seal_entry("B", 10, kb, pub)]}
    assert unwrap_join_keyring(resp, priv) == {"A": ka, "B": kb}
    assert unwrap_join_keyring({}, priv) == {}                           # empty keyring → {}

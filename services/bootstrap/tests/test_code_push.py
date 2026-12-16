"""`content.code_push.push_tree` — the release push as a library (fix (o) PR A2).

Every test drives the REAL kilai machinery (`KilaiLocal` clone/commit/push/checkout, real sealing, real
vtrees) over the shared faithful chain double (`tests/_metarium_fake.py`: commit-thread lock, custodian
CAS, the arikuri set and its `Arikuris` point query). Origin is ONE stack; each clone push_tree makes gets
its own local stack under the clone dir, built by the injected `open_stacks` — the same seam a provisioner
fills from what it holds. Nothing is mocked to "prove" a call happened: the push is proven by the chain's
root moving and by a cold origin-side read, and the arikuri by chain state.

Fake behaviour that matters, pinned rather than assumed: the push MOVES the channel root (asserted against
`chain.custodian_metadata`, not the push receipt), and the arikuri count is read off the extrinsics the
double actually dispatched.
"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))                    # the shared faithful chain double

from _metarium_fake import MetariumFake, _Receipt  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content import code_push as cp  # noqa: E402
from content import code_release as cr  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.gitbook import GitBook  # noqa: E402

KEY = generate_key()
_DEFAULT_PREFIXES = cp.REFUSED_WORK_PREFIXES   # read at import, before any fixture narrows it
CID = 7
BOOK = "CODEBOOK-UUID-1"
SIGNER = "op"                     # the fake chain's actant (a Keypair in production)
PROPRIETARY = "Copyright (c) 2026 Example Holder. All rights reserved.\n"
APACHE = "                                 Apache License\n                           Version 2.0, January 2004\n"


class CountingChain(MetariumFake):
    """The faithful double, plus a log of every `arikuri_added` it actually DISPATCHED (kuri, channel) — and,
    like the real pallet, a DUPLICATE `arikuri_added` is REFUSED (`ArikuriAlreadyAdded`). The shared double
    silently accepts one, which is simpler than reality in exactly the dimension `idempotent=True` covers."""

    def __init__(self):
        super().__init__()
        self.arikuri_calls = []

    def _dispatch(self, ext, wait_for_inclusion=True):
        call = ext["call"]
        if call["fn"] == "arikuri_added":
            kuri = call["params"]["kuri"]
            kuri = kuri.decode() if isinstance(kuri, (bytes, bytearray)) else kuri
            cid = call["params"]["channel_id"]
            if kuri in self.arikuris.get(cid, set()):
                return _Receipt(False, "ArikuriAlreadyAdded")
            receipt = super()._dispatch(ext, wait_for_inclusion)
            if receipt.is_success:
                self.arikuri_calls.append((kuri, cid))
            return receipt
        return super()._dispatch(ext, wait_for_inclusion)


def _version(product="mnem-chain", sha=None, n=1):
    """push_tree's VERSION fields, as the tenant release pin hands them over (one data_schema per product)."""
    return {"version": f"2026.11.16-{n}", "git_sha": sha or "f" * 40, "data_schema": 1, "notes": ["fix (o)"]}


def _vj(product="mnem-chain", **kw):
    return cp.version_json_for(product=product, **_version(product, **kw))


@pytest.fixture(autouse=True)
def _tmp_is_not_reaped(tmp_path, monkeypatch):
    """pytest's tmp_path is under /tmp on Linux, where the real refusal would (rightly) fire. Narrow the
    refused prefixes only when that is so; the /tmp refusal itself is tested with the real prefixes."""
    real = os.path.realpath(str(tmp_path)) + "/"
    if any(real.startswith(p) or (str(tmp_path) + "/").startswith(p) for p in cp.REFUSED_WORK_PREFIXES):
        monkeypatch.setattr(cp, "REFUSED_WORK_PREFIXES", ("/nonexistent-refused-prefix/",))


@pytest.fixture
def world(tmp_path):
    """An EMPTY code book (unborn channel: nothing anchored) the signer is an actant of, and the injected
    stack factory. `opened` records every dep_dir a stack was built for."""
    chain = CountingChain()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {SIGNER}, set(), None
    origin = build_stack(default_config("local", storage_dir=str(tmp_path / "origin"),
                                        index_db_path=str(tmp_path / "origin-i.db"), inventory_channel_id=CID),
                         chain_client=chain, content_key=KEY)
    opened = []

    def open_stacks(dep_dir):
        opened.append(dep_dir)
        local = build_stack(default_config("local", storage_dir=os.path.join(dep_dir, "store"),
                                           index_db_path=os.path.join(dep_dir, "index.db"),
                                           inventory_channel_id=CID),
                            chain_client=chain, content_key=KEY)
        return origin, local, KEY

    return {"chain": chain, "origin": origin, "open_stacks": open_stacks, "opened": opened,
            "work": str(tmp_path / "work")}


def _chain_tree(tmp_path, *, license_text=APACHE, name="LICENSE-APACHE2"):
    """An ASSEMBLED, non-git directory shaped like the mnem-chain product: an upstream tree + genesis."""
    root = tmp_path / "chain-release"
    files = {name: license_text, "GENESIS.md": "# genesis\n0x6f5f…\n",
             "chainspecs/raw.json": '{"name": "tenant"}\n', "node/src/main.rs": "fn main() {}\n",
             "scripts/run.sh": "#!/bin/sh\necho run\n"}
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    os.chmod(root / "scripts/run.sh", 0o755)
    return str(root)


def _push(world, tree, **kw):
    args = dict(product="mnem-chain", **_version(), codebook_uuid=BOOK, channel=CID,
                signer=SIGNER, open_stacks=world["open_stacks"], work_dir=world["work"])
    args.update(kw)
    return cp.push_tree(tree, **args)


def _origin_main(world):
    """A COLD origin-side reader at the live chain root: what the book's `main` holds, path -> bytes."""
    chain = world["chain"]
    fresh = build_stack(default_config("local", storage_dir=str(world["origin"].config.storage_dir),
                                       inventory_channel_id=CID), chain_client=chain, content_key=KEY)
    book = fresh._book(BOOK, CID)
    book.load(chain.custodian_metadata[CID])
    git = GitBook(book, key=KEY)
    prefix = "/worktrees/main/"
    return {p[len(prefix):]: git.read("main", p[len(prefix):], key=KEY)
            for p, _k in book.walk() if p.startswith(prefix)}


# ---- the push ----------------------------------------------------------------------------------------------


def test_a_non_git_tree_lands_in_an_empty_book_and_reads_back_equal(world, tmp_path):
    tree = _chain_tree(tmp_path)
    assert CID not in world["chain"].custodian_metadata                     # the book is EMPTY (unborn)
    out = _push(world, tree)

    root = world["chain"].custodian_metadata[CID]                           # the chain's root MOVED
    assert out["root"] == root and out["pushed"] is True and out["commit_kuri"]
    assert out["readback"] == "clean" and out["arikuri"] == "filed"
    assert out["codebook"] == {"uuid": BOOK, "channel": CID} and out["git_sha"] == "f" * 40
    assert out["data_schema"] == 1
    expected = {p: d for p, _m, d in cp.release_files(tree, product="mnem-chain", version_json=_vj())}
    assert _origin_main(world) == expected                                  # a cold reader sees the release
    assert set(expected) >= {"VERSION.json", "MANIFEST.json", "GENESIS.md", "chainspecs/raw.json"}
    assert out["files"] == len(expected)
    assert out["release_kuri"] == cr.release_kuri(cr.build_zip(
        cp.release_files(tree, product="mnem-chain", version_json=_vj())))
    assert out["release_kuri"] in world["chain"].arikuris[CID]              # in CHAIN STATE, not a receipt
    # the caller's directory is never written to
    assert not os.path.exists(os.path.join(tree, "VERSION.json"))
    assert not os.path.exists(os.path.join(tree, "MANIFEST.json"))


def test_the_manifest_and_version_are_the_releases_not_the_trees(world, tmp_path):
    tree = _chain_tree(tmp_path)
    with open(os.path.join(tree, "VERSION.json"), "w") as f:
        f.write('{"product": "forged"}')
    files = {p: d for p, _m, d in cp.release_files(tree, product="mnem-chain", version_json=_vj())}
    assert files["VERSION.json"] == cr.version_bytes(_vj())
    manifest = cr.manifest_modes(json.loads(files["MANIFEST.json"]))
    assert manifest["scripts/run.sh"][0] == 0o755 and manifest["GENESIS.md"][0] == 0o644
    assert set(manifest) == set(files) - {"MANIFEST.json"}


def test_a_second_call_is_a_no_op(world, tmp_path):
    tree = _chain_tree(tmp_path)
    first = _push(world, tree)
    chain = world["chain"]
    cas_before, calls_before = list(chain.cas_history.get(CID, [])), len(chain.arikuri_calls)

    second = _push(world, tree)

    assert chain.cas_history.get(CID, []) == cas_before                     # no new commit, no anchor
    assert len(chain.arikuri_calls) == calls_before                         # no second arikuri filing
    assert second["pushed"] is False and second["arikuri"] == "existing"
    assert {k: v for k, v in second.items() if k not in ("pushed", "arikuri", "commit_kuri")} == \
        {k: v for k, v in first.items() if k not in ("pushed", "arikuri", "commit_kuri")}


def test_the_release_arikuri_is_filed_exactly_once_across_runs(world, tmp_path):
    tree = _chain_tree(tmp_path)
    kuri = _push(world, tree)["release_kuri"]
    _push(world, tree)
    _push(world, tree)
    filed = [c for c in world["chain"].arikuri_calls if c == (kuri, CID)]
    assert len(filed) == 1, filed


def test_a_book_holding_the_tree_without_its_arikuri_files_only_the_arikuri(world, tmp_path):
    tree = _chain_tree(tmp_path)
    out = _push(world, tree)
    world["chain"].arikuris[CID].discard(out["release_kuri"])               # the run died before the filing
    cas_before = list(world["chain"].cas_history.get(CID, []))
    again = _push(world, tree)
    assert again["pushed"] is False and again["arikuri"] == "filed"
    assert world["chain"].cas_history.get(CID, []) == cas_before
    assert out["release_kuri"] in world["chain"].arikuris[CID]


def test_a_new_release_replaces_the_tree_and_drops_removed_files(world, tmp_path):
    tree = _chain_tree(tmp_path)
    _push(world, tree)
    os.remove(os.path.join(tree, "node/src/main.rs"))
    with open(os.path.join(tree, "GENESIS.md"), "w") as f:
        f.write("# genesis v2\n")
    out = _push(world, tree, **_version(n=2))
    held = _origin_main(world)
    assert out["pushed"] is True and "node/src/main.rs" not in held
    assert held["GENESIS.md"] == b"# genesis v2\n"


def test_a_read_back_that_differs_refuses_and_files_no_arikuri(world, tmp_path, monkeypatch):
    tree = _chain_tree(tmp_path)
    real = cp.read_back
    calls = []

    def tampered(*a, **kw):
        root, files, stack = real(*a, **kw)
        calls.append(root)
        if root:                                     # the post-push read-back: the book is not the release
            files = dict(files, **{"GENESIS.md": b"something else\n"})
        return root, files, stack

    monkeypatch.setattr(cp, "read_back", tampered)
    with pytest.raises(cr.ReleaseError, match="READ-BACK DIFFERS"):
        _push(world, tree)
    assert len(calls) == 2                                                  # before AND after the push
    kuri = cr.release_kuri(cr.build_zip(cp.release_files(tree, product="mnem-chain", version_json=_vj())))
    assert (kuri, CID) not in world["chain"].arikuri_calls
    assert kuri not in world["chain"].arikuris[CID]


# ---- the hazard guards -------------------------------------------------------------------------------------


def test_the_default_refused_prefixes_are_the_reaped_tmps():
    assert set(_DEFAULT_PREFIXES) == {"/tmp/", "/private/tmp/", "/var/tmp/"}


@pytest.mark.parametrize("sub", ["release-work", "x/release"])
def test_a_work_dir_under_tmp_refuses(world, tmp_path, monkeypatch, sub):
    """HERMETIC: a tmp-like prefix made under tmp_path stands in for /tmp, so a regressed refusal writes its
    clones there and never into the machine's real /tmp or /var/tmp."""
    fake_tmp = tmp_path / "fake-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(cp, "REFUSED_WORK_PREFIXES", (str(fake_tmp) + "/",))
    with pytest.raises(cr.ReleaseError, match="under tmp"):
        _push(world, _chain_tree(tmp_path), work_dir=str(fake_tmp / sub))
    assert world["opened"] == []                                            # refused before any clone


def test_a_work_dir_that_RESOLVES_under_tmp_refuses(world, tmp_path, monkeypatch):
    """The path as given is durable-looking; only its resolution lands in tmp (a symlinked home dir)."""
    fake_tmp = tmp_path / "fake-tmp"
    (fake_tmp / "real").mkdir(parents=True)
    link = tmp_path / "durable-looking"
    os.symlink(str(fake_tmp / "real"), str(link))
    monkeypatch.setattr(cp, "REFUSED_WORK_PREFIXES", (str(fake_tmp) + "/",))
    assert not (str(link / "w") + "/").startswith(str(fake_tmp) + "/")    # only the realpath matches
    with pytest.raises(cr.ReleaseError, match="under tmp"):
        _push(world, _chain_tree(tmp_path), work_dir=str(link / "w"))
    assert world["opened"] == []


def test_a_work_dir_nested_with_the_tree_refuses(world, tmp_path):
    tree = _chain_tree(tmp_path)
    with pytest.raises(cr.ReleaseError, match="nest"):
        _push(world, tree, work_dir=os.path.join(tree, "work"))
    with pytest.raises(cr.ReleaseError, match="nest"):
        _push(world, tree, work_dir=str(tmp_path))
    assert world["opened"] == []


@pytest.mark.parametrize("bad", [None, "", "  ", 7])
def test_a_missing_codebook_uuid_refuses(world, tmp_path, bad):
    with pytest.raises(cr.ReleaseError, match="codebook_uuid"):
        _push(world, _chain_tree(tmp_path), codebook_uuid=bad)


def test_a_clone_that_died_half_way_is_cleared_on_the_re_run(world, tmp_path, monkeypatch):
    """M1: the tunnel drops mid-clone. The dir holds the local stack's files and no kilai.json — but it holds
    the ownership marker, written first, so the re-run clears it instead of wedging."""
    from content.kilai import KilaiLocal
    real = KilaiLocal.clone.__func__
    calls = {"n": 0}

    def flaky(cls, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("tunnel dropped mid-transfer")
        return real(cls, **kw)

    monkeypatch.setattr(KilaiLocal, "clone", classmethod(flaky))
    tree = _chain_tree(tmp_path)
    with pytest.raises(ConnectionError):
        _push(world, tree)
    rb = os.path.join(world["work"], cp.READBACK_SUBDIR)
    assert os.path.exists(os.path.join(rb, cp.OWNER_FILE)) and not os.path.exists(os.path.join(rb, "kilai.json"))
    assert set(os.listdir(rb)) - {cp.OWNER_FILE}                           # the half-made stack is there
    out = _push(world, tree)
    assert out["readback"] == "clean" and out["arikuri"] == "filed"


def test_a_half_made_clone_of_another_book_is_not_cleared(world, tmp_path):
    rb = os.path.join(world["work"], cp.READBACK_SUBDIR)
    os.makedirs(rb)
    with open(os.path.join(rb, cp.OWNER_FILE), "w") as f:
        f.write('{"book_uuid": "SOME-OTHER-BOOK", "channel_id": 7}')
    (open(os.path.join(rb, "index.db"), "w")).close()
    with pytest.raises(cr.ReleaseError, match="WRONG BOOK"):
        _push(world, _chain_tree(tmp_path))
    assert os.path.exists(os.path.join(rb, "index.db"))


def test_a_dir_without_a_marker_is_not_cleared(world, tmp_path):
    rb = os.path.join(world["work"], cp.READBACK_SUBDIR)
    os.makedirs(rb)
    (open(os.path.join(rb, "precious.txt"), "w")).close()
    with pytest.raises(cr.ReleaseError, match="did not make"):
        _push(world, _chain_tree(tmp_path))
    assert os.path.exists(os.path.join(rb, "precious.txt"))


def test_a_clone_of_another_book_refuses_and_is_left_alone(world, tmp_path):
    push_dir = os.path.join(world["work"], cp.PUSH_SUBDIR)
    os.makedirs(push_dir)
    state = os.path.join(push_dir, "kilai.json")
    with open(state, "w") as f:
        f.write('{"book_uuid": "SOME-OTHER-BOOK", "channel_id": 7, "shallow": false}')
    with pytest.raises(cr.ReleaseError, match="WRONG BOOK"):
        _push(world, _chain_tree(tmp_path))
    assert os.path.exists(state) and world["opened"] == []


def test_a_clone_on_another_channel_refuses(world, tmp_path):
    rb = os.path.join(world["work"], cp.READBACK_SUBDIR)
    os.makedirs(rb)
    with open(os.path.join(rb, "kilai.json"), "w") as f:
        f.write('{"book_uuid": "%s", "channel_id": 99, "shallow": false}' % BOOK)
    with pytest.raises(cr.ReleaseError, match="WRONG BOOK"):
        _push(world, _chain_tree(tmp_path))


def test_a_shallow_clone_in_the_work_dir_refuses(world, tmp_path):
    push_dir = os.path.join(world["work"], cp.PUSH_SUBDIR)
    os.makedirs(push_dir)
    with open(os.path.join(push_dir, "kilai.json"), "w") as f:
        f.write('{"book_uuid": "%s", "channel_id": %d, "shallow": true}' % (BOOK, CID))
    with pytest.raises(cr.ReleaseError, match="SHALLOW"):
        _push(world, _chain_tree(tmp_path))


def test_an_empty_tree_refuses(world, tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(cr.ReleaseError, match="EMPTY"):
        _push(world, str(empty))


def test_a_push_whose_root_does_not_move_refuses(world, tmp_path, monkeypatch):
    """The shallow-push signature, as code: a push that reports success while the chain root sits still."""
    from content.kilai import KilaiLocal, PushResult
    monkeypatch.setattr(KilaiLocal, "push", lambda self, branch, **kw: PushResult(kind="fast_forward"))
    with pytest.raises(cr.ReleaseError, match="DID NOT MOVE"):
        _push(world, _chain_tree(tmp_path))
    assert world["chain"].arikuri_calls == []


def test_a_v2_push_whose_root_does_not_move_refuses(world, tmp_path, monkeypatch):
    """The real shallow-push signature: a book that ALREADY has a root, a push that says fast_forward, and a
    root that sits still. (The unborn-book case above is caught by `not root_after` alone.)"""
    tree = _chain_tree(tmp_path)
    _push(world, tree)
    root_v1 = world["chain"].custodian_metadata[CID]
    with open(os.path.join(tree, "GENESIS.md"), "w") as f:
        f.write("# genesis v2\n")
    from content.kilai import KilaiLocal, PushResult
    monkeypatch.setattr(KilaiLocal, "push", lambda self, branch, **kw: PushResult(kind="fast_forward"))
    calls = len(world["chain"].arikuri_calls)
    with pytest.raises(cr.ReleaseError, match="DID NOT MOVE"):
        _push(world, tree, **_version(n=2))
    assert world["chain"].custodian_metadata[CID] == root_v1
    assert len(world["chain"].arikuri_calls) == calls


class _ChainView:
    """The origin stack's chain client, with one behaviour overridden per test."""

    def __init__(self, inner, *, drop_filing=False, stale_first_read=False):
        self.inner, self.drop_filing, self.stale = inner, drop_filing, stale_first_read
        self.filings = []

    def has_arikuri(self, kuri, channel):
        if self.stale:
            self.stale = False
            return False                    # a lagging read: the arikuri IS on chain already
        return self.inner.has_arikuri(kuri, channel)

    def add_arikuri(self, kuri, channel, *, signer, idempotent=False):
        self.filings.append(idempotent)
        if self.drop_filing:
            return None                     # a receipt, and nothing in chain state
        return self.inner.add_arikuri(kuri, channel, signer=signer, idempotent=idempotent)


def test_an_arikuri_that_is_not_in_chain_state_after_filing_refuses(world, tmp_path):
    view = _ChainView(world["origin"].mnembook, drop_filing=True)
    with pytest.raises(cr.ReleaseError, match="not in chain state on channel"):
        _push(world, _chain_tree(tmp_path), chain=view)
    assert view.filings == [True]


def test_refiling_an_arikuri_the_chain_already_holds_is_success_not_an_error(world, tmp_path):
    """The pallet refuses a duplicate (`ArikuriAlreadyAdded`, as the double now does). A lagging pre-check
    makes push_tree file a kuri that is already there; `idempotent=True` turns that into success."""
    tree = _chain_tree(tmp_path)
    first = _push(world, tree)
    view = _ChainView(world["origin"].mnembook, stale_first_read=True)
    again = _push(world, tree, chain=view)
    assert view.filings == [True] and again["arikuri"] == "filed"
    assert again["release_kuri"] == first["release_kuri"]
    assert world["chain"].arikuri_calls.count((first["release_kuri"], CID)) == 1


def test_the_double_refuses_a_duplicate_arikuri_like_the_pallet(world):
    from mnembook.client import ChainError
    mb = world["origin"].mnembook
    kuri = "blake3://" + "ab" * 32
    mb.add_arikuri(kuri, CID, signer=SIGNER)
    with pytest.raises(ChainError, match="ArikuriAlreadyAdded"):
        mb.add_arikuri(kuri, CID, signer=SIGNER)
    assert mb.add_arikuri(kuri, CID, signer=SIGNER, idempotent=True) is None


# ---- symlinks ----------------------------------------------------------------------------------------------


def test_a_non_git_tree_with_symlinks_refuses_and_names_them(world, tmp_path):
    tree = _chain_tree(tmp_path)
    os.symlink("../GENESIS.md", os.path.join(tree, "chainspecs", "tick.json"))     # a file symlink
    os.symlink("../chainspecs", os.path.join(tree, "node", "docs"))                # a directory symlink
    with pytest.raises(cr.ReleaseError, match=r"2 symlink\(s\): chainspecs/tick.json, node/docs"):
        _push(world, tree)
    assert world["opened"] == [] and world["chain"].arikuri_calls == []


# ---- licence policy ----------------------------------------------------------------------------------------


def test_proprietary_refuses_a_tree_with_no_license(world, tmp_path):
    """mnem-cloud has no LICENSE today: the refusal must say so plainly, and nothing may be invented."""
    root = tmp_path / "cloud"
    (root / "services").mkdir(parents=True)
    (root / "services" / "app.py").write_text("print('hi')\n")
    with pytest.raises(cr.ReleaseError, match="no top-level LICENSE.*proprietary.*never invents"):
        _push(world, str(root), product="mnem-cloud", **_version("mnem-cloud", sha="a" * 40))
    assert world["opened"] == [] and not (root / "LICENSE").exists()


def test_proprietary_refuses_a_license_that_does_not_reserve_rights(world, tmp_path):
    tree = _chain_tree(tmp_path, license_text=APACHE, name="LICENSE")
    with pytest.raises(cr.ReleaseError, match="reserve all rights"):
        _push(world, tree, product="mnem-cloud", **_version("mnem-cloud"))


def test_proprietary_accepts_a_reserved_license(world, tmp_path):
    tree = _chain_tree(tmp_path, license_text=PROPRIETARY, name="LICENSE")
    out = _push(world, tree, product="mnem-cloud", **_version("mnem-cloud", sha="b" * 40))
    assert out["license_policy"] == "proprietary" and out["git_sha"] == "b" * 40


@pytest.mark.parametrize("name", ["LICENSE", "LICENSE-APACHE2", "COPYING", "LICENSE.md"])
def test_upstream_accepts_an_apache_license_without_checking_its_rights(world, tmp_path, name):
    out = _push(world, _chain_tree(tmp_path, name=name))
    assert out["license_policy"] == "upstream" and out["readback"] == "clean"


def test_upstream_still_requires_a_license_file(world, tmp_path):
    tree = _chain_tree(tmp_path)
    os.remove(os.path.join(tree, "LICENSE-APACHE2"))
    with pytest.raises(cr.ReleaseError, match="no top-level LICENSE/LICENCE/COPYING"):
        _push(world, tree)


def test_the_policy_is_the_products_and_cannot_be_swapped(world, tmp_path):
    tree = _chain_tree(tmp_path)
    with pytest.raises(cr.ReleaseError, match="released under the 'proprietary'"):
        _push(world, tree, product="mnem-cloud", **_version("mnem-cloud"), license_policy="upstream")


def test_an_unknown_product_and_a_mismatched_version_json_refuse(world, tmp_path):
    tree = _chain_tree(tmp_path)
    with pytest.raises(cr.ReleaseError, match="unknown product"):
        _push(world, tree, product="mnem-everything")
    with pytest.raises(cr.ReleaseError, match="names product"):
        cp.release_files(tree, product="mnem-chain", version_json=_vj("mnem-cloud"))
    forged = dict(_vj(), released_at="not a time")
    with pytest.raises(cr.ReleaseError, match="released_at"):
        cp.release_files(tree, product="mnem-chain", version_json=forged)
    assert world["opened"] == []


@pytest.mark.parametrize("bad", [0, -1, True, "1", None])
def test_data_schema_is_an_int_per_call(world, tmp_path, bad):
    with pytest.raises(cr.ReleaseError, match="data_schema"):
        _push(world, _chain_tree(tmp_path), data_schema=bad)


def test_version_json_is_a_function_of_the_pin_not_the_clock(world, tmp_path):
    """released_at defaults to the version's own date: a re-run another day writes the SAME VERSION.json,
    which is what keeps the idempotent re-push a no-op."""
    vj = _vj(sha="1" * 40)
    assert vj["released_at"] == "2026-11-16T00:00:00Z" and vj["data_schema"] == 1
    assert vj["git_sha"] == "1" * 40 and vj["product"] == "mnem-chain"
    assert _vj(sha="1" * 40) == vj


def test_build_version_accepts_the_codebook_products_only_when_asked():
    for product in ("mnem-cloud", "mnem-chain"):
        with pytest.raises(cr.ReleaseError, match="unknown product"):      # the operator default is unchanged
            cr.build_version(product=product, version="2026.11.16-1", git_sha="a" * 40,
                             released_at="2026-11-16T00:00:00Z", data_schema=1, notes=[])
        assert cr.build_version(product=product, version="2026.11.16-1", git_sha="a" * 40,
                                released_at="2026-11-16T00:00:00Z", data_schema=3, notes=[],
                                products=cr.CODEBOOK_PRODUCTS)["data_schema"] == 3
    assert cr.CODEBOOK_PRODUCTS["mnem-cloud"] == "proprietary" and cr.CODEBOOK_PRODUCTS["mnem-chain"] == "upstream"


def test_the_new_products_stay_out_of_the_operator_install_list():
    assert "mnem-cloud" not in cr.PRODUCTS and "mnem-chain" not in cr.PRODUCTS
    assert set(cr.PRODUCTS) <= set(cp.RELEASE_PRODUCTS)


# ---- git trees ---------------------------------------------------------------------------------------------


def _repo(tmp_path, *, with_symlink=False):
    """A clean git checkout, its HEAD sha. An ignored file is present on disk and must never ship."""
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (repo / "LICENSE").write_text(PROPRIETARY)
    (repo / "app.py").write_text("x = 1\n")
    (repo / ".gitignore").write_text("*.log\n")
    (repo / "third_party/anthropic-skills/skills/pdf").mkdir(parents=True)
    (repo / "third_party/anthropic-skills/skills/pdf/SKILL.md").write_text("no\n")
    if with_symlink:
        os.symlink("app.py", str(repo / "alias.py"))
    run("add", ".")
    run("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "c1")
    (repo / "debug.log").write_text("ignored droppings\n")
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    return repo, sha


def _push_repo(world, repo, sha):
    return _push(world, str(repo), product="mnem-cloud", **_version("mnem-cloud", sha=sha))


def test_a_clean_git_checkout_at_its_sha_ships_tracked_files_only(world, tmp_path):
    repo, sha = _repo(tmp_path)
    out = _push_repo(world, repo, sha)
    held = _origin_main(world)
    assert set(held) == {"LICENSE", "app.py", ".gitignore", "VERSION.json", "MANIFEST.json"}
    assert out["files"] == 5 and out["git_sha"] == sha
    assert json.loads(held["VERSION.json"])["git_sha"] == sha


def test_a_git_checkout_not_at_git_sha_refuses(world, tmp_path):
    repo, sha = _repo(tmp_path)
    with pytest.raises(cr.ReleaseError, match="HEAD"):
        _push_repo(world, repo, "0" * 40)
    assert world["opened"] == []


def test_a_git_checkout_with_an_uncommitted_edit_refuses(world, tmp_path):
    repo, sha = _repo(tmp_path)
    (repo / "app.py").write_text("x = 2  # never committed\n")
    with pytest.raises(cr.ReleaseError, match="not clean"):
        _push_repo(world, repo, sha)
    assert world["opened"] == []


def test_a_git_checkout_with_an_untracked_file_refuses(world, tmp_path):
    repo, sha = _repo(tmp_path)
    (repo / "untracked.txt").write_text("droppings\n")
    with pytest.raises(cr.ReleaseError, match="not clean"):
        _push_repo(world, repo, sha)


def test_a_tracked_file_replaced_by_a_symlink_out_of_the_tree_refuses(world, tmp_path):
    repo, sha = _repo(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("bytes that are not the repo's\n")
    os.remove(str(repo / "app.py"))
    os.symlink(str(outside), str(repo / "app.py"))
    with pytest.raises(cr.ReleaseError, match="not a regular file on disk: app.py \\(symlink\\)"):
        _push_repo(world, repo, sha)
    assert world["opened"] == []


def test_a_git_checkout_tracking_a_symlink_refuses(world, tmp_path):
    repo, sha = _repo(tmp_path, with_symlink=True)
    with pytest.raises(cr.ReleaseError, match=r"1 symlink\(s\): alias.py"):
        _push_repo(world, repo, sha)
    assert world["opened"] == []


# ---- secrets -----------------------------------------------------------------------------------------------


class _SecretSigner(str):
    """The fake chain's actant ("op"), carrying a secret the way a Keypair carries its seed."""
    SECRET = "legal winner thank year wave sausage worth useful legal winner thank yellow"
    ss58_address = "op"


def test_the_signer_never_reaches_the_environment(world, tmp_path, monkeypatch):
    env_before = dict(os.environ)
    seen_during = []
    real_open = world["open_stacks"]

    def spying_open(dep_dir):
        seen_during.append(any(_SecretSigner.SECRET in v for v in os.environ.values()))
        return real_open(dep_dir)

    signer = _SecretSigner("op")
    from content.kilai import KilaiLocal
    real_push = KilaiLocal.push

    def spying_push(self, branch, **kw):
        assert kw["signer"] is signer                                        # handed over as the object
        seen_during.append(any(_SecretSigner.SECRET in v for v in os.environ.values()))
        return real_push(self, branch, **kw)

    monkeypatch.setattr(KilaiLocal, "push", spying_push)
    out = _push(world, _chain_tree(tmp_path), signer=signer, open_stacks=spying_open)
    assert out["arikuri"] == "filed" and seen_during and not any(seen_during)
    assert dict(os.environ) == env_before
    assert not any(_SecretSigner.SECRET in v for v in os.environ.values())


def test_the_code_release_name_resolves_to_the_library():
    assert cr.push_tree.__module__ == "mnem_core.code_release"
    import inspect
    params = inspect.signature(cp.push_tree).parameters
    assert {"product", "version", "git_sha", "data_schema", "codebook_uuid", "channel", "signer", "open_stacks",
            "work_dir", "license_policy", "chain"} <= set(params)

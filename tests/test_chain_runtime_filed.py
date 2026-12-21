"""`ops/chain-runtime-filed.py` — a runtime must be filed in its chain's DATA book before set_code.

The pure `check_filed` over an in-memory book (pass, and each way it refuses), then `gate` over a REAL shallow
kilai worktree of a data book on `MetariumFake` (the wiring tests/test_chain_book.py uses), so the listing
and the pinned reads are the ones `ops/chain-set-code.py` makes.
"""
import hashlib
import importlib.util
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

_spec = importlib.util.spec_from_file_location("chain_runtime_filed", ROOT / "ops" / "chain-runtime-filed.py")
crf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crf)

WASM = b"\x52\xbc\x53\x76\x46\xdb\x8e\x05" + b"a compressed runtime" * 50
HASH = "0x" + hashlib.blake2b(WASM, digest_size=32).hexdigest()
SPEC = 109
MANIFEST = (b'# built from Metarium commit 0123abc\nspec_name = "acme"\nimpl_name = "acme"\n'
            b'spec_version = 109\nimpl_version = 1\n\n[token]\nsymbol = "MAI"\n')
WASM_PATH = "/runtime/upgrades/2026-12-19-spec-109.compact.compressed.wasm"
RECORD_PATH = "/runtime/upgrades/2026-12-19-spec-109.md"
RECORD = f"# spec 109\n\n- code hash (blake2-256): `{HASH}`\n".encode()


def filed(**over):
    book = {"/runtime/manifest.toml": MANIFEST, WASM_PATH: WASM, RECORD_PATH: RECORD,
            "/runtime/upgrades/2026-12-03-spec-108.compact.compressed.wasm": b"old",
            "/runtime/upgrades/2026-12-03-spec-108.md": b"# spec 108\n"}
    for k, v in over.items():
        if v is None:
            book.pop(k)
        else:
            book[k] = v
    return book


def check(book, spec=SPEC, code_hash=HASH, chain="acme", notes=None):
    reads = []

    def read(p):
        reads.append(p)
        return book[p]
    return crf.check_filed(book.keys(), read, spec, code_hash, chain=chain, notes=notes), reads


def test_a_filed_runtime_passes_reading_only_the_manifest_its_wasm_and_record():
    notes = []
    problems, reads = check(filed(), notes=notes)
    assert problems == [] and notes == []
    assert sorted(reads) == sorted(["/runtime/manifest.toml", WASM_PATH, RECORD_PATH])  # never spec 108's files
    # the hash is accepted with or without 0x, in either case
    assert check(filed(), code_hash=HASH[2:].upper())[0] == []


def test_the_manifest_at_another_spec_refuses():
    problems, _ = check(filed(**{"/runtime/manifest.toml": MANIFEST.replace(b"= 109", b"= 108")}))
    assert len(problems) == 1 and "spec_version = 108, not 109" in problems[0]


def test_a_missing_or_foreign_manifest_refuses():
    problems, _ = check(filed(**{"/runtime/manifest.toml": None}))
    assert len(problems) == 1 and "/runtime/manifest.toml is missing" in problems[0]
    problems, _ = check(filed(), chain="widgets")
    assert len(problems) == 1 and "spec_name = 'acme', not 'widgets'" in problems[0]
    problems, _ = check(filed(**{"/runtime/manifest.toml": b"spec_version = = 1"}))
    assert len(problems) == 1 and "not valid TOML" in problems[0]


def test_a_missing_wasm_refuses():
    problems, _ = check(filed(**{WASM_PATH: None}))
    assert len(problems) == 1 and "spec-109.compact.compressed.wasm is missing" in problems[0]


def test_a_wasm_with_another_hash_refuses_naming_both_hashes():
    other = WASM + b"!"
    problems, _ = check(filed(**{WASM_PATH: other}))
    got = "0x" + hashlib.blake2b(other, digest_size=32).hexdigest()
    assert len(problems) == 1 and WASM_PATH in problems[0] and got in problems[0] and HASH in problems[0]


def test_a_second_wasm_for_the_spec_passes_when_one_matches_and_is_noted():
    extra = "/runtime/upgrades/2026-12-18-spec-109.compact.compressed.wasm"
    notes = []
    assert check(filed(**{extra: b"an earlier build"}), notes=notes)[0] == []
    assert len(notes) == 1 and extra in notes[0] and crf.blake2_256(b"an earlier build") in notes[0]


def test_the_record_must_share_the_matching_wasms_date_stem():
    """A spec-109 record from another day (another build) does not file this Wasm."""
    other_day = "/runtime/upgrades/2026-12-18-spec-109.md"
    problems, _ = check(filed(**{RECORD_PATH: None, other_day: RECORD}))
    assert len(problems) == 1 and RECORD_PATH in problems[0] and "same date stem" in problems[0]


@pytest.mark.parametrize("written", [HASH, HASH.upper().replace("0X", "0x"), HASH[2:], HASH[2:].upper()])
def test_the_record_names_the_hash_with_or_without_0x_in_any_case(written):
    assert check(filed(**{RECORD_PATH: f"code hash {written}.".encode()}))[0] == []


@pytest.mark.parametrize("text", [b"# spec 109, hash to follow\n", ("hash " + HASH[:-2]).encode(),
                                  ("hash " + HASH + "00").encode(),
                                  ("other " + crf.blake2_256(b"x")).encode()])
def test_a_record_that_does_not_name_the_code_hash_refuses(text):
    problems, _ = check(filed(**{RECORD_PATH: text}))
    assert len(problems) == 1 and "does not name the code hash" in problems[0] and HASH in problems[0]


def test_a_missing_record_refuses():
    problems, _ = check(filed(**{RECORD_PATH: None}))
    assert len(problems) == 1 and "spec-109.md is missing" in problems[0]


def test_spec_names_do_not_match_by_prefix():
    """spec 10 is not filed by spec 109's (or 1109's) files."""
    book = filed(**{"/runtime/manifest.toml": MANIFEST.replace(b"= 109", b"= 10"),
                    "/runtime/upgrades/2026-12-19-spec-1109.md": b"x"})
    problems, _ = check(book, spec=10)
    assert any("spec-10.compact.compressed.wasm is missing" in p for p in problems)
    assert any("spec-10.md is missing" in p for p in problems)


def test_everything_missing_names_every_file_and_the_refusal_lists_them():
    problems, _ = check({})
    assert len(problems) == 3
    e = crf.NotFiled(problems)
    assert all(p in str(e) for p in problems) and e.code != 0


# ── the Reading Room layout: each file is a /ytypes/document/ record at <path>.yobj naming its sealed content ──

ROOM_BOOK = "a38a22e3-3c4b-54ec-9fa8-7e6464be63a6"


def room_book(files, *, book_uuid=ROOM_BOOK, extra=None):
    """`(stored leaves, content store)` as the room files `files`: a record JSON at `<path>.yobj` whose
    `source.ypath` is `/<book>/files/blake3/<aa>/<bb>/<hex>.ydata`, and the content under its kuri."""
    from blake3 import blake3
    leaves, store = {}, {}
    for path, data in files.items():
        h = blake3(data).hexdigest()
        leaves[path + ".yobj"] = json.dumps({
            "ytype": "/ytypes/document/", "label": path.rsplit("/", 1)[-1],
            "description": "document uploaded via the Reading Room",
            "extracted_metadata": {"size_bytes": len(data)},
            "source": {"mime_type": "application/octet-stream",
                       "ypath": f"/{book_uuid}/files/blake3/{h[:2]}/{h[2:4]}/{h}.ydata"}}).encode()
        store[f"blake3://{h}"] = data
    leaves.update(extra or {})
    return leaves, store


def room_check(leaves, store, spec=SPEC, code_hash=HASH, notes=None):
    paths, read = crf.book_reader(leaves.keys(), leaves.__getitem__, store.__getitem__, ROOM_BOOK)
    return crf.check_filed(paths, read, spec, code_hash, chain="acme", notes=notes)


def test_room_filed_records_are_read_through_to_their_content():
    leaves, store = room_book(filed(), extra={
        "/runtime/upgrades/2026-12-19-spec-109.fork-verify.json.yobj": b'{"not": "a document with a source"}'})
    notes = []
    assert room_check(leaves, store, notes=notes) == [] and notes == []
    # the logical names drop .yobj; the fork-verify sibling is listed but never read
    paths, _ = crf.book_reader(leaves, leaves.__getitem__, store.__getitem__, ROOM_BOOK)
    assert WASM_PATH in paths and RECORD_PATH in paths and "/runtime/manifest.toml" in paths


def test_room_layout_hashes_the_content_never_the_record_json():
    leaves, store = room_book(filed())
    # the record JSON's own hash is not the Wasm's: passing it must refuse
    assert room_check(leaves, store, code_hash=crf.blake2_256(leaves[WASM_PATH + ".yobj"]))
    problems = room_check(leaves, store, spec=110)
    assert any("spec_version = 109, not 110" in p for p in problems)


def test_room_layout_wrong_content_refuses():
    leaves, store = room_book(filed(**{WASM_PATH: WASM + b"!"}))
    problems = room_check(leaves, store)
    assert len(problems) == 1 and "blake2-256" in problems[0] and WASM_PATH in problems[0]


def test_a_raw_leaf_wins_over_a_record_of_the_same_name():
    leaves, store = room_book(filed(**{"/runtime/manifest.toml": MANIFEST.replace(b"= 109", b"= 108")}))
    leaves["/runtime/manifest.toml"] = MANIFEST
    assert room_check(leaves, store) == []


@pytest.mark.parametrize("record", [b'{"ytype": "/ytypes/document/"}', b"\x00sealed bytes"])
def test_a_record_without_a_source_refuses_naming_it(record):
    leaves, store = room_book(filed())
    leaves["/runtime/manifest.toml.yobj"] = record
    problems = room_check(leaves, store)
    assert len(problems) == 1 and "/runtime/manifest.toml could not be read" in problems[0]
    assert "no source.ypath" in problems[0]


def test_a_record_pointing_into_another_book_refuses():
    leaves, store = room_book(filed(), book_uuid="00000000-0000-0000-0000-000000000000")
    problems = room_check(leaves, store)
    assert len(problems) == 2 and all("lives in book 00000000" in p for p in problems)   # manifest + Wasm
    assert problems[0].startswith("/runtime/manifest.toml") and problems[1].startswith(WASM_PATH)


def test_same_chain_compares_genesis():
    g = "0x" + "ab" * 32
    assert crf.same_chain(g, g.upper().replace("0X", "0x")) is None
    why = crf.same_chain(g, "0x" + "cd" * 32)
    assert why and "another chain's data book" in why and g in why
    assert "genesis unknown" in crf.same_chain("", g) and "genesis unknown" in crf.same_chain(g, None)


def test_the_cli_requires_chain():
    with pytest.raises(SystemExit) as e:
        crf.build_parser().parse_args(["--book", "u", "--channel", "8", "109", HASH])
    assert e.value.code == 2
    a = crf.build_parser().parse_args(["--book", "u", "--channel", "8", "--chain", "acme", "109", HASH])
    assert a.chain == "acme"


def test_a_malformed_hash_is_refused():
    with pytest.raises(ValueError):
        check(filed(), code_hash="0x1234")


# ── over a real shallow worktree of a data book ──

try:
    from _metarium_fake import MetariumFake
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    from content.crypto import generate_key
    from content.kilai import KilaiLocal
except ImportError:  # pragma: no cover — the suite venv has these
    MetariumFake = None

CID, BOOK, NOW = 8, "DATA", "2026-12-19T10:00:00Z"


class Book:
    def __init__(self, tmp):
        self.tmp, self.key, self.n = tmp, generate_key(), 0
        self.chain = MetariumFake()
        self.chain.actants[CID], self.chain.arikuris[CID], self.chain.locked_by[CID] = {"op"}, set(), None
        self.origin = self._stack("origin")

    def _stack(self, name, factory=None):
        cfg = default_config("local", storage_dir=str(self.tmp / name),
                             index_db_path=str(self.tmp / f"{name}-i.db"), inventory_channel_id=CID)
        return build_stack(cfg, chain_client=self.chain, content_key=self.key, content_backend_factory=factory)

    def clone(self):
        from content.store import CachingProxyBackend, LocalDirBackend
        self.n += 1
        cache = self.tmp / f"cache{self.n}"
        factory = lambda bu: CachingProxyBackend(                                  # noqa: E731
            LocalDirBackend(str(cache / bu)), self.origin.book_store(bu).backend)
        return KilaiLocal.clone(origin_book_uuid=BOOK, origin_channel_id=CID, origin_stack=self.origin,
                                local_stack=self._stack(f"local{self.n}", factory), key=self.key,
                                project_path=str(self.tmp / "p.json"), signer="op", shallow=True)

    def file(self, files):
        kl = self.clone()
        for p, d in files.items():
            kl.stage(p, d, recorded_at=NOW)
        res = kl.push_shallow(signer="op", committed_at=NOW, message="runtime files")
        assert res.kind == "fast_forward", res.kind


@pytest.mark.skipif(MetariumFake is None, reason="needs the suite venv (bootstrap + content)")
def test_gate_over_a_real_data_book(tmp_path):
    book = Book(tmp_path)
    with pytest.raises(crf.NotFiled, match="is empty"):
        crf.gate(book.clone(), SPEC, HASH, chain="acme", out=lambda *_: None)

    book.file({"/runtime/manifest.toml": MANIFEST.replace(b"= 109", b"= 108"), "/notes/other.md": b"x"})
    with pytest.raises(crf.NotFiled) as e:
        crf.gate(book.clone(), SPEC, HASH, chain="acme", out=lambda *_: None)
    assert len(e.value.problems) == 3        # manifest at 108, no Wasm, no record

    book.file({"/runtime/manifest.toml": MANIFEST, WASM_PATH: WASM, RECORD_PATH: RECORD})
    said = []
    genesis = crf.gate(book.clone(), SPEC, HASH, chain="acme", out=said.append)
    assert said and "all present" in said[0]
    assert genesis == book.chain.get_block_hash(0)        # the host chain's genesis, for chain-set-code's compare
    assert crf.same_chain(genesis, book.chain.get_block_hash(0)) is None
    with pytest.raises(crf.NotFiled, match="blake2-256"):
        crf.gate(book.clone(), SPEC, "0x" + "00" * 32, chain="acme", out=lambda *_: None)

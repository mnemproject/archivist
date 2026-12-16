"""E2: the custodian environment (create, list, check, restore, delete). Temp folders, invented values, no real key.

The Reading Room's sealed package is imported, not copied: the tests need a checkout (`MNEM_READING_ROOM_DIR`) or an installed
`readingroom`, and skip without one. Argon2id runs at the format's FLOOR settings here (a real package uses the default)."""
import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess

import pytest

from arann import custenv as C
from arann import tenantenv as T

try:
    SP = C.sealed_package()
except C.EnvError:
    if os.environ.get("MNEM_REQUIRE_ROOM"):          # a gate that must not pass by skipping: set this where the room is expected
        raise
    pytest.skip("the Reading Room's sealed_package is not available (set MNEM_READING_ROOM_DIR)", allow_module_level=True)

FAST = {"memory_kib": 65536, "iterations": 2, "lanes": 1}
PASS = "an invented package passphrase"       # >= 16 chars
PHRASE = "invented test phrase one two three"  # never a real key
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def fake_derive(phrase):
    """An invented, deterministic 'address' (ss58-shaped) for a phrase: real derivation needs substrate-interface."""
    d = hashlib.sha256(phrase.encode()).digest()
    return "5" + "".join(B58[b % 58] for b in d[:31]) + "".join(B58[b % 58] for b in d[:16])


def make(home, archive="acme-archive", phrase=PHRASE, **kw):
    return C.create(archive, phrase, PASS, home=str(home), derive=fake_derive, params=FAST,
                    pbkdf2_iterations=C.PBKDF2_MIN, **kw)


def probs(folder, archive="acme-archive"):
    return C.check(str(folder), archive).problems


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "archives"
    return h


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


# ── create ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_create_lays_out_the_environment_with_the_right_modes(home):
    out = make(home)
    f = home / "acme-archive"
    assert out["folder"] == str(f) and out["address"] == fake_derive(PHRASE)
    assert mode(f) == 0o700 and mode(f / "vault") == 0o700
    for p in (f / "vault" / "custodian.key", f / "environment.json", f / "acme-archive.sealed"):
        assert mode(p) == 0o600 and os.lstat(p).st_uid == os.geteuid()
    assert sorted(os.listdir(f)) == ["acme-archive.sealed", "environment.json", "vault"]
    assert C.check(str(f), "acme-archive").ok


def test_sidecar_meets_the_rooms_contract(home):
    out = make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    assert sc["schema"] == "mnem.environment/1" and sc["kind"] == "custodian-env"
    assert set(sc) == {"schema", "kind", "address", "archive", "folder", "last_seen", "package_fingerprint", "package"}
    assert sc["address"] == out["address"] and sc["archive"] == "acme-archive" and sc["folder"] == str(f)
    assert sc["package"] == "acme-archive.sealed"                                    # the file name beside it
    import re
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", sc["last_seen"])
    assert T.validate_sidecar(sc, "custodian-env") == []


def test_sidecar_fingerprint_equals_the_package_headers(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    hdr = SP.peek_header(SP.read_container(str(f / "acme-archive.sealed")))
    assert sc["package_fingerprint"] == hdr["package_fingerprint"] and hdr["kind"] == "custodian-env"


def test_sidecar_and_package_hold_no_key_and_only_the_key_file_holds_the_phrase(home):
    make(home)
    f = home / "acme-archive"
    needles = [PHRASE.encode(), *(w.encode() for w in PHRASE.split() if len(w) > 5)]
    holders = []
    for root, _d, files in os.walk(f):
        for n in files:
            data = open(os.path.join(root, n), "rb").read()
            if any(x in data for x in needles[:1]):
                holders.append(os.path.relpath(os.path.join(root, n), f))
    assert holders == ["vault/custodian.key"]               # the package is sealed; the sidecar is public
    sc = json.loads((f / "environment.json").read_text())
    assert not [k for k in sc if T._KEYISH.search(k)]


def test_create_refuses_a_second_environment_for_the_same_address(home):
    make(home)
    with pytest.raises(C.EnvError, match="same address|one environment per address"):
        make(home, archive="other-archive")
    assert os.listdir(home) == ["acme-archive"]


def test_create_refuses_an_existing_folder_and_leaves_it_alone(home):
    make(home)
    before = (home / "acme-archive" / "environment.json").read_bytes()
    with pytest.raises(C.EnvError, match="already exists"):
        make(home, phrase="another invented phrase four five six")
    assert (home / "acme-archive" / "environment.json").read_bytes() == before


def test_create_refuses_an_address_that_is_not_the_keys(home):
    with pytest.raises(C.EnvError, match="not the one this key belongs to"):
        make(home, address="5" + "A" * 47)
    assert not home.exists() or os.listdir(home) == []


def test_create_refuses_an_unnamed_or_invalid_archive(home):
    for bad in ("", "A", "../x", "a/b", "UPPER-case", None):
        with pytest.raises((C.EnvError, TypeError)):
            C.create(bad, PHRASE, PASS, home=str(home), derive=fake_derive, params=FAST, pbkdf2_iterations=C.PBKDF2_MIN)


def test_create_refuses_a_short_passphrase_and_leaves_nothing(home):
    with pytest.raises(C.EnvError):
        C.create("acme-archive", PHRASE, "short", home=str(home), derive=fake_derive, params=FAST)
    assert not (home / "acme-archive").exists()


def test_a_failure_part_way_leaves_nothing(home, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(C, "sidecar_for", boom)
    with pytest.raises(OSError):
        make(home)
    assert not (home / "acme-archive").exists()


def test_errors_never_carry_the_phrase(home):
    with pytest.raises(C.EnvError) as e:
        make(home, address="5" + "A" * 47)
    assert PHRASE not in str(e.value) and "invented test phrase" not in repr(e.value)


# ── the inner backup is the room's keyfile.js file ───────────────────────────────────────────────────────────

def test_backup_opens_with_its_password_and_not_without(home):
    b = C.make_backup(PHRASE, fake_derive(PHRASE), "acme-archive", "a ten char pw", iterations=C.PBKDF2_MIN)
    assert C.open_backup(b, "a ten char pw") == PHRASE
    with pytest.raises(C.EnvError):
        C.open_backup(b, "a wrong password")
    b2 = dict(b, address="5" + "B" * 47)                      # an edited header does not open (bound as the tag's AAD)
    with pytest.raises(C.EnvError):
        C.open_backup(b2, "a ten char pw")


@pytest.mark.skipif(shutil.which("node") is None or not os.environ.get("MNEM_READING_ROOM_DIR"), reason="node or the room")
def test_backup_opens_in_the_rooms_own_keyfile_js():
    """The cross-check that matters: the room's real keyfile.js decrypts what this module wrote."""
    b = C.make_backup(PHRASE, fake_derive(PHRASE), "acme-archive", "a ten char pw", iterations=C.PBKDF2_MIN)
    js = os.path.join(os.environ["MNEM_READING_ROOM_DIR"], "readingroom", "ui", "static", "keyfile.js")
    code = ("const k=require(process.argv[1]);const f=JSON.parse(process.argv[2]);"
            "k.decrypt(f,'a ten char pw').then(m=>console.log(m.sr25519_mnemonic===process.argv[3]?'MATCH':'DIFF'),"
            "e=>console.log('ERR'))")
    r = subprocess.run(["node", "-e", code, js, json.dumps(b), PHRASE], capture_output=True, text=True, timeout=60)
    assert r.stdout.strip() == "MATCH", r.stderr[-300:]


# ── restore ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_restore_recreates_the_same_address_with_the_same_package(home, tmp_path):
    out = make(home)
    pkg = home / "acme-archive" / "acme-archive.sealed"
    other = tmp_path / "newmachine"
    got = C.restore(str(pkg), PASS, home=str(other), derive=fake_derive)
    assert got["address"] == out["address"] and got["package_fingerprint"] == out["package_fingerprint"]
    f = other / "acme-archive"
    assert (f / "acme-archive.sealed").read_bytes() == pkg.read_bytes()             # byte for byte
    assert (f / "vault" / "custodian.key").read_bytes() == (home / "acme-archive" / "vault" / "custodian.key").read_bytes()
    assert mode(f) == 0o700 and mode(f / "vault") == 0o700 and mode(f / "vault" / "custodian.key") == 0o600
    assert C.check(str(f), "acme-archive").ok


def test_restore_with_a_wrong_passphrase_creates_nothing(home, tmp_path):
    make(home)
    other = tmp_path / "newmachine"
    with pytest.raises(C.EnvError, match="did not open"):
        C.restore(str(home / "acme-archive" / "acme-archive.sealed"), "a wrong passphrase!!", home=str(other), derive=fake_derive)
    assert not other.exists() or os.listdir(other) == []


def test_restore_of_a_tampered_package_creates_nothing(home, tmp_path):
    make(home)
    p = tmp_path / "t.sealed"
    doc = json.loads((home / "acme-archive" / "acme-archive.sealed").read_text())
    doc["created_at"] = "2020-01-01T00:00:00Z"
    p.write_text(json.dumps(doc))
    with pytest.raises(C.EnvError):
        C.restore(str(p), PASS, home=str(tmp_path / "n"), derive=fake_derive)
    assert not (tmp_path / "n").exists() or os.listdir(tmp_path / "n") == []


def test_restore_refuses_when_the_address_is_already_an_environment_here(home):
    make(home)
    with pytest.raises(C.EnvError, match="same address|one environment per address|already exists"):
        C.restore(str(home / "acme-archive" / "acme-archive.sealed"), PASS, home=str(home), derive=fake_derive)


def test_restore_refuses_a_package_whose_key_is_not_its_address(home, tmp_path):
    make(home)
    with pytest.raises(C.EnvError, match="does not belong"):
        C.restore(str(home / "acme-archive" / "acme-archive.sealed"), PASS, home=str(tmp_path / "n"),
                  derive=lambda ph: "5" + "Z" * 47)
    assert not (tmp_path / "n" / "acme-archive").exists()


def test_restore_refuses_a_symlinked_package(home, tmp_path):
    make(home)
    link = tmp_path / "l.sealed"
    link.symlink_to(home / "acme-archive" / "acme-archive.sealed")
    with pytest.raises(C.EnvError, match="not a plain file"):
        C.restore(str(link), PASS, home=str(tmp_path / "n"), derive=fake_derive)


def test_restore_of_a_package_of_another_kind_is_refused(home, tmp_path):
    out = make(home)
    opened = SP.open_package(SP.read_container(str(home / "acme-archive" / "acme-archive.sealed")), PASS, door="custodian-env")
    other = SP.seal("person-handover", {"handle": "x"}, opened.backup, PASS, params=FAST)
    p = tmp_path / "p.sealed"
    SP.write_container(str(p), other)
    with pytest.raises(C.EnvError, match="WrongDoor"):             # refused at the door, before anything is derived
        C.restore(str(p), PASS, home=str(tmp_path / "n"), derive=fake_derive)


def test_restore_for_another_archive_than_the_one_named_is_refused(home, tmp_path):
    make(home)
    with pytest.raises(C.EnvError, match="different archive"):
        C.restore(str(home / "acme-archive" / "acme-archive.sealed"), PASS, home=str(tmp_path / "n"),
                  archive="other-archive", derive=fake_derive)
    assert not (tmp_path / "n").exists() or os.listdir(tmp_path / "n") == []


def test_create_refuses_an_address_that_would_make_an_invalid_sidecar(home):
    with pytest.raises(C.EnvError, match="would not be valid"):
        C.create("acme-archive", PHRASE, PASS, home=str(home), derive=lambda ph: "short", params=FAST,
                 pbkdf2_iterations=C.PBKDF2_MIN)
    assert not (home / "acme-archive").exists()


def test_a_sidecar_may_carry_principal_book_and_genesis(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    sc.update({"principal_book": "book-1", "genesis": "0x" + "ab" * 32, "port": 8392})
    (f / "environment.json").write_text(json.dumps(sc))
    assert C.check(str(f), "acme-archive").ok


def test_backup_refuses_weak_settings(home):
    with pytest.raises(C.EnvError):
        C.make_backup(PHRASE, fake_derive(PHRASE), "acme-archive", "a ten char pw", iterations=1000)
    with pytest.raises(C.EnvError, match="at least 10"):
        C.make_backup(PHRASE, fake_derive(PHRASE), "acme-archive", "short", iterations=C.PBKDF2_MIN)
    b = C.make_backup(PHRASE, fake_derive(PHRASE), "acme-archive", "a ten char pw", iterations=C.PBKDF2_MIN)
    b["kdf"] = dict(b["kdf"], iterations=1000)                 # a header edited to cheapen the stretching is refused first
    with pytest.raises(C.EnvError, match="settings"):
        C.open_backup(b, "a ten char pw")


# ── check refusals ───────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("m", [0o755, 0o750, 0o770, 0o777])
def test_wrong_folder_mode_refused(home, m):
    make(home)
    os.chmod(home / "acme-archive", m)
    assert any("not 0700" in p for p in probs(home / "acme-archive"))


@pytest.mark.parametrize("m", [0o755, 0o750, 0o777])
def test_wrong_vault_mode_refused(home, m):
    make(home)
    os.chmod(home / "acme-archive" / "vault", m)
    assert any("vault/" in p for p in probs(home / "acme-archive"))


@pytest.mark.parametrize("m", [0o644, 0o640, 0o660, 0o666, 0o400, 0o700, 0o601, 0o604, 0o610, 0o602])
def test_wrong_key_file_mode_refused(home, m):
    make(home)
    os.chmod(home / "acme-archive" / "vault" / "custodian.key", m)
    assert any("is mode" in p and "not 0600" in p for p in probs(home / "acme-archive"))


def test_missing_key_file_refused(home):
    make(home)
    os.unlink(home / "acme-archive" / "vault" / "custodian.key")
    assert any("custodian.key is missing" in p for p in probs(home / "acme-archive"))


def test_a_symlinked_key_file_refused(home, tmp_path):
    make(home)
    k = home / "acme-archive" / "vault" / "custodian.key"
    t = tmp_path / "elsewhere"
    t.write_text("x")
    os.chmod(t, 0o600)
    os.unlink(k)
    k.symlink_to(t)
    assert any("symlink" in p for p in probs(home / "acme-archive"))


def test_a_symlinked_environment_folder_refused(home, tmp_path):
    make(home)
    link = tmp_path / "link"
    link.symlink_to(home / "acme-archive")
    assert any("symlink" in p for p in C.check(str(link), "acme-archive").problems)


def test_a_special_file_in_the_vault_refused(home):
    make(home)
    os.mkfifo(home / "acme-archive" / "vault" / "pipe", 0o600)
    assert any("not a plain file" in p for p in probs(home / "acme-archive"))


def test_a_hardlinked_vault_file_refused(home, tmp_path):
    make(home)
    os.link(home / "acme-archive" / "vault" / "custodian.key", tmp_path / "alias")
    assert any("hard link" in p for p in probs(home / "acme-archive"))


def test_a_symlinked_package_refused(home, tmp_path):
    make(home)
    p = home / "acme-archive" / "acme-archive.sealed"
    keep = tmp_path / "kept"
    shutil.move(p, keep)
    p.symlink_to(keep)
    assert any("package is not a plain file" in x for x in probs(home / "acme-archive"))


def test_a_sidecar_whose_fingerprint_differs_from_its_package_refused(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    sc["package_fingerprint"] = "cd" * 32
    (f / "environment.json").write_text(json.dumps(sc))
    assert any("does not match the backup package" in p for p in probs(f))


def test_a_swapped_package_is_noticed(home, tmp_path):
    """Another environment's package dropped in beside this sidecar: its header's fingerprint is not the sidecar's."""
    make(home)
    make(tmp_path / "b", archive="acme-archive", phrase="a second invented phrase seven eight nine")
    f = home / "acme-archive"
    shutil.copy(tmp_path / "b" / "acme-archive" / "acme-archive.sealed", f / "acme-archive.sealed")
    os.chmod(f / "acme-archive.sealed", 0o600)
    assert any("does not match the backup package" in p for p in probs(f))


def test_a_missing_package_refused(home):
    make(home)
    os.unlink(home / "acme-archive" / "acme-archive.sealed")
    assert any("package the sidecar names is missing" in p for p in probs(home / "acme-archive"))


def test_a_package_that_is_not_a_package_refused(home):
    make(home)
    p = home / "acme-archive" / "acme-archive.sealed"
    p.write_text("not a package")
    assert any("cannot be read as a sealed package" in x for x in probs(home / "acme-archive"))


def test_a_package_with_loose_mode_refused(home):
    make(home)
    os.chmod(home / "acme-archive" / "acme-archive.sealed", 0o644)
    assert any("package is not owner-only" in p for p in probs(home / "acme-archive"))


@pytest.mark.parametrize("text", ["{not json", "[]", "null", "", "{}"])
def test_a_malformed_sidecar_refused(home, text):
    make(home)
    (home / "acme-archive" / "environment.json").write_text(text)
    assert probs(home / "acme-archive")


def test_a_sidecar_with_key_material_refused_without_echoing_it(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    sc["address"] = "ab" * 32                                  # key-shaped (64 hex)
    sc["notes"] = PHRASE + " " + "word " * 12
    (f / "environment.json").write_text(json.dumps(sc))
    p = probs(f)
    assert p and not any("abab" in x or PHRASE in x or "notes" in x for x in p)


def test_a_sidecar_of_the_wrong_kind_or_schema_refused(home):
    make(home)
    f = home / "acme-archive"
    for over in ({"kind": "tenant"}, {"schema": "mnem.tenant-environment/1"}, {"kind": "agent"}):
        sc = json.loads((f / "environment.json").read_text())
        sc.update(over)
        (f / "environment.json").write_text(json.dumps(sc))
        assert probs(f)
        make_back = json.loads((f / "environment.json").read_text())
        make_back.update({"kind": "custodian-env", "schema": "mnem.environment/1"})
        (f / "environment.json").write_text(json.dumps(make_back))
    assert C.check(str(f), "acme-archive").ok


def test_a_custodian_sidecar_may_not_carry_a_tenant_url(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    sc["tenant_url"] = "https://console.example.org"
    (f / "environment.json").write_text(json.dumps(sc))
    assert probs(f)


def test_a_sidecar_naming_another_archive_or_folder_refused(home):
    make(home)
    f = home / "acme-archive"
    assert any("different archive" in p for p in probs(f, "another-archive"))
    sc = json.loads((f / "environment.json").read_text())
    sc["folder"] = str(home / "elsewhere")
    (f / "environment.json").write_text(json.dumps(sc))
    assert any("different folder" in p for p in probs(f))


def test_a_second_environment_for_the_same_address_is_flagged_by_check(home):
    make(home)
    shutil.copytree(home / "acme-archive", home / "copy-archive", symlinks=True)
    sc = json.loads((home / "copy-archive" / "environment.json").read_text())
    sc["archive"], sc["folder"] = "copy-archive", str(home / "copy-archive")
    (home / "copy-archive" / "environment.json").write_text(json.dumps(sc))
    assert any("same address" in p for p in probs(home / "acme-archive"))
    assert any("same address" in p for p in probs(home / "copy-archive", "copy-archive"))


def test_the_tenant_check_is_unchanged_for_the_default_kind(home):
    make(home)
    rep = T.check(str(home / "acme-archive"), "acme-archive")          # kind defaults to tenant: a custodian file is refused
    assert not rep.ok and any("kind must be 'tenant'" in p for p in rep.problems)


# ── list / resolve ───────────────────────────────────────────────────────────────────────────────────────────

def test_listing_shows_each_environment_without_any_key(home):
    make(home)
    make(home, archive="beta-archive", phrase="a second invented phrase seven eight nine")
    rows = C.listing(str(home))
    assert [r["archive"] for r in rows] == ["acme-archive", "beta-archive"] and all(r["ok"] for r in rows)
    assert all(r["kind"] == "custodian-env" and r["last_seen"] for r in rows)
    assert PHRASE not in json.dumps(rows)


def test_listing_marks_a_broken_environment_not_ok(home):
    make(home)
    os.chmod(home / "acme-archive" / "vault" / "custodian.key", 0o644)
    r = C.listing(str(home))[0]
    assert not r["ok"] and r["problems"]


def test_listing_shows_a_symlinked_folder_as_refused(home, tmp_path):
    home.mkdir()
    (tmp_path / "t").mkdir()
    (home / "linked-archive").symlink_to(tmp_path / "t")
    r = C.listing(str(home))
    assert len(r) == 1 and not r[0]["ok"]


def test_listing_an_empty_or_missing_home_is_empty(home):
    assert C.listing(str(home)) == []


def test_resolve_with_more_than_one_environment_and_none_named_is_refused(home):
    make(home)
    make(home, archive="beta-archive", phrase="a second invented phrase seven eight nine")
    with pytest.raises(C.EnvError, match="more than one"):
        C.resolve(None, str(home))
    assert C.resolve("beta-archive", str(home)).endswith("beta-archive")


def test_resolve_with_one_environment_picks_it_and_with_none_refuses(home):
    with pytest.raises(C.EnvError, match="no environment"):
        C.resolve(None, str(home))
    make(home)
    assert C.resolve(None, str(home)).endswith("acme-archive")


# ── delete ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_delete_removes_everything_and_leaves_no_trace_of_the_key(home):
    make(home)
    (home / "acme-archive" / "runs").mkdir()
    (home / "acme-archive" / "runs" / "x.json").write_text("{}")
    C.delete("acme-archive", home=str(home), confirm="acme-archive")
    assert os.listdir(home) == []
    for root, _d, files in os.walk(home):                       # the scan test: no file remains anywhere under the home
        assert files == []


def test_delete_needs_the_name_again(home):
    make(home)
    with pytest.raises(C.EnvError, match="again"):
        C.delete("acme-archive", home=str(home), confirm="")
    with pytest.raises(C.EnvError):
        C.delete("acme-archive", home=str(home), confirm="other")
    assert C.check(str(home / "acme-archive"), "acme-archive").ok


def test_delete_refuses_a_folder_that_is_not_an_environment(home):
    (home / "plain-folder").mkdir(parents=True)
    (home / "plain-folder" / "important.txt").write_text("keep")
    with pytest.raises(C.EnvError, match="not the custodian environment"):
        C.delete("plain-folder", home=str(home), confirm="plain-folder")
    assert (home / "plain-folder" / "important.txt").exists()


def test_delete_refuses_a_symlink_and_does_not_follow_it(home, tmp_path):
    make(home)
    target = tmp_path / "t"
    shutil.copytree(home / "acme-archive", target, symlinks=True)
    shutil.rmtree(home / "acme-archive")
    (home / "acme-archive").symlink_to(target)
    with pytest.raises(C.EnvError, match="not a plain"):
        C.delete("acme-archive", home=str(home), confirm="acme-archive")
    assert (target / "environment.json").exists()


def test_delete_refuses_another_kind_of_environment(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    sc["kind"] = "person"
    (f / "environment.json").write_text(json.dumps(sc))
    with pytest.raises(C.EnvError):
        C.delete("acme-archive", home=str(home), confirm="acme-archive")
    assert f.exists()


def test_delete_then_restore_recreates_the_same_address(home, tmp_path):
    out = make(home)
    keep = tmp_path / "backup.sealed"
    shutil.copy(home / "acme-archive" / "acme-archive.sealed", keep)
    C.delete("acme-archive", home=str(home), confirm="acme-archive")
    got = C.restore(str(keep), PASS, home=str(home), derive=fake_derive)
    assert got["address"] == out["address"] and C.check(got["folder"], "acme-archive").ok


# ── cli ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_cli_list_and_check_and_refusals(home, capsys):
    make(home)
    assert C.main(["--home", str(home), "list"]) == 0
    assert PHRASE not in capsys.readouterr().out
    assert C.main(["--home", str(home), "check", "acme-archive"]) == 0
    os.chmod(home / "acme-archive", 0o755)
    assert C.main(["--home", str(home), "check", "acme-archive"]) == 1
    assert "REFUSED" in capsys.readouterr().out
    assert C.main(["--home", str(home), "delete", "acme-archive"]) == 1          # no --confirm


def test_the_room_package_is_required_not_copied(monkeypatch):
    monkeypatch.setattr(C.importlib, "import_module", lambda n: (_ for _ in ()).throw(ImportError()))
    monkeypatch.delenv("MNEM_READING_ROOM_DIR", raising=False)
    monkeypatch.delitem(__import__("sys").modules, C._PRIVATE_NAME, raising=False)
    with pytest.raises(C.EnvError, match="not available"):
        C.sealed_package()


# ── review round 1 ───────────────────────────────────────────────────────────────────────────────────────────

def test_the_room_is_loaded_by_file_and_its_root_is_never_put_on_sys_path():
    import sys
    root = os.environ.get("MNEM_READING_ROOM_DIR")
    assert SP is not None and (root is None or root not in sys.path)
    import tests.test_sa4_tenantenv                      # the archivist's own `tests` package still resolves
    assert tests.test_sa4_tenantenv.__file__.startswith(os.path.dirname(os.path.dirname(__file__)))


def test_a_set_room_variable_must_give_a_usable_room():
    if os.environ.get("MNEM_READING_ROOM_DIR"):
        assert hasattr(C.sealed_package(), "peek_header")
    else:
        pytest.skip("MNEM_READING_ROOM_DIR is not set")


def test_a_missing_room_is_said_so_by_check_not_called_a_bad_package(home, monkeypatch):
    make(home)
    def gone():
        raise C.EnvError("the Reading Room's sealed package code is not available")
    monkeypatch.setattr(C, "sealed_package", gone)
    p = probs(home / "acme-archive")
    assert any("not available" in x for x in p) and not any("cannot be read as a sealed package" in x for x in p)


def test_a_fingerprint_with_no_package_field_is_still_compared(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    del sc["package"]
    sc["package_fingerprint"] = "ab" * 32
    (f / "environment.json").write_text(json.dumps(sc))
    assert any("does not match the backup package" in x for x in probs(f))
    sc["package_fingerprint"] = SP.peek_header(SP.read_container(str(f / "acme-archive.sealed")))["package_fingerprint"]
    (f / "environment.json").write_text(json.dumps(sc))
    assert C.check(str(f), "acme-archive").ok
    os.unlink(f / "acme-archive.sealed")
    assert any("missing" in x for x in probs(f))


def test_a_hardlinked_package_refused(home, tmp_path):
    make(home)
    os.link(home / "acme-archive" / "acme-archive.sealed", tmp_path / "alias")
    assert any("one link" in x for x in probs(home / "acme-archive"))


def test_the_light_sidecar_read_refuses_a_hardlinked_file(home, tmp_path):
    make(home)
    f = home / "acme-archive"
    assert C._read_sidecar_light(str(f)) is not None
    os.link(f / "environment.json", tmp_path / "alias")
    assert C._read_sidecar_light(str(f)) is None


def test_the_light_sidecar_read_refuses_a_swap_between_lstat_and_open(home, monkeypatch):
    make(home)
    f = home / "acme-archive"
    real = os.lstat
    state = {"n": 0}

    def lstat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p).endswith("environment.json") and state["n"] == 0:
            state["n"] = 1
            t = str(p) + ".new"
            open(t, "w").write("{}")
            os.chmod(t, 0o600)
            os.replace(t, p)
        return st
    monkeypatch.setattr(C.os, "lstat", lstat)
    assert C._read_sidecar_light(str(f)) is None


def test_vault_entries_are_counted_not_named(home):
    make(home)
    v = home / "acme-archive" / "vault"
    names = ["ab" * 32, "cd" * 32]
    for n in names:
        (v / n).write_text("x")
        os.chmod(v / n, 0o644)
    p = probs(home / "acme-archive")
    text = json.dumps(p) + json.dumps(C.listing(str(home)))
    assert not any(n in text for n in names)
    assert any("(x2)" in x for x in p)


def test_a_symlink_and_a_sub_folder_in_the_vault_are_refused_without_names(home):
    make(home)
    v = home / "acme-archive" / "vault"
    (v / "secretname-sub").mkdir()
    os.chmod(v / "secretname-sub", 0o755)
    (v / "secretname-link").symlink_to(v / "custodian.key")
    p = probs(home / "acme-archive")
    assert any("symlink" in x for x in p) and any("mode 0755" in x for x in p) and "secretname" not in json.dumps(p)


def test_restore_refuses_a_package_swapped_between_lstat_and_open(home, tmp_path, monkeypatch):
    make(home)
    pkg = str(home / "acme-archive" / "acme-archive.sealed")
    real = os.lstat
    state = {"n": 0}

    def lstat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p) == pkg and state["n"] == 0:
            state["n"] = 1
            t = pkg + ".new"
            shutil.copy(pkg, t)
            os.replace(t, pkg)                   # same bytes, another inode
        return st
    monkeypatch.setattr(C.os, "lstat", lstat)
    with pytest.raises(C.EnvError, match="changed while it was opened"):
        C.restore(pkg, PASS, home=str(tmp_path / "n"), derive=fake_derive)
    assert not (tmp_path / "n" / "acme-archive").exists()


# ── review round 2 ───────────────────────────────────────────────────────────────────────────────────────────

def test_the_key_is_never_written_under_the_environments_own_name(home, monkeypatch):
    """The environment is built in a sibling `.partial-` folder and renamed into place: while the key is being written the
    final name does not exist yet."""
    seen = []
    real = C._write_new

    def spy(path, data):
        seen.append((os.path.basename(path), os.path.lexists(home / "acme-archive"), os.path.basename(os.path.dirname(
            os.path.dirname(path)) if path.endswith(C.KEY_FILE) else os.path.dirname(path))))
        return real(path, data)
    monkeypatch.setattr(C, "_write_new", spy)
    make(home)
    assert [s[0] for s in seen] == ["custodian.key", "acme-archive.sealed", "environment.json"]
    assert not any(s[1] for s in seen)                                    # the final folder appears only at the rename
    assert all(s[2].startswith(".acme-archive.partial-") for s in seen)
    assert os.listdir(home) == ["acme-archive"] and C.check(str(home / "acme-archive"), "acme-archive").ok


KILL_SCRIPT = r"""
import os, sys, hashlib
from arann import custenv as C
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
def fake_derive(phrase):
    d = hashlib.sha256(phrase.encode()).digest()
    return "5" + "".join(B58[b % 58] for b in d[:31]) + "".join(B58[b % 58] for b in d[:16])
real = C._write_new
def write(path, data):
    real(path, data)
    if path.endswith(sys.argv[2]):
        os._exit(9)                                    # killed right after this file was written
C._write_new = write
C.create("acme-archive", "invented test phrase one two three", "an invented package passphrase", home=sys.argv[1],
         derive=fake_derive, params={"memory_kib": 65536, "iterations": 2, "lanes": 1}, pbkdf2_iterations=C.PBKDF2_MIN)
"""


@pytest.mark.parametrize("after", ["custodian.key", "environment.json"])
def test_a_kill_part_way_leaves_no_half_environment_and_blocks_nothing(home, tmp_path, after):
    script = tmp_path / "kill.py"
    script.write_text(KILL_SCRIPT)
    pkg_parent = os.path.dirname(os.path.dirname(C.__file__))  # ship-closure: optional (the arann package folder itself, found from the imported module)
    r = subprocess.run([__import__("sys").executable, str(script), str(home), after], capture_output=True, text=True,
                       timeout=120, env={**os.environ, "PYTHONPATH": os.pathsep.join(
                           [pkg_parent, os.environ.get("PYTHONPATH", "")])})
    assert r.returncode == 9, r.stderr[-500:]
    assert not (home / "acme-archive").exists()                             # the name never holds a half environment
    left = C.partial_leftovers(str(home), "acme-archive")
    assert len(left) == 1 and os.path.basename(left[0]).startswith(".acme-archive.partial-")
    rows = C.listing(str(home))                                             # list reports the leftover, not ok
    assert len(rows) == 1 and rows[0]["partial"] and not rows[0]["ok"] and "interrupted" in rows[0]["problems"][0]
    assert C.environment_folders(str(home)) == []                           # never taken for an environment
    rep = C.check(str(home / "acme-archive"), "acme-archive")
    assert not rep.ok and any("interrupted" in w for w in rep.warnings)
    out = make(home)                                                        # create is not blocked by the leftover
    assert C.check(out["folder"], "acme-archive").ok
    assert any("interrupted" in w for w in C.check(out["folder"], "acme-archive").warnings)
    C.delete("acme-archive", home=str(home), confirm="acme-archive")         # delete removes the leftover too
    assert os.listdir(home) == []


def test_delete_removes_a_leftover_even_with_no_environment(home):
    home.mkdir()
    p = home / ".acme-archive.partial-0123456789abcdef"
    (p / "vault").mkdir(parents=True)
    (p / "vault" / "custodian.key").write_text("x")
    assert any(r.get("partial") for r in C.listing(str(home)))
    C.delete("acme-archive", home=str(home), confirm="acme-archive")
    assert os.listdir(home) == []
    with pytest.raises(C.EnvError, match="no environment of that name"):
        C.delete("acme-archive", home=str(home), confirm="acme-archive")


def test_delete_leaves_another_archives_leftover_alone(home):
    make(home)
    other = home / ".beta-archive.partial-0123456789abcdef"
    other.mkdir()
    C.delete("acme-archive", home=str(home), confirm="acme-archive")
    assert os.listdir(home) == [other.name]


def test_a_folder_appearing_under_the_name_before_the_rename_is_not_replaced(home, monkeypatch):
    """rename() would silently replace an EMPTY folder of that name: the build refuses instead and leaves nothing of its own."""
    real = C._write_new

    def write(path, data):
        real(path, data)
        if path.endswith("environment.json"):
            os.mkdir(home / "acme-archive", 0o700)                        # someone made the name meanwhile (empty)
    monkeypatch.setattr(C, "_write_new", write)
    with pytest.raises(C.EnvError, match="already exists"):
        make(home)
    assert os.listdir(home) == ["acme-archive"] and os.listdir(home / "acme-archive") == []


def _repeat(f, field_text):
    raw = (f / "environment.json").read_text().rstrip()
    assert raw.endswith("}")
    (f / "environment.json").write_text(raw[:-1] + ", " + field_text + "}")


def test_a_sidecar_naming_a_field_twice_is_refused(home):
    make(home)
    f = home / "acme-archive"
    sc = json.loads((f / "environment.json").read_text())
    _repeat(f, json.dumps("archive") + ": " + json.dumps(sc["archive"]))   # even the same value twice
    p = probs(f)
    assert any("more than once" in x for x in p)
    assert C._read_sidecar_light(str(f)) is None


def test_a_repeated_field_cannot_hide_a_second_value_from_the_light_read(home):
    """Last-wins JSON would let the light read and a second parser see different addresses."""
    make(home)
    f = home / "acme-archive"
    _repeat(f, json.dumps("address") + ": " + json.dumps("5" + "Q" * 47))
    assert C._read_sidecar_light(str(f)) is None and C.folders_with_address("5" + "Q" * 47, str(home)) == []
    assert not C.check(str(f), "acme-archive").ok


def test_a_tenant_sidecar_naming_a_field_twice_is_refused():
    with pytest.raises(T.RepeatedField):
        json.loads('{"a": 1, "a": 1}', object_pairs_hook=T.no_repeated_fields)


def test_a_package_of_another_kind_beside_the_sidecar_is_refused(home):
    """Its fingerprint may be copied into the sidecar, but the header's kind is not custodian-env."""
    make(home)
    f = home / "acme-archive"
    pkg = f / "acme-archive.sealed"
    opened = SP.open_package(SP.read_container(str(pkg)), PASS, door="custodian-env")
    other = SP.seal("person-handover", {"handle": "x"}, opened.backup, PASS, params=FAST)
    os.unlink(pkg)
    SP.write_container(str(pkg), other)
    os.chmod(pkg, 0o600)
    sc = json.loads((f / "environment.json").read_text())
    sc["package_fingerprint"] = SP.peek_header(other)["package_fingerprint"]
    (f / "environment.json").write_text(json.dumps(sc))
    assert any("not a custodian-env package" in x for x in probs(f))


def test_the_light_read_refuses_a_file_that_had_a_second_link_when_looked_at(home, tmp_path, monkeypatch):
    """lstat saw two links; the alias is gone by the open. The file is still refused (the lstat rule, not only the fstat one)."""
    make(home)
    f = home / "acme-archive"
    alias = tmp_path / "alias"
    os.link(f / "environment.json", alias)
    real = os.lstat

    def lstat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p).endswith("environment.json") and alias.exists():
            os.unlink(alias)
        return st
    monkeypatch.setattr(C.os, "lstat", lstat)
    assert C._read_sidecar_light(str(f)) is None


def test_a_fifo_swapped_in_for_the_sidecar_does_not_hang_the_check(home, monkeypatch):
    import threading
    make(home)
    f = home / "acme-archive"
    sc_path = str(f / "environment.json")
    real = os.lstat
    state = {"done": False}

    def lstat(p, *a, **k):
        st = real(p, *a, **k)
        if str(p) == sc_path and not state["done"] and stat.S_ISREG(st.st_mode):
            state["done"] = True
            os.unlink(p)
            os.mkfifo(p, 0o600)
        return st
    monkeypatch.setattr(T.os, "lstat", lstat)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("rep", T.check(str(f), "acme-archive", kind="custodian-env")),
                         daemon=True)
    t.start()
    t.join(10)
    hung = t.is_alive()
    if hung:                                                   # unblock the stuck open so the run can go on
        with contextlib.suppress(OSError):
            os.close(os.open(sc_path, os.O_WRONLY | os.O_NONBLOCK))
        t.join(5)
    assert not hung, "the check blocked opening a FIFO"
    assert not out["rep"].ok

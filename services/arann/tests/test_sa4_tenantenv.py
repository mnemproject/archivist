"""SA4: the tenant-kind environment.json and the stat-only check. Temp folders, invented values, no key anywhere."""
import builtins
import json
import os
import re

import pytest

from arann import tenantenv as T

ADDR = "5" + "F" * 47            # an invented ss58-shaped string (48 chars)
FP = "ab" * 32


def sidecar(_folder, **over):
    sc = {"schema": T.SCHEMA, "kind": "tenant", "address": ADDR, "archive": "acme-archive", "folder": str(_folder),
          "port": 8392, "tenant_url": "https://console.example.org", "principal_book": None, "genesis": None,
          "last_seen": "2026-12-14T08:00:00Z", "package_fingerprint": FP}
    sc.update(over)
    return {k: v for k, v in sc.items() if v is not ...}


def make_env(tmp_path, name="acme-archive", **over):
    f = tmp_path / name
    (f / "vault").mkdir(parents=True)
    os.chmod(f, 0o700)
    os.chmod(f / "vault", 0o700)
    key = f / "vault" / "invented.bin"
    key.write_bytes(b"not-a-real-key-just-bytes")
    os.chmod(key, 0o600)
    sp = f / "environment.json"
    sp.write_text(json.dumps(sidecar(f, **{"archive": name, **over})))
    os.chmod(sp, 0o600)
    return f


def probs(f, archive="acme-archive", **kw):
    return T.check(str(f), archive, **kw).problems


def test_good_environment_passes(tmp_path):
    rep = T.check(str(make_env(tmp_path)), "acme-archive")
    assert rep.ok and rep.problems == [] and rep.warnings == []
    assert T.require_ok(str(make_env(tmp_path, "other-arch")), "other-arch")["archive"] == "other-arch"


def test_missing_folder_refused(tmp_path):
    assert probs(tmp_path / "nope") == ["the environment folder does not exist"]


def test_folder_file_not_folder_refused(tmp_path):
    p = tmp_path / "x"
    p.write_text("")
    assert "not a folder" in probs(p)[0]


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o701, 0o500, 0o777])
def test_folder_mode_must_be_exactly_0700(tmp_path, mode):
    f = make_env(tmp_path)
    os.chmod(f, mode)
    try:
        assert any("not 0700" in p and "environment folder" in p for p in probs(f))
    finally:
        os.chmod(f, 0o700)


def test_symlink_folder_refused(tmp_path):
    f = make_env(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(f)
    assert probs(link) == ["the environment folder is a symlink"]


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o400, 0o700, 0o666])
def test_vault_file_must_be_exactly_0600(tmp_path, mode):
    f = make_env(tmp_path)
    os.chmod(f / "vault" / "invented.bin", mode)
    assert any("vault/invented.bin" in p and "not 0600" in p for p in probs(f))


def test_nested_vault_file_and_folder_checked(tmp_path):
    f = make_env(tmp_path)
    d = f / "vault" / "sub"
    d.mkdir()
    os.chmod(d, 0o755)
    inner = d / "k"
    inner.write_text("x")
    os.chmod(inner, 0o644)
    ps = probs(f)
    assert any("vault/sub/ is mode 0755" in p for p in ps) and any("vault/sub/k is mode 0644" in p for p in ps)


def test_vault_symlink_file_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "vault" / "link").symlink_to(f / "vault" / "invented.bin")
    assert any("vault/link is a symlink" in p for p in probs(f))


def test_vault_missing_refused(tmp_path):
    f = make_env(tmp_path)
    os.unlink(f / "vault" / "invented.bin")
    os.rmdir(f / "vault")
    assert probs(f) == ["vault/ is missing"]


def test_vault_folder_mode_refused(tmp_path):
    f = make_env(tmp_path)
    os.chmod(f / "vault", 0o750)
    assert any(p.startswith("vault/ is mode 0750") for p in probs(f))


def test_vault_symlink_refused(tmp_path):
    f = make_env(tmp_path)
    os.unlink(f / "vault" / "invented.bin")
    os.rmdir(f / "vault")
    (tmp_path / "elsewhere").mkdir()
    (f / "vault").symlink_to(tmp_path / "elsewhere")
    assert probs(f) == ["vault/ is not a plain folder"]


def test_required_vault_file_present_and_absent(tmp_path):
    f = make_env(tmp_path)
    assert probs(f, require_vault_file="invented.bin") == []
    assert probs(f, require_vault_file="absent.bin") == ["vault/absent.bin is missing"]
    assert "not a plain name" in probs(f, require_vault_file="../environment.json")[0]


def test_missing_sidecar_refused(tmp_path):
    f = make_env(tmp_path)
    os.unlink(f / "environment.json")
    assert probs(f) == ["environment.json is missing"]


def test_sidecar_mode_refused(tmp_path):
    f = make_env(tmp_path)
    os.chmod(f / "environment.json", 0o644)
    assert any("environment.json is mode 0644" in p for p in probs(f))


def test_sidecar_not_json_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text("{nope")
    assert probs(f) == ["environment.json cannot be read as JSON"]


def test_sidecar_not_object_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text("[1]")
    assert probs(f) == ["environment.json is not a JSON object"]


@pytest.mark.parametrize("field", ["mnemonic", "seed", "secret", "private_key", "api_key", "token", "password",
                                   "passphrase", "key", "vault_key", "keyring", "credential", "sr25519_phrase", "enc-key", "private",
                                   "apikey", "vaultkey", "MNEMONIC", "Seed", "PassPhrase", "recovery_words", "grant", "Credentials"])
def test_key_field_in_sidecar_refused_by_name_not_value(tmp_path, field):
    f = make_env(tmp_path)
    sc = sidecar(f, **{field: "INVENTED-VALUE-123"})
    (f / "environment.json").write_text(json.dumps(sc))
    ps = probs(f)
    assert any(p.startswith("the sidecar has key material") and "(its name)" in p for p in ps)
    assert not any("INVENTED-VALUE-123" in p for p in ps)                      # never echoes a value
    assert any(re.search(r"at: field #\d+ \(its name\)$", p) for p in ps)        # a planted name is given by position only


def test_nested_key_field_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(json.dumps(sidecar(f, principal_book={"signer": {"seed": "x"}})))
    ps = probs(f)
    assert any("principal_book must be a single value" in p for p in ps)
    assert not any("seed" in p or "signer" in p for p in ps)


def test_unknown_field_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(json.dumps(sidecar(f, colour="red")))
    ps = probs(f)
    assert len(ps) == 1 and re.fullmatch(r"unknown field #\d+", ps[0]) and "colour" not in ps[0]


@pytest.mark.parametrize("field", ["schema", "kind", "address", "archive", "folder", "tenant_url", "last_seen",
                                   "package_fingerprint"])
def test_each_required_field_missing_refused(tmp_path, field):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(json.dumps(sidecar(f, **{field: ...})))
    assert f"missing field {field!r}" in probs(f)


def test_fingerprint_field_must_be_present_but_null_only_warns(tmp_path):
    f = make_env(tmp_path, package_fingerprint=None)
    rep = T.check(str(f), "acme-archive")
    assert rep.ok and len(rep.warnings) == 1 and "package_fingerprint is null" in rep.warnings[0]


@pytest.mark.parametrize("bad", ["abc", "AB" * 32, "ab" * 31, "zz" * 32, 5, "", "ab" * 32 + "c", "x" + "ab" * 32])
def test_fingerprint_shape_refused(tmp_path, bad):
    assert any("package_fingerprint must be 64" in p for p in probs(make_env(tmp_path, package_fingerprint=bad)))


def test_fingerprint_must_match_backup_header(tmp_path):
    f = make_env(tmp_path)
    assert probs(f, package_fingerprint=FP) == []
    assert any("does not match the backup package" in p for p in probs(f, package_fingerprint="cd" * 32))


def test_null_fingerprint_with_a_header_to_compare_is_a_mismatch(tmp_path):
    f = make_env(tmp_path, package_fingerprint=None)
    assert any("does not match" in p for p in probs(f, package_fingerprint=FP))


@pytest.mark.parametrize("url", ["http://console.example.org", "ftp://x.example.org", "console.example.org",
                                 "https://", "https://user:pw@console.example.org", "https://console.example.org/?a=1",
                                 "https://console.example.org/#x", "HTTP://console.example.org", 7, None])
def test_url_must_be_plain_https(tmp_path, url):
    assert any(p.startswith("tenant_url") for p in probs(make_env(tmp_path, tenant_url=url)))


def test_url_user_only_refused(tmp_path):
    assert any("user or password" in p for p in probs(make_env(tmp_path, tenant_url="https://bob@console.example.org")))


def test_https_url_with_a_path_and_port_is_fine(tmp_path):
    assert probs(make_env(tmp_path, tenant_url="https://console.example.org:8443/tenant")) == []


@pytest.mark.parametrize("field,bad", [
    ("address", "not-an-address"), ("address", 5), ("address", ADDR + "!"), ("address", "!" + ADDR), ("archive", "Bad Name"), ("archive", "x"), ("port", 0),
    ("port", 70000), ("port", 65536), ("port", "8392"), ("port", True), ("genesis", "0xabc"), ("genesis", "ab" * 32),
    ("last_seen", "yesterday"), ("last_seen", 5), ("principal_book", ""), ("principal_book", 7),
    ("schema", "mnem.other/1"), ("schema", 1), ("schema", None), ("schema", "mnem.agent-environment/1"), ("kind", "custodian-env"), ("kind", "agent")])
def test_field_shapes_refused(tmp_path, field, bad):
    assert probs(make_env(tmp_path, **{field: bad}), archive="acme-archive" if field != "archive" else None)


def test_optional_fields_accept_real_shapes(tmp_path):
    f = make_env(tmp_path, principal_book="book-0001", genesis="0x" + "ab" * 32, last_seen=None)
    assert probs(f) == []


def test_sidecar_naming_another_archive_refused(tmp_path):
    f = make_env(tmp_path)
    assert probs(f, archive="other-archive") == ["the sidecar names a different archive than this run's"]


def test_sidecar_naming_another_folder_refused(tmp_path):
    f = make_env(tmp_path, folder=str(tmp_path / "elsewhere"))
    assert "the sidecar names a different folder than this one" in probs(f)


@pytest.mark.parametrize("folder", ["relative/dir", "/a/../b", 5])
def test_sidecar_folder_shape_refused(tmp_path, folder):
    assert any(p.startswith("folder must be") for p in probs(make_env(tmp_path, folder=folder)))


@pytest.mark.parametrize("archive", [None, "", "Bad", "x", "a b", "../x"])
def test_run_without_a_named_archive_refused(tmp_path, archive):
    f = make_env(tmp_path)
    with pytest.raises(T.EnvCheckError, match="must be named"):
        T.require_ok(str(f), archive)


def test_require_ok_raises_naming_every_problem(tmp_path):
    f = make_env(tmp_path)
    os.chmod(f, 0o755)
    os.chmod(f / "vault" / "invented.bin", 0o644)
    try:
        with pytest.raises(T.EnvCheckError) as e:
            T.require_ok(str(f), "acme-archive")
        assert "not 0700" in str(e.value) and "not 0600" in str(e.value)
    finally:
        os.chmod(f, 0o700)


def test_check_never_opens_a_vault_file(tmp_path, monkeypatch):
    f = make_env(tmp_path)
    seen = []
    real = builtins.open

    def spy(path, *a, **k):
        seen.append(os.fspath(path))
        return real(path, *a, **k)
    monkeypatch.setattr(builtins, "open", spy)
    real_os_open = os.open

    def spy_os(path, flags, *a, **k):
        seen.append(os.fspath(path))
        assert flags & os.O_NOFOLLOW and not flags & (os.O_WRONLY | os.O_RDWR)
        return real_os_open(path, flags, *a, **k)
    monkeypatch.setattr(os, "open", spy_os)
    assert T.check(str(f), "acme-archive", require_vault_file="invented.bin").ok
    assert seen == [str(f / "environment.json")]


def test_validate_sidecar_is_pure_and_accepts_the_good_shape(tmp_path):
    assert T.validate_sidecar(sidecar(tmp_path / "acme-archive")) == []


def test_cli_exit_codes(tmp_path, capsys):
    f = make_env(tmp_path)
    assert T.main([str(f), "--archive", "acme-archive"]) == 0
    os.chmod(f, 0o755)
    try:
        assert T.main([str(f), "--archive", "acme-archive"]) == 1
        assert "REFUSED" in capsys.readouterr().out
        capsys.readouterr()
        assert T.main([str(f), "--archive", "BAD NAME"]) == 1
        assert "must be named" in capsys.readouterr().out
    finally:
        os.chmod(f, 0o700)


def test_compatible_with_the_sealed_package_header_name():
    """The Reading Room's peek_header returns `package_fingerprint` (sha256 hex, 64): the sidecar field is that name."""
    assert "package_fingerprint" in T.FIELDS and "manifest_fingerprint" not in T.FIELDS
    assert "schema" in T.FIELDS and "schema_version" not in T.FIELDS and T.SCHEMA == "mnem.tenant-environment/1"
    assert T.validate_sidecar({**sidecar("/x/acme-archive"), "package_fingerprint": "0" * 64}) == []


def test_nested_key_field_inside_a_list_refused(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(json.dumps(sidecar(f, principal_book=[{"x": 1}, {"mnemonic": "y"}])))
    ps = probs(f)
    assert any("principal_book must be a single value" in p for p in ps)
    assert not any("mnemonic" in p for p in ps)


def test_a_key_field_is_reported_once_as_a_key_not_as_unknown(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(json.dumps(sidecar(f, seed="INVENTED")))
    ps = probs(f)
    assert len(ps) == 1 and ps[0].startswith("the sidecar has key material")


def test_non_string_url_says_so(tmp_path):
    assert probs(make_env(tmp_path, tenant_url=7)) == ["tenant_url must be a string"]


@pytest.mark.parametrize("mode", [0o700, 0o640, 0o444])
def test_sidecar_must_not_be_executable_or_group_readable(tmp_path, mode):
    f = make_env(tmp_path)
    os.chmod(f / "environment.json", mode)
    assert any("environment.json is mode" in p for p in probs(f))


def test_sidecar_0400_is_fine(tmp_path):
    f = make_env(tmp_path)
    os.chmod(f / "environment.json", 0o400)
    assert probs(f) == []


def test_sidecar_that_is_a_folder_refused(tmp_path):
    f = make_env(tmp_path)
    os.unlink(f / "environment.json")
    (f / "environment.json").mkdir()
    assert "environment.json is not a plain file" in probs(f)


def test_sidecar_symlink_is_not_followed(tmp_path):
    f = make_env(tmp_path)
    real = tmp_path / "real.json"
    real.write_text((f / "environment.json").read_text())
    os.chmod(real, 0o600)
    os.unlink(f / "environment.json")
    (f / "environment.json").symlink_to(real)
    assert "environment.json is not a plain file" in probs(f)


def test_owner_is_checked(tmp_path, monkeypatch):
    f = make_env(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(f).st_uid + 1)
    ps = probs(f)
    assert "the environment folder is not owned by this user" in ps
    assert any("vault/ is mode 0700, not 0700 (or not ours)" in p for p in ps)
    assert any("vault/invented.bin is mode 0600, not 0600 (or not ours)" in p for p in ps)


def test_vault_walk_does_not_follow_a_symlinked_folder(tmp_path):
    f = make_env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "loose").write_text("x")
    os.chmod(outside / "loose", 0o644)
    (f / "vault" / "linkdir").symlink_to(outside)
    assert probs(f) == ["vault/linkdir is a symlink"]


def test_vault_fifo_refused(tmp_path):
    f = make_env(tmp_path)
    os.mkfifo(f / "vault" / "pipe", 0o600)
    assert probs(f) == ["vault/pipe is not a plain file"]


def test_required_vault_name_that_is_a_symlink_is_missing(tmp_path):
    f = make_env(tmp_path)
    (f / "vault" / "link").symlink_to(f / "vault" / "invented.bin")
    assert "vault/link is missing" in probs(f, require_vault_file="link")


# ── review round: one schema with the Reading Room's E1 sidecar, and a hardened read ──────────────────────────

ROOM_STYLE = {"schema": T.SCHEMA, "kind": "tenant", "address": ADDR, "archive": "acme-archive", "last_seen": None,
              "package_fingerprint": None, "package": "acme-archive.sealed", "port": 8392}


def test_a_room_style_sidecar_with_the_tenant_fields_passes(tmp_path):
    f = make_env(tmp_path)
    doc = {**ROOM_STYLE, "folder": str(f), "tenant_url": "https://console.example.org"}
    assert T.validate_sidecar(doc) == []
    (f / "environment.json").write_text(json.dumps(doc))
    assert probs(f) == []


def test_a_room_sidecar_without_the_tenant_url_or_of_another_kind_is_refused(tmp_path):
    f = make_env(tmp_path)
    assert "missing field 'tenant_url'" in T.validate_sidecar({**ROOM_STYLE, "folder": str(f)})
    assert any("kind must be" in p for p in T.validate_sidecar(
        {**ROOM_STYLE, "kind": "agent", "folder": str(f), "tenant_url": "https://x.example.org"}))


def test_port_and_package_are_optional(tmp_path):
    f = make_env(tmp_path)
    doc = sidecar(f)
    del doc["port"]
    assert T.validate_sidecar(doc) == []
    assert T.validate_sidecar({**doc, "package": "a.sealed"}) == []


@pytest.mark.parametrize("bad", ["../a.sealed", "a/b.sealed", "", ".sealed", ".hidden", 5, "a..sealed", "a b", "x" * 122])
def test_package_name_shape(tmp_path, bad):
    assert any(p.startswith("package must be") for p in T.validate_sidecar({**sidecar(tmp_path), "package": bad}))


def test_package_names_that_pass(tmp_path):
    for ok in ("a.sealed", "acme-archive.sealed", "pkg", "A1._-x"):
        assert T.validate_sidecar({**sidecar(tmp_path), "package": ok}) == []


PHRASE = "legal winner thank year wave sausage worth useful legal winner thank yellow"


@pytest.mark.parametrize("field", ["principal_book", "tenant_url", "archive", "folder", "package", "last_seen"])
def test_a_recovery_phrase_in_any_value_is_refused_without_being_echoed(tmp_path, field):
    ps = T.validate_sidecar({**sidecar(tmp_path), field: PHRASE})
    assert any(p.startswith("the sidecar has key material") and p.endswith(f"{field} (its value)") for p in ps)
    assert not any("winner" in p for p in ps)


@pytest.mark.parametrize("val", ["ab" * 32, "AB" * 32, "x" + "cd" * 32 + "y", "A" * 43, "A" * 43 + "=", "-" * 43])
def test_a_32_byte_hex_or_base64_value_in_principal_book_is_refused(tmp_path, val):
    assert any("key material" in p for p in T.validate_sidecar({**sidecar(tmp_path), "principal_book": val}))


def test_the_fingerprint_genesis_and_address_are_exempt_from_the_value_scan(tmp_path):
    doc = sidecar(tmp_path, genesis="0x" + "ab" * 32)
    assert T.validate_sidecar(doc) == []


@pytest.mark.parametrize("book", ["", " ", "has space", "a b c", "x" * 129, "-lead", "bad|char", 7, [], {}])
def test_principal_book_must_be_a_book_id(tmp_path, book):
    assert any(p.startswith("principal_book must be") for p in T.validate_sidecar({**sidecar(tmp_path), "principal_book": book}))


@pytest.mark.parametrize("book", ["book-0001", "7f3c2e1a-0000-4000-8000-000000000000", "metarium://c/1", "k" * 128])
def test_principal_book_ids_pass(tmp_path, book):
    assert T.validate_sidecar({**sidecar(tmp_path), "principal_book": book}) == []


def test_a_hard_linked_sidecar_is_refused(tmp_path):
    f = make_env(tmp_path)
    os.link(f / "environment.json", f / "vault" / "second")
    ps = probs(f)
    assert any("more than one hard link" in p for p in ps)


def test_a_sidecar_hard_linked_to_a_vault_key_file_is_refused_and_never_handed_on(tmp_path):
    f = make_env(tmp_path)
    os.unlink(f / "environment.json")
    os.link(f / "vault" / "invented.bin", f / "environment.json")          # the sidecar IS a key file under another name
    rep = T.check(str(f), "acme-archive")
    assert not rep.ok and rep.sidecar is None
    assert any("environment.json has more than one hard link" in p for p in rep.problems)
    assert any("vault/invented.bin has more than one hard link" in p for p in rep.problems)


def test_a_vault_file_with_a_second_link_is_refused(tmp_path):
    f = make_env(tmp_path)
    os.link(f / "vault" / "invented.bin", tmp_path / "elsewhere.bin")
    assert probs(f) == ["vault/invented.bin has more than one hard link"]


def test_the_sidecar_is_not_handed_on_when_it_has_key_material(tmp_path):
    f = make_env(tmp_path, principal_book=PHRASE)
    rep = T.check(str(f), "acme-archive")
    assert rep.sidecar is None and not rep.ok


def test_a_good_sidecar_is_handed_on(tmp_path):
    f = make_env(tmp_path)
    rep = T.check(str(f), "acme-archive")
    assert rep.sidecar["archive"] == "acme-archive"


def test_a_vault_file_that_vanishes_mid_walk_is_a_problem_not_a_crash(tmp_path, monkeypatch):
    f = make_env(tmp_path)
    real = os.lstat

    def flaky(path, *a, **k):
        if os.fspath(path).endswith("invented.bin"):
            raise FileNotFoundError(path)
        return real(path, *a, **k)
    monkeypatch.setattr(os, "lstat", flaky)
    assert probs(f) == ["vault/invented.bin vanished during the check"]


def test_an_unlistable_vault_subfolder_is_a_problem(tmp_path):
    f = make_env(tmp_path)
    d = f / "vault" / "sub"
    d.mkdir()
    os.chmod(d, 0o700)
    os.chmod(d, 0o000)
    try:
        assert any(p == "vault/ cannot be listed" for p in probs(f))
    finally:
        os.chmod(d, 0o700)


def test_an_oversized_sidecar_is_refused_unread(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_text(" " * (T.MAX_SIDECAR_BYTES + 1))
    assert "environment.json is too large" in probs(f)


def test_a_sidecar_swapped_after_lstat_is_refused(tmp_path, monkeypatch):
    f = make_env(tmp_path)
    other = tmp_path / "other.json"
    other.write_text((f / "environment.json").read_text())
    os.chmod(other, 0o600)
    real_open = os.open

    def swap(path, flags, *a, **k):
        if os.fspath(path).endswith("environment.json"):
            return real_open(str(other), flags, *a, **k)
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(os, "open", swap)
    rep = T.check(str(f), "acme-archive")
    assert "environment.json cannot be read as JSON" in rep.problems and rep.sidecar is None


def test_sidecar_that_is_not_utf8_or_deeply_nested_does_not_crash(tmp_path):
    f = make_env(tmp_path)
    (f / "environment.json").write_bytes(b"\xff\xfe")
    assert probs(f) == ["environment.json cannot be read as JSON"]
    (f / "environment.json").write_text("[" * 5000)
    assert probs(f) == ["environment.json cannot be read as JSON"]


def test_key_shaped_phrases_need_twelve_all_lowercase_short_words():
    assert T.key_shaped(PHRASE) and T.key_shaped("  " + PHRASE + "  ")
    assert not T.key_shaped(PHRASE.rsplit(" ", 1)[0])                                   # eleven words
    assert not T.key_shaped(PHRASE.rsplit(" ", 1)[0] + " Yellow")                       # one is not a plain word
    assert not T.key_shaped("a b c d e f g h i j k l")
    assert not T.key_shaped("hello world")


@pytest.mark.parametrize("field", ["principal_book", "tenant_url", "port", "last_seen", "genesis", "package_fingerprint",
                                   "package", "archive", "address", "folder", "kind", "schema"])
@pytest.mark.parametrize("val", [{"a": 1}, [1], [], {}, [[1]], {"package_fingerprint": "ab" * 32}])
def test_every_field_must_be_a_single_value(tmp_path, field, val):
    ps = T.validate_sidecar({**sidecar(tmp_path), field: val})
    assert any(p == f"{field} must be a single value (text, number or null), never an object or a list" for p in ps)


def test_a_planted_unknown_field_name_is_never_repeated(tmp_path):
    ps = T.validate_sidecar({**sidecar(tmp_path), "my_secret_seed_name": "x", "plain_extra": "y"})
    assert len(ps) == 2 and not any("my_secret" in p or "plain_extra" in p for p in ps)
    assert any("key material" in p for p in ps) and any(p.startswith("unknown field #") for p in ps)


def test_bytes_in_a_sidecar_dict_are_key_material(tmp_path):
    assert any("must be a single value" in p for p in T.validate_sidecar({**sidecar(tmp_path), "principal_book": b"x"}))


def test_twelve_long_words_are_not_a_recovery_phrase():
    assert not T.key_shaped(" ".join(["abcdefghij"] * 12))
    assert T.key_shaped(" ".join(["abcdefgh"] * 12))


def test_an_unknown_field_is_labelled_by_its_real_position(tmp_path):
    doc = sidecar(tmp_path)
    items = list(doc.items())
    items.insert(3, ("extra_a", "x"))
    items.append(("extra_b", "y"))
    ps = T.validate_sidecar(dict(items))
    assert set(ps) == {"unknown field #3", f"unknown field #{len(items) - 1}"} and len(ps) == 2

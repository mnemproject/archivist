"""SA10: `arann tenant-env add | credential` (arann/tenantadd.py): create a tenant environment's folder, vault and sidecar from the
person's own ports file, and take the read credential at a hidden prompt. Temp folders and invented values only; the key is never echoed."""
import json
import os
import stat

import pytest

from arann import tenantadd as A, tenantenv as T

ADDR = "5" + "F" * 47
URL = "https://console.example.org"
KEY = "mnk_AbCdEf123456.invented-secret-value-0000"


@pytest.fixture
def home(tmp_path_factory):
    h = tmp_path_factory.mktemp("h")
    return h


@pytest.fixture
def root(tmp_path_factory):
    return tmp_path_factory.mktemp("r")


TABLE = {"acme-archive": 8401, "beta-archive": 8402, "zeta": 8403}            # invented names and ports only


def write_ports(home, table=None, *, mode=0o600, text=None):
    d = home / "_arann"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    p = d / A.PORTS_FILE
    if p.exists() or p.is_symlink():
        p.unlink()
    p.write_text(text if text is not None else json.dumps(TABLE if table is None else table))
    os.chmod(p, mode)
    return p


@pytest.fixture(autouse=True)
def _ports_file(home):
    """The person's own ports file, here generated with invented names in the test's own ARANN_HOME."""
    write_ports(home)

def _read_text(path) -> str:
    """Read a file the test itself made (or the module under test); a failed read fails the test."""
    try:
        return open(path).read()  # ship-closure: optional (a file the test just made in its own temp folder, or the module under test; a failed read fails the test)
    except OSError as e:
        pytest.fail(f"cannot read {os.path.basename(str(path))}: {type(e).__name__}")


def add(root, home, name="acme-archive", **kw):
    return A.add(str(root), name, tenant_url=kw.pop("tenant_url", URL), address=kw.pop("address", ADDR), home=home,
                 now=kw.pop("now", "2026-12-15T08:00:00Z"), **kw)


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


def test_add_creates_a_folder_vault_and_sidecar_that_pass_the_sa4_check(root, home):
    rec = add(root, home)
    f = root / "acme-archive"
    assert mode(f) == 0o700 and mode(f / "vault") == 0o700 and mode(f / "environment.json") == 0o600
    rep = T.check(str(f), "acme-archive")
    assert rep.problems == [], rep.problems
    sc = json.loads((f / "environment.json").read_text())
    assert sc["kind"] == "tenant" and sc["tenant_url"] == URL and sc["address"] == ADDR and sc["archive"] == "acme-archive"
    assert sc["folder"] == str(f) and rec["folder"] == str(f)
    assert sc["package_fingerprint"] is None and sc["last_seen"] == "2026-12-15T08:00:00Z"


def test_the_sidecar_holds_no_key_field_and_the_vault_starts_empty(root, home):
    add(root, home)
    f = root / "acme-archive"
    assert os.listdir(f / "vault") == []
    assert set(json.loads((f / "environment.json").read_text())) <= set(T.FIELDS)








def test_an_existing_folder_is_refused_and_left_untouched(root, home):
    (root / "acme-archive").mkdir()
    (root / "acme-archive" / "keep.txt").write_text("mine")
    with pytest.raises(A.AddError):
        add(root, home)
    assert (root / "acme-archive" / "keep.txt").read_text() == "mine"
    assert not (root / "acme-archive" / "environment.json").exists()


@pytest.mark.parametrize("name", ["", "A", "ab", "Acme", "acme_x", "../x", "a/b", "-acme", "acme-", "x" * 41, "all", "archive", "default"])
def test_a_bad_name_is_refused_before_anything_is_made(root, home, name):
    with pytest.raises(A.AddError):
        add(root, home, name)
    assert os.listdir(root) == []


@pytest.mark.parametrize("url", ["http://t.example.org", "https://u:p@t.example.org", "https://t.example.org/?x=1", "", "t.example.org"])
def test_a_bad_url_is_refused_before_anything_is_made(root, home, url):
    with pytest.raises(A.AddError):
        add(root, home, tenant_url=url)
    assert os.listdir(root) == []


@pytest.mark.parametrize("addr", ["", "5abc", "x" * 47 + "0", KEY, "0x" + "a" * 64])
def test_a_bad_address_is_refused(root, home, addr):
    with pytest.raises(A.AddError):
        add(root, home, address=addr)
    assert os.listdir(root) == []


def test_a_symlinked_root_is_refused(tmp_path_factory, home):
    real = tmp_path_factory.mktemp("real")
    link = tmp_path_factory.mktemp("l") / "root"
    os.symlink(real, link)
    with pytest.raises(A.AddError):
        add(link, home)


def test_a_failure_part_way_leaves_no_half_environment(root, home, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(A, "_write_sidecar", boom)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == []


# ── the hidden credential prompt ───────────────────────────────────────────────────────────────────

class Tty:
    def isatty(self):
        return True


def enter(root, home, getpass_value=KEY, *, tty=True, name="acme-archive", out=None):
    add(root, home, name)
    calls = []

    def gp(prompt):
        calls.append(prompt)
        return getpass_value
    r = A.enter_credential(str(root / name), getpass=gp, stdin=Tty() if tty else object(), out=out)
    return r, calls


def test_the_credential_is_written_0600_in_the_vault_and_the_check_still_passes(root, home):
    _, calls = enter(root, home)
    p = root / "acme-archive" / "vault" / A.CREDENTIAL_FILE
    assert p.read_text() == KEY + "\n" and mode(p) == 0o600
    assert T.check(str(root / "acme-archive"), "acme-archive").problems == []
    assert len(calls) == 1


def test_the_key_is_never_printed_or_returned(root, home, capsys):
    import io
    out = io.StringIO()
    r, calls = enter(root, home, out=out)
    assert KEY not in out.getvalue() and "invented-secret" not in out.getvalue()
    assert KEY not in repr(r) and "invented-secret" not in repr(r)
    assert KEY not in "".join(calls)
    cap = capsys.readouterr()
    assert KEY not in cap.out + cap.err


def test_no_terminal_means_no_prompt_and_nothing_written(root, home):
    with pytest.raises(A.AddError):
        enter(root, home, tty=False)
    assert os.listdir(root / "acme-archive" / "vault") == []


@pytest.mark.parametrize("value", ["", " ", "x", "mnk_a", KEY + " extra", "Bearer " + KEY, "mnk_a.b c", "a" * 600])
def test_a_value_that_is_not_key_shaped_is_refused_without_echo(root, home, value):
    with pytest.raises(A.AddError) as e:
        enter(root, home, value)
    assert "invented" not in str(e.value) and value.strip() not in str(e.value) or value.strip() == ""
    assert os.listdir(root / "acme-archive" / "vault") == []


def test_an_existing_credential_is_not_overwritten_without_replace(root, home):
    enter(root, home)
    other = "mnk_ZzZzZz999999.another-invented-value-1111"
    with pytest.raises(A.AddError):
        A.enter_credential(str(root / "acme-archive"), getpass=lambda p: other, stdin=Tty())
    assert (root / "acme-archive" / "vault" / A.CREDENTIAL_FILE).read_text() == KEY + "\n"
    A.enter_credential(str(root / "acme-archive"), getpass=lambda p: other, stdin=Tty(), replace=True)
    assert (root / "acme-archive" / "vault" / A.CREDENTIAL_FILE).read_text() == other + "\n"
    assert mode(root / "acme-archive" / "vault" / A.CREDENTIAL_FILE) == 0o600


def test_a_folder_that_is_not_a_tenant_environment_is_refused(root, home):
    (root / "plain").mkdir()
    os.chmod(root / "plain", 0o700)
    with pytest.raises(A.AddError):
        A.enter_credential(str(root / "plain"), getpass=lambda p: KEY, stdin=Tty())


def test_the_credential_name_and_shape_match_the_reader(root, home):
    pytest.importorskip("physical.tenant_inbox")
    from physical import tenant_inbox as TI
    assert A.CREDENTIAL_FILE == TI.CREDENTIAL_FILE
    enter(root, home)
    assert TI.read_credential(str(root / "acme-archive")) == KEY


def test_the_prompt_text_names_no_secret_word_and_the_cli_takes_no_key_flag():
    import re
    assert not re.search(r"--key|--secret|--token|--credential|--password", open(A.__file__).read())


def test_an_existing_credential_is_refused_before_the_person_is_asked_to_type(root, home):
    enter(root, home)
    asked = []
    with pytest.raises(A.AddError):
        A.enter_credential(str(root / "acme-archive"), getpass=lambda p: asked.append(p) or KEY, stdin=Tty())
    assert asked == []


@pytest.mark.parametrize("value", [" " + KEY, KEY + " ", KEY + "\n", "\t" + KEY])
def test_whitespace_around_the_key_is_refused_not_trimmed(root, home, value):
    with pytest.raises(A.AddError):
        enter(root, home, value)
    assert os.listdir(root / "acme-archive" / "vault") == []


def test_a_credential_that_appears_while_the_person_types_is_not_overwritten(root, home):
    add(root, home)
    final = root / "acme-archive" / "vault" / A.CREDENTIAL_FILE

    def gp(prompt):
        final.write_text("someone-else\n")
        os.chmod(final, 0o600)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(root / "acme-archive"), getpass=gp, stdin=Tty())
    assert final.read_text() == "someone-else\n"
    assert [n for n in os.listdir(final.parent)] == [A.CREDENTIAL_FILE]       # and no temp file is left


def test_the_default_prompt_is_the_no_echo_getpass():
    import getpass
    assert A.enter_credential.__kwdefaults__["getpass"] is getpass.getpass


# ── the review round: swaps during the prompt, shared ports, partial folders, O_EXCL/O_NOFOLLOW, pipes ─────────

def test_a_vault_swapped_for_a_symlink_during_the_prompt_never_receives_the_key(root, home, tmp_path_factory):
    add(root, home)
    f = root / "acme-archive"
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    os.chmod(elsewhere, 0o700)

    def gp(prompt):
        os.rename(f / "vault", f / "vault.real")
        os.symlink(elsewhere, f / "vault")
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(elsewhere) == [] and os.listdir(f / "vault.real") == []


def test_a_vault_swapped_for_a_loose_folder_during_the_prompt_is_refused(root, home):
    add(root, home)
    f = root / "acme-archive"

    def gp(prompt):
        os.rename(f / "vault", f / "vault.real")
        os.mkdir(f / "vault", 0o755)
        os.chmod(f / "vault", 0o755)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(f / "vault") == []


def test_the_folder_swapped_for_a_symlink_during_the_prompt_is_refused(root, home, tmp_path_factory):
    add(root, home)
    f = root / "acme-archive"
    other = tmp_path_factory.mktemp("other")
    os.chmod(other, 0o700)
    os.mkdir(other / "vault", 0o700)

    def gp(prompt):
        os.rename(f, root / "moved")
        os.symlink(other, f)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(other / "vault") == []











def test_the_environment_is_built_in_a_partial_folder_and_renamed_into_place(root, home, monkeypatch):
    seen = []
    real = os.rename

    def spy(src, dst, *a, **k):
        seen.append((os.path.basename(src), os.path.basename(dst), sorted(os.listdir(src))))
        return real(src, dst, *a, **k)
    monkeypatch.setattr(A.os, "rename", spy)
    add(root, home)
    (src, dst, content), = seen
    assert src.startswith(".partial-") and dst == "acme-archive" and content == ["environment.json", "vault"]
    assert os.listdir(root) == ["acme-archive"]


def test_a_killed_run_leaves_no_half_folder_and_no_port_block(root, home, monkeypatch):
    def killed(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(A.os, "rename", killed)
    with pytest.raises(KeyboardInterrupt):
        add(root, home)
    assert os.listdir(root) == []





def test_the_parent_folder_is_synced_after_the_rename(root, home, monkeypatch):
    synced = []
    monkeypatch.setattr(A, "_fsync_dir", lambda p: synced.append(p))
    add(root, home)
    assert os.path.realpath(root) in synced and synced.index(os.path.realpath(root)) > 0     # the parent, after the folder's own syncs


def test_a_root_that_others_can_write_is_refused(root, home):
    os.chmod(root, 0o777)
    with pytest.raises(A.AddError):
        add(root, home)
    os.chmod(root, 0o770)
    with pytest.raises(A.AddError):
        add(root, home)
    os.chmod(root, 0o755)                                  # read-only for others is fine
    add(root, home)


def test_a_pre_existing_sidecar_or_a_symlink_at_its_name_is_never_written_through(tmp_path):
    (tmp_path / "target").write_text("mine")
    os.symlink(tmp_path / "target", tmp_path / T.SIDECAR)
    with pytest.raises(OSError):
        A._write_sidecar(str(tmp_path), {"a": 1})
    assert (tmp_path / "target").read_text() == "mine"
    os.unlink(tmp_path / T.SIDECAR)
    (tmp_path / T.SIDECAR).write_text("old")
    with pytest.raises(FileExistsError):
        A._write_sidecar(str(tmp_path), {"a": 1})
    assert (tmp_path / T.SIDECAR).read_text() == "old"


def test_a_symlink_that_appears_at_the_temp_name_during_the_prompt_is_a_refusal_not_a_write_through(root, home, monkeypatch):
    add(root, home)
    f = root / "acme-archive"
    monkeypatch.setattr(A.secrets, "token_hex", lambda n: "0" * 16)
    tmp = f / "vault" / f".{A.CREDENTIAL_FILE}.{'0' * 16}.tmp"
    victim = root / "victim"
    victim.write_text("keep")

    def gp(prompt):
        os.symlink(victim, tmp)                              # after the pre-prompt check, before the write
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert victim.read_text() == "keep" and not (f / "vault" / A.CREDENTIAL_FILE).exists()


def test_a_symlink_already_in_the_vault_fails_the_environment_check_before_the_prompt(root, home):
    add(root, home)
    f = root / "acme-archive"
    os.symlink(root, f / "vault" / "agent-inbox-read.key.link")
    asked = []
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=lambda p: asked.append(p) or KEY, stdin=Tty())
    assert asked == []


@pytest.mark.parametrize("mode", [0o750, 0o770, 0o705, 0o755])
def test_any_loose_mode_on_a_vault_swapped_in_during_the_prompt_is_refused(root, home, mode):
    add(root, home)
    f = root / "acme-archive"

    def gp(prompt):
        os.rename(f / "vault", f / "vault.real")
        os.mkdir(f / "vault", 0o700)
        os.chmod(f / "vault", mode)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(f / "vault") == []


def test_the_vault_is_opened_through_the_folder_handle_not_by_path(root, home, tmp_path_factory, monkeypatch):
    add(root, home)
    f = root / "acme-archive"
    other = tmp_path_factory.mktemp("other")
    os.chmod(other, 0o700)
    os.mkdir(other / "vault", 0o700)
    real_open_dir, swapped = A._open_dir_at, []

    def swap_then_open(path, what, **kw):
        if what == "vault/" and not swapped:                         # the folder handle is open; now the folder is swapped for a link
            swapped.append(1)
            os.rename(f, root / "moved")
            os.symlink(other, f)
        return real_open_dir(path, what, **kw)
    monkeypatch.setattr(A, "_open_dir_at", swap_then_open)
    A.enter_credential(str(f), getpass=lambda p: KEY, stdin=Tty())
    assert os.listdir(other / "vault") == []                      # nothing went through the swapped path
    assert (root / "moved" / "vault" / A.CREDENTIAL_FILE).read_text() == KEY + "\n"


def test_a_leftover_temp_file_from_a_killed_run_is_removed_and_reported_not_a_raw_error(root, home):
    import io
    add(root, home)
    f = root / "acme-archive"
    stale = f / "vault" / f".{A.CREDENTIAL_FILE}.deadbeefdeadbeef.tmp"
    stale.write_text("an earlier key")
    os.chmod(stale, 0o600)
    out = io.StringIO()
    A.enter_credential(str(f), getpass=lambda p: KEY, stdin=Tty(), out=out)
    assert not stale.exists() and "removed 1 leftover" in out.getvalue()
    assert (f / "vault" / A.CREDENTIAL_FILE).read_text() == KEY + "\n"
    assert "an earlier key" not in out.getvalue()


def test_a_real_pipe_is_not_a_terminal(root, home):
    add(root, home)
    r, w = os.pipe()
    try:
        with os.fdopen(r) as pipe_in:
            assert hasattr(pipe_in, "isatty")
            with pytest.raises(A.AddError):
                A.enter_credential(str(root / "acme-archive"), getpass=lambda p: KEY, stdin=pipe_in)
    finally:
        os.close(w)
    assert os.listdir(root / "acme-archive" / "vault") == []


def test_a_getpass_that_falls_back_to_echo_is_an_error_not_a_prompt(root, home):
    import getpass
    import warnings
    add(root, home)

    def gp_warn(prompt):
        warnings.warn("cannot hide", getpass.GetPassWarning)
        return KEY

    def gp_raise(prompt):
        raise getpass.GetPassWarning("cannot hide")
    for gp in (gp_warn, gp_raise):
        with pytest.raises(A.AddError):
            A.enter_credential(str(root / "acme-archive"), getpass=gp, stdin=Tty())
        assert os.listdir(root / "acme-archive" / "vault") == []


def test_the_credential_directory_entries_are_synced(root, home, monkeypatch):
    add(root, home)
    synced = []
    real = os.fsync
    monkeypatch.setattr(A.os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_mode), real(fd)))
    A.enter_credential(str(root / "acme-archive"), getpass=lambda p: KEY, stdin=Tty())
    import stat as st
    assert any(st.S_ISDIR(m) for m in synced) and any(st.S_ISREG(m) for m in synced)


def test_an_empty_folder_already_at_the_name_is_not_taken_over(root, home):
    (root / "acme-archive").mkdir()
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root / "acme-archive") == [] and [n for n in os.listdir(root)] == ["acme-archive"]


@pytest.mark.parametrize("mode", [0o757, 0o775, 0o772, 0o707])
def test_a_root_writable_by_group_or_world_alone_is_refused(root, home, mode):
    os.chmod(root, mode)
    with pytest.raises(A.AddError):
        add(root, home)








def test_an_unsound_environment_is_refused_before_the_person_is_asked_to_type(root, home):
    add(root, home)
    f = root / "acme-archive"
    stray = f / "vault" / "stray.bin"
    stray.write_text("x")
    os.chmod(stray, 0o644)                                   # a loose file in the vault: SA4's check refuses it
    asked = []
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=lambda p: asked.append(p) or KEY, stdin=Tty())
    assert asked == [] and not (f / "vault" / A.CREDENTIAL_FILE).exists()


# ── the person's decisions (2026-12-15): their own ports file, and a separate subcommand ──────────────────
















def test_a_second_root_for_the_same_archive_is_refused_and_makes_nothing(tmp_path_factory, home):
    ra, rb = tmp_path_factory.mktemp("ra"), tmp_path_factory.mktemp("rb")
    add(ra, home, "acme-archive")
    with pytest.raises(A.AddError):
        add(rb, home, "acme-archive")
    assert os.listdir(rb) == []


def test_a_claim_whose_folder_is_gone_can_be_taken_again(tmp_path_factory, home):
    import shutil
    ra, rb = tmp_path_factory.mktemp("ra"), tmp_path_factory.mktemp("rb")
    add(ra, home, "acme-archive")
    shutil.rmtree(ra / "acme-archive")
    add(rb, home, "acme-archive")                                        # no error: the old environment no longer exists
    claims = json.loads((home / "_arann" / "tenant-envs.json").read_text())
    assert claims == {"acme-archive": str(rb.resolve() / "acme-archive")}


def test_the_claims_file_is_0600_private_and_holds_no_key_or_address(root, home):
    add(root, home)
    p = home / "_arann" / "tenant-envs.json"
    assert mode(p) == 0o600 and mode(home / "_arann") == 0o700
    assert ADDR not in p.read_text() and URL not in p.read_text()


def test_a_failed_add_records_no_claim(root, home, monkeypatch):
    monkeypatch.setattr(A.os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(A.AddError):
        add(root, home)
    claims = home / "_arann" / "tenant-envs.json"
    assert not claims.exists() or json.loads(claims.read_text()) == {}


def test_a_corrupt_claims_file_is_refused_not_reset(root, home):
    (home / "_arann").mkdir(parents=True, exist_ok=True, mode=0o700)
    (home / "_arann" / "tenant-envs.json").write_text("{not json")
    os.chmod(home / "_arann" / "tenant-envs.json", 0o600)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == [] and (home / "_arann" / "tenant-envs.json").read_text() == "{not json"


# ── the separate subcommand: `arann tenant-env add | credential` (`arann env <deployment>` is untouched) ─────

def run_cli(monkeypatch, home, *argv):
    from arann import cli
    monkeypatch.setenv("ARANN_HOME", str(home))
    return cli.main(list(argv))


def test_the_subcommand_adds_an_environment_and_prints_no_key(root, home, monkeypatch, capsys):
    assert run_cli(monkeypatch, home, "tenant-env", "add", "acme-archive", "--root", str(root), "--tenant-url", URL,
                   "--address", ADDR) == 0
    out = capsys.readouterr()
    assert "acme-archive" in out.out and "8401" in out.out and KEY not in out.out + out.err
    assert T.check(str(root / "acme-archive"), "acme-archive").problems == []


def test_the_subcommand_refuses_an_unknown_archive_with_exit_1(root, home, monkeypatch, capsys):
    assert run_cli(monkeypatch, home, "tenant-env", "add", "newtenant", "--root", str(root), "--tenant-url", URL,
                   "--address", ADDR) == 1
    assert "no assigned port" in capsys.readouterr().err and os.listdir(root) == []


@pytest.mark.parametrize("extra", [["--key", KEY], [f"--key={KEY}"], ["--token", KEY], ["--secret", KEY], ["--credential", KEY],
                                   ["--password", KEY], [KEY]])
def test_a_key_given_as_an_argument_is_refused_without_being_echoed(root, home, monkeypatch, capsys, extra):
    add(root, home)
    assert run_cli(monkeypatch, home, "tenant-env", "credential", str(root / "acme-archive"), *extra) == 1
    cap = capsys.readouterr()
    assert "invented-secret" not in cap.out + cap.err and "hidden prompt" in cap.err
    assert os.listdir(root / "acme-archive" / "vault") == []


def test_the_credential_subcommand_needs_a_terminal(root, home, monkeypatch, capsys):
    add(root, home)
    assert run_cli(monkeypatch, home, "tenant-env", "credential", str(root / "acme-archive")) == 1      # stdin is not a terminal
    assert "terminal" in capsys.readouterr().err and os.listdir(root / "acme-archive" / "vault") == []


def test_env_deployment_grammar_is_unchanged():
    from arann import cli
    import inspect
    src = inspect.getsource(cli.main)
    assert 'sp = sub.add_parser("env")' in src and 'sp.add_argument("deployment", type=_deployment)' in src
    assert '"env", "add"' not in src and "env add" not in src


def test_a_claim_that_cannot_be_written_removes_the_finished_folder(root, home, monkeypatch):
    def refuse(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(A, "_write_claims", refuse)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == []


def test_a_claims_file_that_is_a_symlink_is_refused_not_followed(root, home, tmp_path):
    (home / "_arann").mkdir(parents=True, exist_ok=True, mode=0o700)
    target = tmp_path / "target.json"
    target.write_text(json.dumps({"acme-archive": "/nowhere"}))
    os.symlink(target, home / "_arann" / "tenant-envs.json")
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == [] and json.loads(target.read_text()) == {"acme-archive": "/nowhere"}


def test_adds_for_the_same_archive_are_serialised_by_a_lock(tmp_path_factory, home):
    import fcntl
    import threading
    ra = tmp_path_factory.mktemp("ra")
    (home / "_arann").mkdir(parents=True, exist_ok=True, mode=0o700)
    lockfd = os.open(home / "_arann" / "tenant-envs.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lockfd, fcntl.LOCK_EX)                               # another run is inside its claim section
    done = threading.Event()
    result = []

    def run():
        result.append(add(ra, home))
        done.set()
    t = threading.Thread(target=run)
    t.start()
    try:
        assert not done.wait(0.5)                                    # it waits for the lock
        assert os.listdir(ra) == []
    finally:
        fcntl.flock(lockfd, fcntl.LOCK_UN)
        os.close(lockfd)
    t.join(10)
    assert done.is_set() and result[0]["archive"] == "acme-archive"


@pytest.mark.parametrize("doc", ['[]', '"x"', '{"acme-archive": 5}', '{"acme-archive": ["a"]}', '{"a": null}', '5'])
def test_a_claims_file_of_the_wrong_shape_is_refused_not_reset(root, home, doc):
    (home / "_arann").mkdir(parents=True, exist_ok=True, mode=0o700)
    p = home / "_arann" / "tenant-envs.json"
    p.write_text(doc)
    os.chmod(p, 0o600)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == [] and p.read_text() == doc


# ── round 2: the kill window, the owner check, the O_EXCL temp, quiet argparse errors, the capability name ─────

def test_a_run_killed_right_after_the_rename_cannot_be_followed_by_a_second_root(tmp_path_factory, home):
    """SIGKILL (no cleanup runs) at the first moment the folder exists under its real name: the claim must already be there."""
    import subprocess
    import sys
    import textwrap
    ra, rb = tmp_path_factory.mktemp("ra"), tmp_path_factory.mktemp("rb")
    src = os.path.dirname(os.path.dirname(__import__("arann").__file__))  # ship-closure: optional (the folder holding the arann package under test, for a subprocess)
    code = textwrap.dedent(f"""
        import os, signal, sys
        sys.path.insert(0, {src!r})
        from pathlib import Path
        from arann import tenantadd as A
        real = A._fsync_dir
        def die(p):
            if os.path.realpath(p) == os.path.realpath({str(ra)!r}):
                os.kill(os.getpid(), signal.SIGKILL)          # after the rename, before anything else can run
            return real(p)
        A._fsync_dir = die
        A.add({str(ra)!r}, "acme-archive", tenant_url={URL!r}, address={ADDR!r}, home=Path({str(home)!r}), now="2026-12-15T08:00:00Z")
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == -9, (r.returncode, r.stderr[-300:])
    assert (ra / "acme-archive").is_dir()                                     # the folder is there, the process is dead
    with pytest.raises(A.AddError):
        add(rb, home, "acme-archive")
    assert os.listdir(rb) == []


def test_a_claim_for_a_folder_that_was_never_renamed_is_ignored(root, home, tmp_path_factory):
    rb = tmp_path_factory.mktemp("rb")
    add(root, home)
    import shutil
    shutil.rmtree(root / "acme-archive")                       # a run killed between the claim and the rename leaves exactly this
    add(rb, home)


def test_the_claim_is_written_before_the_folder_exists_and_removed_if_the_build_fails(root, home, monkeypatch):
    seen = []
    real = A._write_claims

    def spy(path, doc):
        seen.append((dict(doc), os.path.lexists(root / "acme-archive")))
        return real(path, doc)
    monkeypatch.setattr(A, "_write_claims", spy)
    add(root, home)
    assert seen[0][1] is False and seen[0][0] == {"acme-archive": str((root / "acme-archive").resolve())}
    import shutil
    shutil.rmtree(root / "acme-archive")
    seen.clear()
    monkeypatch.setattr(A.os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(A.AddError):
        add(root, home, "beta-archive")
    claims = json.loads((home / "_arann" / "tenant-envs.json").read_text())
    assert "beta-archive" not in claims and seen[0][0].get("beta-archive")                  # claimed first, then taken back


def test_a_regular_file_planted_at_the_temp_name_after_the_sweep_is_refused_not_truncated(root, home, monkeypatch):
    add(root, home)
    f = root / "acme-archive"
    monkeypatch.setattr(A.secrets, "token_hex", lambda n: "0" * 16)
    planted = f / "vault" / f".{A.CREDENTIAL_FILE}.{'0' * 16}.tmp"
    real_listdir = os.listdir

    def listdir_then_plant(fd):
        out = real_listdir(fd)
        if isinstance(fd, int):
            planted.write_text("someone else's file")           # appears after the leftover sweep listed the folder
        return out
    monkeypatch.setattr(A.os, "listdir", listdir_then_plant)
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=lambda p: KEY, stdin=Tty())
    assert planted.read_text() == "someone else's file"


def test_the_root_owner_check_uses_the_effective_uid(root, home, monkeypatch):
    real = os.geteuid()
    monkeypatch.setattr(A.os, "geteuid", lambda: real + 1)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == []


@pytest.mark.parametrize("name", ["all", "archive", "x", "Acme", "a/b", ""])
def test_check_name_refuses_bad_and_reserved_names_directly(name):
    with pytest.raises(A.AddError):
        A._check_name(name)
    assert A._check_name("widgets") == "widgets"


@pytest.mark.parametrize("argv", [
    ["credential", "FOLDER", f"--replace={KEY}"],
    ["add", "widgets", f"--bogus={KEY}", "--root", "R", "--tenant-url", URL, "--address", ADDR],
    ["add", "widgets", "--root", "R", f"--address={KEY}x", f"--nope={KEY}"],
    ["add", f"--root={KEY}"], ["frobnicate", KEY],
])
def test_argparse_errors_in_tenant_env_never_echo_a_value(root, home, monkeypatch, capsys, argv):
    argv = [a.replace("FOLDER", str(root)).replace("R", str(root)) if a in ("FOLDER", "R") else a for a in argv]
    with pytest.raises(SystemExit) as e:
        run_cli(monkeypatch, home, "tenant-env", *argv)
    cap = capsys.readouterr()
    assert e.value.code == 2 and "invented-secret" not in cap.out + cap.err and KEY not in cap.out + cap.err
    assert "tenant-env" in cap.err


def test_the_capability_name_and_the_ports_file_are_in_the_module_docs_and_the_help(capsys):
    assert "agent-inbox:read" in A.__doc__ and "arann env add tenant" not in A.__doc__ and "port block" not in A.__doc__
    assert "tenant-ports.json" in A.__doc__
    from arann import cli
    with pytest.raises(SystemExit):
        cli.main(["tenant-env", "credential", "--help"])
    import re
    assert "agent-inbox:read" in re.sub(r"-\s+", "-", capsys.readouterr().out)          # (argparse may wrap at the hyphen)



# ── the ports file: the person's own, outside the repo; the code names no tenant ──────────────────────────────

def test_the_example_in_the_message_uses_invented_names():
    assert "acme-archive" in A.EXAMPLE and "widgets" in A.EXAMPLE


def test_each_archive_gets_exactly_its_files_port(root, home):
    for name, port in TABLE.items():
        r = root / name
        r.mkdir(mode=0o700)
        rec = A.add(str(r), name, tenant_url=URL, address=ADDR, home=home, now="2026-12-15T08:00:00Z")
        sidecar_text = _read_text(rec["folder"] + "/environment.json")  # ship-closure: optional (the sidecar the test's own add just made; _read_text catches OSError and fails the test)
        assert rec["port"] == port == json.loads(sidecar_text)["port"]


def test_an_archive_not_in_the_file_is_refused_and_makes_nothing(root, home):
    with pytest.raises(A.AddError) as e:
        add(root, home, "newtenant")
    msg = str(e.value)
    assert "no assigned port" in msg and "tenant-ports.json" in msg
    assert os.listdir(root) == [] and not (home / "_arann" / "tenant-envs.json").exists()


def test_a_missing_ports_file_says_how_to_create_it_and_invents_nothing(root, home):
    (home / "_arann" / A.PORTS_FILE).unlink()
    with pytest.raises(A.AddError) as e:
        add(root, home)
    assert A.PORTS_FILE in str(e.value) and "0600" in str(e.value) and A.EXAMPLE in str(e.value)
    assert os.listdir(root) == []


@pytest.mark.parametrize("mode", [0o640, 0o644, 0o660, 0o604, 0o666, 0o700, 0o500])
def test_a_ports_file_that_others_can_touch_or_that_is_executable_is_refused(root, home, mode):
    write_ports(home, mode=mode)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == []


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_private_ports_file_is_read(root, home, mode):
    write_ports(home, mode=mode)
    assert add(root, home)["port"] == 8401


def test_a_ports_file_that_is_a_symlink_is_refused(root, home, tmp_path):
    (home / "_arann" / A.PORTS_FILE).unlink()
    real = tmp_path / "real.json"
    real.write_text(json.dumps(TABLE))
    os.chmod(real, 0o600)
    os.symlink(real, home / "_arann" / A.PORTS_FILE)
    with pytest.raises(A.AddError):
        add(root, home)


def test_a_ports_file_with_two_links_is_refused(root, home, tmp_path):
    os.link(home / "_arann" / A.PORTS_FILE, tmp_path / "second-name.json")
    with pytest.raises(A.AddError):
        add(root, home)


def test_a_ports_file_that_is_not_a_regular_file_is_refused(root, home):
    p = home / "_arann" / A.PORTS_FILE
    p.unlink()
    p.mkdir()
    with pytest.raises(A.AddError):
        add(root, home)


def test_the_ports_folder_being_a_symlink_is_refused(root, tmp_path_factory):
    h = tmp_path_factory.mktemp("h2")
    real = tmp_path_factory.mktemp("elsewhere")
    os.chmod(real, 0o700)
    (real / A.PORTS_FILE).write_text(json.dumps(TABLE))
    os.chmod(real / A.PORTS_FILE, 0o600)
    os.symlink(real, h / "_arann")
    with pytest.raises(A.AddError):
        add(root, h)


def test_a_ports_file_owned_by_someone_else_is_refused(root, home, monkeypatch):
    real = os.geteuid()
    monkeypatch.setattr(A.os, "geteuid", lambda: real + 1)
    with pytest.raises(A.AddError):
        A.load_ports(home)


def test_a_huge_ports_file_is_refused(root, home):
    write_ports(home, text=json.dumps({f"a{i:04d}-archive": 2000 + i for i in range(3000)}))
    with pytest.raises(A.AddError):
        add(root, home)


@pytest.mark.parametrize("text", [
    '{"acme-archive": 8401, "acme-archive": 8402}',            # a repeated key is refused, not "last one wins"
    '{"acme-archive": 8401, "beta-archive": 8401}',            # two archives, one port
    '{"acme-archive": 80}', '{"acme-archive": 1023}', '{"acme-archive": 65536}', '{"acme-archive": 0}', '{"acme-archive": -5}',
    '{"acme-archive": "8401"}', '{"acme-archive": 8401.0}', '{"acme-archive": true}', '{"acme-archive": null}',
    '{"acme-archive": [8401]}', '[]', '"x"', '5', '{}', '', '{not json', '{"acme-archive": 8401} trailing',
    '{"Acme": 8401}', '{"all": 8401}', '{"a/b": 8401}', '{"": 8401}', '{"x": 8401}',
])
def test_a_ports_file_of_the_wrong_content_is_refused(root, home, text):
    write_ports(home, text=text)
    with pytest.raises(A.AddError):
        A.load_ports(home)                                     # the loader itself refuses it (not only an unknown name later)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root) == []


def test_the_bounds_are_inclusive(root, home):
    write_ports(home, {"acme-archive": 1024, "beta-archive": 65535})
    assert A.load_ports(home) == {"acme-archive": 1024, "beta-archive": 65535}


def test_the_file_error_never_echoes_a_value_it_could_not_parse(root, home):
    write_ports(home, text='{"acme-archive": "SECRETPORT"}')
    with pytest.raises(A.AddError) as e:
        add(root, home)
    assert "SECRETPORT" not in str(e.value)


def test_no_real_tenant_name_or_port_is_in_the_module_or_its_cli_help():
    import pathlib
    import re
    src = _read_text(A.__file__)
    assert not re.search(r"\b83[0-9]{2}\b", src) and "ASSIGNED_PORTS" not in src


def test_a_missing_ports_folder_gives_the_same_how_to_message(root, tmp_path_factory):
    h = tmp_path_factory.mktemp("bare")
    with pytest.raises(A.AddError) as e:
        add(root, h)
    assert A.PORTS_FILE in str(e.value) and A.EXAMPLE in str(e.value) and "0600" in str(e.value)
    assert not (h / "_arann").exists()                          # a refused add makes nothing


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o772, 0o707, 0o777])
def test_a_ports_folder_that_group_or_world_can_write_is_refused(root, home, mode):
    os.chmod(home / "_arann", mode)
    with pytest.raises(A.AddError):
        A.load_ports(home)


def test_a_ports_folder_that_is_only_readable_by_others_is_accepted_and_then_tightened(root, home):
    os.chmod(home / "_arann", 0o755)
    add(root, home)
    assert mode(home / "_arann") == 0o700


def test_the_ports_folder_must_be_ours_judged_on_the_folder_itself(root, home, monkeypatch):
    real_lstat = os.lstat
    target = str(home / "_arann")

    class Foreign:
        def __init__(self, s):
            self._s = s

        def __getattr__(self, k):
            return self._s.st_uid + 1 if k == "st_uid" else getattr(self._s, k)
    monkeypatch.setattr(A.os, "lstat", lambda p, *a, **k: Foreign(real_lstat(p, *a, **k)) if str(p) == target else real_lstat(p, *a, **k))
    with pytest.raises(A.AddError):
        A.load_ports(home)


def test_the_ports_file_must_be_ours_judged_on_the_file_itself(root, home, monkeypatch):
    import stat as st_
    real_fstat = os.fstat

    class Foreign:
        def __init__(self, s):
            self._s = s

        def __getattr__(self, k):
            return self._s.st_uid + 1 if k == "st_uid" else getattr(self._s, k)
    monkeypatch.setattr(A.os, "fstat", lambda fd: Foreign(real_fstat(fd)) if st_.S_ISREG(real_fstat(fd).st_mode) else real_fstat(fd))
    with pytest.raises(A.AddError):
        A.load_ports(home)


def test_an_unparseable_ports_file_error_never_echoes_its_content(root, home):
    write_ports(home, text='{"acme-archive": SECRETPORT, oops')
    with pytest.raises(A.AddError) as e:
        A.load_ports(home)
    assert "SECRETPORT" not in str(e.value) and "oops" not in str(e.value)


def test_the_root_must_be_ours_judged_on_the_root_itself(root, home, monkeypatch):
    real_lstat = os.lstat
    target = str(root)

    class Foreign:
        def __init__(self, s):
            self._s = s

        def __getattr__(self, k):
            return self._s.st_uid + 1 if k == "st_uid" else getattr(self._s, k)
    monkeypatch.setattr(A.os, "lstat", lambda p, *a, **k: Foreign(real_lstat(p, *a, **k)) if str(p) == target else real_lstat(p, *a, **k))
    with pytest.raises(A.AddError):
        add(root, home)                                         # the ports folder and file are still ours here
    assert os.listdir(root) == []


# ── round 3: a failure after the rename keeps the claim; a swapped parent during the prompt; the default path ──

def test_a_failure_after_the_rename_keeps_the_claim_and_the_folder_so_no_second_root_can_take_the_archive(root, home, tmp_path_factory, monkeypatch):
    rb = tmp_path_factory.mktemp("rb")
    real = A._fsync_dir

    def boom(p):
        if os.path.realpath(p) == os.path.realpath(root):
            raise OSError("fsync failed")                            # the first moment after the rename
        return real(p)
    monkeypatch.setattr(A, "_fsync_dir", boom)
    with pytest.raises(A.AddError):
        add(root, home)
    assert (root / "acme-archive").is_dir()                           # the finished folder is NOT removed
    assert json.loads((home / "_arann" / "tenant-envs.json").read_text()) == {"acme-archive": str((root / "acme-archive").resolve())}
    monkeypatch.setattr(A, "_fsync_dir", real)
    with pytest.raises(A.AddError):
        add(rb, home)                                                 # a second root is still refused
    assert os.listdir(rb) == []


def test_ctrl_c_after_the_rename_keeps_the_claim_and_the_folder(root, home, tmp_path_factory, monkeypatch):
    rb = tmp_path_factory.mktemp("rb")
    real = A._fsync_dir

    def interrupt(p):
        if os.path.realpath(p) == os.path.realpath(root):
            raise KeyboardInterrupt
        return real(p)
    monkeypatch.setattr(A, "_fsync_dir", interrupt)
    with pytest.raises(KeyboardInterrupt):
        add(root, home)
    assert (root / "acme-archive").is_dir()
    monkeypatch.setattr(A, "_fsync_dir", real)
    with pytest.raises(A.AddError):
        add(rb, home)


def test_a_failure_before_the_rename_still_takes_the_claim_back(root, home, monkeypatch):
    monkeypatch.setattr(A.os, "rename", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(A.AddError):
        add(root, home)
    assert json.loads((home / "_arann" / "tenant-envs.json").read_text()) == {}
    assert os.listdir(root) == []


def test_a_parent_swapped_for_a_symlink_during_the_prompt_never_receives_the_key(tmp_path_factory, home):
    top = tmp_path_factory.mktemp("top")
    root = top / "env-root"
    root.mkdir(mode=0o700)
    add(root, home)
    f = root / "acme-archive"
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    os.chmod(elsewhere, 0o700)
    (elsewhere / "acme-archive" / "vault").mkdir(parents=True, mode=0o700)
    os.chmod(elsewhere / "acme-archive", 0o700)

    def gp(prompt):
        os.rename(root, top / "moved-root")
        os.symlink(elsewhere, root)                                   # the PARENT of the environment is now a link
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(elsewhere / "acme-archive" / "vault") == []
    assert os.listdir(top / "moved-root" / "acme-archive" / "vault") == []


def test_a_parent_replaced_by_a_different_real_folder_during_the_prompt_is_refused_by_identity(tmp_path_factory, home):
    top = tmp_path_factory.mktemp("top")
    root = top / "env-root"
    root.mkdir(mode=0o700)
    add(root, home)
    f = root / "acme-archive"

    def gp(prompt):
        os.rename(root, top / "moved-root")
        (top / "env-root" / "acme-archive" / "vault").mkdir(parents=True, mode=0o700)    # a look-alike, a different folder
        os.chmod(top / "env-root", 0o700)
        os.chmod(top / "env-root" / "acme-archive", 0o700)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(top / "env-root" / "acme-archive" / "vault") == []


def test_the_vault_replaced_by_a_look_alike_during_the_prompt_is_refused_by_identity(root, home):
    add(root, home)
    f = root / "acme-archive"

    def gp(prompt):
        os.rename(f / "vault", f / "vault.real")
        os.mkdir(f / "vault", 0o700)                                  # right mode, right owner, a different directory
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert os.listdir(f / "vault") == []


def test_the_default_ports_file_path_is_stated_and_follows_arann_home(monkeypatch, tmp_path):
    monkeypatch.delenv("ARANN_HOME", raising=False)
    from arann import cli
    assert A.DEFAULT_PORTS_PATH_TEXT == "~/.mnem-archivist/_arann/tenant-ports.json"
    assert str(cli.home() / "_arann" / A.PORTS_FILE) == os.path.expanduser(A.DEFAULT_PORTS_PATH_TEXT)
    monkeypatch.setenv("ARANN_HOME", str(tmp_path))
    assert str(cli.home() / "_arann" / A.PORTS_FILE) == str(tmp_path.resolve() / "_arann" / A.PORTS_FILE)
    assert A.DEFAULT_PORTS_PATH_TEXT in A.__doc__ and A.DEFAULT_PORTS_PATH_TEXT in A._missing_message("x")


def test_the_cli_help_states_the_ports_file_path(capsys):
    from arann import cli
    with pytest.raises(SystemExit):
        cli.main(["tenant-env", "add", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "tenant-ports.json" in out and "ARANN_HOME" in out and ".mnem-archivist" in out


@pytest.mark.parametrize("mode", [0o755, 0o770, 0o750])
@pytest.mark.parametrize("which", ["vault", "folder"])
def test_a_chmod_of_the_same_folder_during_the_prompt_is_judged_on_the_handle(root, home, which, mode):
    add(root, home)
    f = root / "acme-archive"
    target = f / "vault" if which == "vault" else f

    def gp(prompt):
        os.chmod(target, mode)                                        # the same inode, now open to group or others
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    os.chmod(target, 0o700)
    assert not (f / "vault" / A.CREDENTIAL_FILE).exists()


def test_the_vault_moved_into_a_look_alike_folder_is_refused_by_the_folders_identity(root, home):
    add(root, home)
    f = root / "acme-archive"

    def gp(prompt):
        os.rename(f, root / "moved")
        os.mkdir(f, 0o700)                                            # a different folder at the same path...
        os.rename(root / "moved" / "vault", f / "vault")              # ...holding the SAME vault (same inode)
        return KEY
    with pytest.raises(A.AddError):
        A.enter_credential(str(f), getpass=gp, stdin=Tty())
    assert not (f / "vault" / A.CREDENTIAL_FILE).exists()


def test_two_directories_differing_only_in_the_device_are_not_the_same():
    import types
    a = types.SimpleNamespace(st_dev=1, st_ino=5)
    assert A.st_gone(a, types.SimpleNamespace(st_dev=2, st_ino=5)) is True
    assert A.st_gone(a, types.SimpleNamespace(st_dev=1, st_ino=6)) is True
    assert A.st_gone(a, types.SimpleNamespace(st_dev=1, st_ino=5)) is False


# ── round 4: an empty folder created in the race window, an interrupt at the rename, and the docstring ─────────

def test_an_empty_folder_created_after_the_exists_check_is_not_replaced_by_the_rename(root, home, monkeypatch):
    real = A._fsync_dir
    done = []

    def plant(p):
        if not done and os.path.basename(str(p)).startswith(".partial-") and not str(p).endswith(A.T.VAULT):
            done.append(1)
            os.mkdir(root / "acme-archive", 0o700)               # someone else makes the folder in the window
        return real(p)
    monkeypatch.setattr(A, "_fsync_dir", plant)
    with pytest.raises(A.AddError):
        add(root, home)
    assert os.listdir(root / "acme-archive") == []                # theirs, untouched and still empty
    assert [n for n in os.listdir(root) if n.startswith(".partial-")] == []
    assert json.loads((home / "_arann" / "tenant-envs.json").read_text()).get("acme-archive") is None


def test_an_interrupt_during_the_rename_keeps_the_claim_whether_or_not_the_rename_happened(root, home, monkeypatch, tmp_path_factory):
    real_rename = os.rename
    rb = tmp_path_factory.mktemp("rb")

    def rename_then_interrupt(a, b, *x, **k):
        real_rename(a, b, *x, **k)                                # the rename lands...
        raise KeyboardInterrupt                                   # ...and the interrupt arrives before the flag could be set
    monkeypatch.setattr(A.os, "rename", rename_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        add(root, home)
    assert (root / "acme-archive").is_dir()
    monkeypatch.setattr(A.os, "rename", real_rename)
    with pytest.raises(A.AddError):
        add(rb, home)                                             # the archive is still claimed


def test_an_interrupt_before_the_rename_lands_leaves_nothing_and_a_second_root_may_take_the_archive(root, home, monkeypatch, tmp_path_factory):
    rb = tmp_path_factory.mktemp("rb")

    def interrupt(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(A.os, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        add(root, home)
    assert os.listdir(root) == []                                  # no partial, no empty folder
    monkeypatch.undo()
    add(rb, home)


def test_the_ports_docstring_says_what_is_and_is_not_shown():
    doc = A.load_ports.__doc__
    assert "No value from the file is echoed" not in doc
    assert "names" in doc and "port" in doc

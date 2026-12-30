"""An Archivist from the downloaded zip, updated and rolled back with no git (arann/zipinstall.py): what is trusted,
what is refused before anything is written, and that an interruption at any step leaves a version that works.

Every feed here is a file:// folder, and every signature is by a throwaway key."""
import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from arann import feed
from arann import installed as ins
from arann import upgrade as up
from arann import zipinstall as zi
from arann.manifest import REPO_ROOT

SEED, OTHER_SEED = bytes(range(32)), bytes(range(1, 33))
MADE = datetime.now(timezone.utc)       # one time for every release here: made twice, a description is still the same one
C = {"0.9.0": "9" * 40, "0.10.0": "a" * 40, "0.11.0": "b" * 40, "0.12.0": "c" * 40}
CONSOLE = {"0.9.0": "1" * 40, "0.10.0": "2" * 40, "0.11.0": "3" * 40, "0.12.0": "4" * 40}


def keys(seed=SEED):
    SP = ins.suite_pin()
    ed, ser = SP._ed25519()
    pub = ed.Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    return [{"name": "throwaway", "key_id": SP.key_id(pub), "public": base64.b64encode(pub).decode()}]


def release_files(version, **more):
    return {"RELEASE.json": json.dumps({"product": "mnem-archivist", "version": version,
                                        "source_commit": C[version]}),
            "ops/setup.sh": "#!/bin/sh\n", "README.md": f"version {version}\n", **more}


def zip_of(version, files=None, *, top=None, extra=()):
    """The release's zip; `extra` is raw (ZipInfo, data) entries, for what a good release never holds."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for rel, body in sorted((files or release_files(version)).items()):
            i = zipfile.ZipInfo(f"{top or f'archivist-{version}'}/{rel}")
            i.create_system = 3
            i.external_attr = (stat.S_IFREG | (0o755 if rel.endswith(".sh") or "/migrations/" in rel else 0o644)) << 16
            z.writestr(i, body)
        for i, body in extra:
            z.writestr(i, body)
    return buf.getvalue()


def pin_of(version, blob, **over):
    old = [v for v in C if ins._older(v, version)]
    kw = dict(product="mnem-archivist", version=version, commit=C[version], breaking=False, chain_write=[],
              when=MADE, migrations=[], line="nightly", console={"repo": "mnem-cloud", "commit": CONSOLE[version]},
              download={"name": f"archivist-{version}.zip", "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()},
              history={"complete": True, "releases": [
                  {"version": v, "commit": C[v], "breaking": False, "chain_write": False, "migrations": [],
                   "sources": {"archivist": {"commit": C[v]}, "console": {"commit": CONSOLE[v]}}} for v in reversed(old)]})
    kw.update(over)
    return ins.suite_pin().build(**kw)


def publish(folder: Path, version, *, blob=None, serve=None, seed=SEED, **over):
    """A feed folder naming `version`; `serve` is what is really there when it is not the zip that was signed."""
    blob = zip_of(version) if blob is None else blob
    folder.mkdir(parents=True, exist_ok=True)
    env = ins.suite_pin().sign(pin_of(version, blob, **over), seed)
    (folder / "latest.json").write_text(json.dumps(feed.dry_run_record(env)))
    (folder / f"archivist-{version}.zip").write_bytes(blob if serve is None else serve)
    return (folder / "latest.json").as_uri()


@pytest.fixture
def place(tmp_path):
    """The folder where a person unzipped 0.9.0, and its feed."""
    base = tmp_path / "apps"
    root = base / "archivist-0.9.0"
    zi.unpack(zi.open_zip(zip_of("0.9.0"), product="mnem-archivist", version="0.9.0", commit=C["0.9.0"]),
              (base.mkdir(), root)[1])
    return root, tmp_path / "feed"


def go(root, url, **kw):
    kw = {"setup": lambda folder, log: None, "check": lambda folder, v, c: None, "pins": keys(),
          "say": lambda s: None, **kw}
    return zi.apply(root, url=url, **kw)


def by_hand(base, version, name=None):
    """A copy the person downloaded and unzipped themselves, with a note of theirs in it."""
    d = base / (name or f"archivist-{version}")
    zi.unpack(zi.open_zip(zip_of(version), product="mnem-archivist", version=version, commit=C[version]), d)
    (d / "my-notes.txt").write_text("mine")
    return d


def running(root):
    """The version a command started from `root` runs."""
    return json.loads((zi.current_root(root) / "RELEASE.json").read_text())["version"]


def names(root):
    return sorted(p.name for p in root.parent.iterdir())


# ---- what a copy is ---------------------------------------------------------------------------------------------

def test_a_downloaded_copy_knows_its_version_without_git_even_inside_a_repository(place):
    root, _ = place
    subprocess.run(["git", "init", "-q", str(root.parent)], check=True)
    V = ins.version_tool()
    assert V.current(root) == {"version": "0.9.0", "base_tag": "v0.9.0", "patch": 0, "commit": C["0.9.0"], "dirty": False}
    assert V._product(root) == "mnem-archivist" and zi.is_zip(root)
    here = up.checkout(root)
    assert (here["version"], here["commit"], here["install"], here["pin"]) == ("0.9.0", C["0.9.0"], "zip", None)
    assert not zi.is_zip(REPO_ROOT) and "install" not in up.checkout()              # this suite runs in a checkout


@pytest.mark.parametrize("body", ["{", "[]", '{"product": "p", "version": "x", "source_commit": "' + "a" * 40 + '"}',
                                  '{"product": "p", "version": "1.0.0", "source_commit": "short"}'])
def test_a_release_file_that_names_no_release_is_not_an_identity(tmp_path, body):
    (tmp_path / "RELEASE.json").write_text(body)
    assert ins.version_tool().zip_release(tmp_path) is None


# ---- installing ---------------------------------------------------------------------------------------------------

def test_an_update_lands_beside_the_old_version_and_a_rollback_goes_back(place):
    root, line = place
    out = go(root, publish(line, "0.10.0"))
    new = root.parent / "archivist-0.10.0"
    assert out["applied"] and out["from"] == "0.9.0" and out["to"] == "0.10.0" and out["folder"] == str(new)
    assert running(root) == running(new) == "0.10.0" and root.exists()
    assert os.access(new / "ops/setup.sh", os.X_OK) and not os.access(new / "README.md", os.X_OK)
    assert zi.previous_root(new) == root
    back = zi.rollback(new, check=lambda *a: None)
    assert back["rolled_back"] and back["to"] == "0.9.0" and running(new) == "0.9.0"
    assert zi.rolled_back_from(root) == "0.10.0"
    again = zi.rollback(new, check=lambda *a: None)      # a converge that did not finish asks again: nothing moves
    assert again["rolled_back"] is False and "nothing further to go back to" in again["reason"] and running(new) == "0.9.0"


def test_going_forward_again_uses_the_version_that_is_still_there(place):
    root, line = place
    url = publish(line, "0.10.0")
    go(root, url)
    zi.rollback(root, check=lambda *a: None)

    def never(*a):
        raise AssertionError("it was set up already")
    out = go(root, url, setup=never, fetch=never)
    assert out["applied"] and running(root) == "0.10.0" and zi.rolled_back_from(root) is None


def test_two_updates_keep_every_version_and_roll_back_one_step(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    go(root, publish(line, "0.11.0"))              # started from the first folder: it updates what is current
    assert running(root) == "0.11.0"
    zi.rollback(root, check=lambda *a: None)
    assert running(root) == "0.10.0"


def test_nothing_newer_is_not_an_error_and_writes_nothing(place):
    root, line = place
    before = names(root)
    assert go(root, publish(line, "0.9.0")) == {"applied": False, "current": "0.9.0",
                                               "reason": "already on 0.9.0, the newest release"}
    assert names(root) == before


# ---- what is refused, before anything is written ----------------------------------------------------------------------

def _swap(blob):
    b = bytearray(blob)
    b[len(b) // 2] ^= 1
    return bytes(b)


REFUSED = {
    "a tampered zip": (dict(serve=_swap(zip_of("0.10.0"))), "not the one the signed release names"),
    "a longer zip": (dict(serve=zip_of("0.10.0") + b"x"), "not the one the signed release names"),
    "a shorter zip": (dict(serve=zip_of("0.10.0")[:-1]), "not the one the signed release names"),
    "a signed hash of another file": (dict(download={"name": "archivist-0.10.0.zip", "size": len(zip_of("0.10.0")),
                                                     "sha256": "0" * 64}), "not the one the signed release names"),
    "a key nobody pinned": (dict(seed=OTHER_SEED), "does not pin"),
    "a pin that names no zip": (dict(download=None), "does not name the download's sha256"),
    "a zip under another name": (dict(download={"name": "../x.zip", "size": 1, "sha256": "0" * 64}), "not complete"),
    "a zip too large": (dict(download={"name": "archivist-0.10.0.zip", "size": zi.MAX_ZIP + 1, "sha256": "0" * 64}),
                        "more than the"),
    "another line": (dict(line="weekly"), "for the weekly line"),
    "no line": (dict(line=None), "unnamed line"),
    "another product": (dict(product="reading-room"), "The release the feed names is not used"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_refused_with_nothing_unpacked_and_a_plain_sentence(place, case):
    root, line = place
    over, why = REFUSED[case]
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with pytest.raises(zi.ZipInstallError) as e:
        go(root, publish(line, "0.10.0", **over))
    assert why in str(e.value) and "Nothing was changed" in str(e.value)
    assert running(root) == "0.9.0" and not (root.parent / "archivist-0.10.0").exists()
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


def test_a_pin_changed_after_it_was_signed_is_refused(place):
    root, line = place
    url = publish(line, "0.10.0")
    rec = json.loads((line / "latest.json").read_text())
    evil = zip_of("0.10.0", release_files("0.10.0", **{"README.md": "evil"}))
    rec["suite_pin"]["pin"]["download"].update(size=len(evil), sha256=hashlib.sha256(evil).hexdigest())
    (line / "latest.json").write_text(json.dumps(rec))
    (line / "archivist-0.10.0.zip").write_bytes(evil)
    with pytest.raises(zi.ZipInstallError, match="does not match the pin"):
        go(root, url)


def test_an_older_release_is_never_installed_whatever_the_feed_says(place):
    root, line = place
    go(root, publish(line, "0.11.0"))
    with pytest.raises(zi.ZipInstallError, match="older than the 0.11.0 you run"):
        go(root, publish(line, "0.10.0"))
    assert running(root) == "0.11.0"


def test_only_the_release_the_plan_showed_is_installed(place):
    root, line = place
    with pytest.raises(zi.ZipInstallError, match="now names 0.11.0, not 0.10.0"):
        go(root, publish(line, "0.11.0"), to="v0.10.0")


def _info(name, mode=stat.S_IFREG | 0o644):
    i = zipfile.ZipInfo(name)
    i.create_system = 3
    i.external_attr = mode << 16
    return i


@pytest.mark.parametrize("extra", [
    (_info("archivist-0.10.0/../../escaped"), b"x"),
    (_info("../escaped"), b"x"),
    (_info("/escaped"), b"x"),
    (_info("archivist-0.10.0/a\\..\\escaped"), b"x"),
    (_info("elsewhere/file"), b"x"),
    (_info("archivist-0.10.0/link", stat.S_IFLNK | 0o777), b"/etc/hosts"),
    (_info("archivist-0.10.0/device", stat.S_IFCHR | 0o644), b""),
    (_info("archivist-0.10.0/fifo", stat.S_IFIFO | 0o644), b""),
    (_info("archivist-0.10.0/readme.md"), b"another case of a name that is there"),
    (_info("archivist-0.10.0/.git/config"), b"x"),
    (_info("archivist-0.10.0/services/arann/.venv/bin/python"), b"x"),
], ids=lambda e: e[0].filename if isinstance(e, tuple) else None)
def test_even_a_signed_zip_is_not_unpacked_when_it_holds_something_unsafe(place, extra):
    root, line = place
    before = names(root)
    with pytest.raises(zi.ZipInstallError, match="was not unpacked. Nothing was changed"):
        go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", extra=[extra])))
    assert running(root) == "0.9.0" and set(names(root)) - set(before) <= {zi.STATE}
    assert not list(root.parent.parent.rglob("escaped*"))


def test_a_zip_that_unpacks_too_large_or_holds_too_many_files_is_refused(place, monkeypatch):
    root, line = place
    url = publish(line, "0.10.0")
    monkeypatch.setattr(zi, "MAX_UNPACKED", 10)
    with pytest.raises(zi.ZipInstallError, match="unpacks to more than"):
        go(root, url)
    monkeypatch.setattr(zi, "MAX_UNPACKED", 1 << 20)
    monkeypatch.setattr(zi, "MAX_FILES", 2)
    with pytest.raises(zi.ZipInstallError, match="more than 2"):
        go(root, url)


def test_a_zip_whose_own_release_file_names_another_commit_is_refused(place):
    root, line = place
    files = release_files("0.10.0", **{"RELEASE.json": json.dumps({"product": "mnem-archivist", "version": "0.10.0",
                                                                  "source_commit": "f" * 40})})
    with pytest.raises(zi.ZipInstallError, match="RELEASE.json names"):
        go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", files)))


def test_a_folder_the_person_made_is_never_written_over(place):
    root, line = place
    theirs = root.parent / "archivist-0.10.0"
    theirs.mkdir()
    (theirs / "notes.txt").write_text("mine")
    with pytest.raises(zi.ZipInstallError, match="already there and was not made by this update"):
        go(root, publish(line, "0.10.0"))
    assert (theirs / "notes.txt").read_text() == "mine" and running(root) == "0.9.0"


def test_a_second_update_at_the_same_time_waits_outside(place):
    root, line = place
    with zi.Install(root).lock():
        with pytest.raises(zi.ZipInstallError, match="Another update of this Archivist is running"):
            go(root, publish(line, "0.10.0"))


def test_a_download_that_never_ends_is_read_no_further_than_the_signed_size(tmp_path):
    f = tmp_path / "big"
    f.write_bytes(b"x" * (3 << 20))
    with pytest.raises(zi.ZipInstallError, match="was not opened"):
        zi.download(f.as_uri(), {"size": 10, "sha256": "0" * 64})
    with pytest.raises(zi.ZipInstallError, match="neither"):
        zi.download("http://example.org/x.zip", {"size": 10, "sha256": "0" * 64})


# ---- an interruption at every step ----------------------------------------------------------------------------------

STEPS = ["download", "open", "note preparing", "unpack", "list the files", "move into place", "setup", "self-test",
         "migrations", "save the pin", "join", "note ready", "switch"]


def _stop_at(step, monkeypatch, error=KeyboardInterrupt):
    """`error` at `step`, once: Ctrl-C (or the power), or a full disk."""
    kw, hit = {}, {"n": 0}

    def boom(*a, **k):
        hit["n"] += 1
        raise error(step)

    def once(obj, name, when=lambda *a: True):
        real = getattr(obj, name)

        def f(*a, **k):
            if hit["n"] == 0 and when(*a):
                boom()
            return real(*a, **k)
        monkeypatch.setattr(obj, name, f)
    ready = lambda i, body: body["members"].get("0.10.0", {}).get("state")               # noqa: E731
    if step == "download":
        kw["fetch"] = boom
    elif step == "open":
        once(zi, "open_zip")
    elif step == "note preparing":
        once(zi.Install, "write", lambda i, b: ready(i, b) == "preparing")
    elif step == "unpack":
        real = zi.unpack

        def half(files, dest, marker=None):
            if hit["n"] == 0:
                real(files[:1], dest, marker)                # some files are there, the rest are not
                boom()
            return real(files, dest, marker)
        monkeypatch.setattr(zi, "unpack", half)
    elif step == "list the files":
        once(zi, "_write", lambda p, b: p.parent.name == "files")
    elif step == "join":
        once(zi.Install, "switch", lambda i, f: f.name == "archivist-0.9.0")
    elif step == "move into place":
        once(zi.os, "rename", lambda a, b: str(b).endswith("archivist-0.10.0"))
    elif step == "setup":
        kw["setup"] = boom
    elif step == "self-test":
        kw["check"] = boom
    elif step == "migrations":
        kw["migrate"] = boom
    elif step == "save the pin":
        once(zi, "_write", lambda p, b: p.parent.name == "pins")
    elif step == "note ready":
        once(zi.Install, "write", lambda i, b: ready(i, b) == "ready")
    elif step == "switch":
        once(zi.Install, "switch", lambda i, f: f.name == "archivist-0.10.0")
    return kw, hit


@pytest.mark.parametrize("step", STEPS)
def test_an_interruption_at_any_step_leaves_the_old_version_working_and_the_next_try_finishes(place, monkeypatch, step):
    root, line = place
    url = publish(line, "0.10.0")
    old = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    kw, hit = _stop_at(step, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        go(root, url, **kw)
    assert hit["n"] == 1
    assert running(root) == "0.9.0" and {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == old
    assert up.checkout(root)["version"] == "0.9.0"
    out = go(root, url)                                             # nothing left behind stops the next try
    assert out["applied"] and running(root) == "0.10.0"
    new = root.parent / "archivist-0.10.0"
    assert (new / "README.md").read_text() == "version 0.10.0\n" and zi.previous_root(new) == root
    zi.rollback(root, check=lambda *a: None)
    assert running(root) == "0.9.0"


@pytest.mark.parametrize("step", STEPS)
def test_a_failure_at_any_step_changes_nothing_and_leaves_nothing_that_stops_the_next_try(place, monkeypatch, step):
    """Not Ctrl-C but an error (a full disk): the half-made folder AND its note go, so a copy the person then unzips by
    hand is theirs, and so is the next update."""
    root, line = place
    url = publish(line, "0.10.0")
    old = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    kw, hit = _stop_at(step, monkeypatch, OSError)
    with pytest.raises((zi.ZipInstallError, OSError)) as e:
        go(root, url, **kw)
    assert hit["n"] == 1
    if step not in ("download", "open"):                            # those raise nothing but their own refusals
        assert "You are still on 0.9.0, which was not changed" in str(e.value)
    assert running(root) == "0.9.0" and {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == old
    assert set(names(root)) <= {root.name, zi.STATE} and not list((root.parent / zi.STATE).glob("staging*"))
    assert (zi.Install(root).read() or {"members": {}})["members"] == {} and zi.Install(root).target() is None
    theirs = by_hand(root.parent, "0.10.0")
    assert running(theirs) == "0.10.0"
    with pytest.raises(zi.ZipInstallError, match="was left alone. Nothing was changed. Move or rename it"):
        go(root, url)
    assert (theirs / "my-notes.txt").read_text() == "mine"
    theirs.rename(root.parent / "set-aside")
    assert go(root, url)["applied"] and running(root) == "0.10.0"


def test_a_folder_the_person_makes_while_the_release_downloads_is_kept(place):
    root, line = place

    def fetch(url, want):
        by_hand(root.parent, "0.10.0")
        return zi.download(url, want)
    with pytest.raises(zi.ZipInstallError, match="was not made by this update"):
        go(root, publish(line, "0.10.0"), fetch=fetch)
    assert (root.parent / "archivist-0.10.0/my-notes.txt").read_text() == "mine" and running(root) == "0.9.0"


def test_a_folder_the_person_makes_while_the_release_unpacks_is_kept(place, monkeypatch):
    root, line = place
    real = zi.unpack

    def unpack(files, dest, marker=None):
        real(files, dest, marker)
        if marker:
            (root.parent / "archivist-0.10.0").mkdir()                 # an empty one: a rename would replace it silently
    monkeypatch.setattr(zi, "unpack", unpack)
    with pytest.raises(zi.ZipInstallError, match="was not made by this update"):
        go(root, publish(line, "0.10.0"))
    assert list((root.parent / "archivist-0.10.0").iterdir()) == []


def test_a_folder_put_where_an_interrupted_update_was_is_the_persons(place, monkeypatch):
    root, line = place
    url = publish(line, "0.10.0")

    def stop(*a):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        go(root, url, setup=stop)
    half = root.parent / "archivist-0.10.0"
    assert zi._half_made(half)
    zi.shutil.rmtree(half)
    theirs = by_hand(root.parent, "0.10.0")
    assert running(theirs) == "0.10.0"                              # it runs itself, not the older version
    with pytest.raises(zi.ZipInstallError, match="was left alone"):
        go(root, url)
    assert (theirs / "my-notes.txt").exists()


def test_the_marker_is_looked_for_just_before_a_folder_is_deleted(tmp_path):
    d = tmp_path / "archivist-0.10.0"
    mark = {"schema": zi.MARK_SCHEMA, "token": "t", "folder": d.name, "finished": False}
    zi.unpack([("a/b", 0o644, b"x")], d, mark)
    zi._remove_half_made(d)
    assert not d.exists()
    for bad in (None, {**mark, "finished": True}, {**mark, "folder": "another"}, {**mark, "schema": "x"}):
        zi.unpack([("mine", 0o644, b"x")], d, bad)
        with pytest.raises(zi.ZipInstallError, match="was left alone"):
            zi._remove_half_made(d)
        assert (d / "mine").exists()
        zi.shutil.rmtree(d)
    real = tmp_path / "elsewhere" / d.name
    real.parent.mkdir()
    zi.unpack([("mine", 0o644, b"x")], real, mark)
    d.symlink_to(real)
    with pytest.raises(zi.ZipInstallError, match="was left alone"):      # a link is not the folder it names
        zi._remove_half_made(d)
    assert (real / "mine").exists()


def test_a_release_cannot_bring_the_marker_itself(place):
    root, line = place
    files = release_files("0.10.0", **{zi.MARK: "{}"})
    with pytest.raises(zi.ZipInstallError, match="belongs to an installed copy"):
        go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", files)))


# ---- two updates at once, and versions the person removed --------------------------------------------------------------

@pytest.mark.parametrize("other", ["0.11.0", "0.10.0"])
def test_an_update_that_waited_for_another_compares_again(place, tmp_path, monkeypatch, other):
    """B read a feed naming 0.10.0; before it had the lock, A installed `other`."""
    root, line = place
    url, theirs = publish(line, "0.10.0"), publish(tmp_path / "newer", other)
    real, state = zi.Install.lock, {"first": True}

    def lock(i):
        if state.pop("first", None):
            go(root, theirs)
            _fake_arann(root.parent / f"archivist-{other}")
        return real(i)
    monkeypatch.setattr(zi.Install, "lock", lock)
    if other == "0.11.0":
        with pytest.raises(zi.ZipInstallError, match="older than the 0.11.0 you run"):
            go(root, url)
    else:
        assert go(root, url)["reason"] == "already on 0.10.0, the newest release"
    assert running(root) == other
    assert zi.rollback(root, check=lambda *a: None)["to"] == "0.9.0" and running(root) == "0.9.0"


def _finished(folder):
    return json.loads((folder / zi.MARK).read_text())["finished"]


def test_a_crash_right_after_the_switch_never_leaves_the_version_in_use_deletable(place, monkeypatch):
    root, line = place
    url, new = publish(line, "0.10.0"), root.parent / "archivist-0.10.0"

    def stop(folder):
        raise KeyboardInterrupt
    with monkeypatch.context() as mp:
        mp.setattr(zi, "_finish", stop)
        with pytest.raises(KeyboardInterrupt):
            go(root, url)
    assert running(root) == "0.10.0" and _finished(new) is False
    zi.hand_over([], root=root, env={}, execv=lambda *a: None, note=lambda t: None)   # an older version's command says nothing
    assert _finished(new) is False
    zi.hand_over([], root=new, env={}, note=lambda t: None)                           # its own next command
    assert _finished(new) is True

    def unfinish():
        (new / zi.MARK).write_text(json.dumps({**json.loads((new / zi.MARK).read_text()), "finished": False}))
    unfinish()
    zi.rollback(root, check=lambda *a: None)                                          # going back from it
    assert _finished(new) is True
    unfinish()
    go(root, url)                                                                     # and forward to it
    assert _finished(new) is True
    unfinish()
    go(root, publish(line, "0.11.0"))                                                 # and on from it
    assert _finished(new) is True
    (new / "my-notes.txt").write_text("mine")
    (root.parent / zi.STATE).rename(root.parent / "moved-aside")                      # what one of our messages advises
    with pytest.raises(zi.ZipInstallError, match="was left alone"):
        go(root, url)
    assert (new / "my-notes.txt").exists()


@pytest.mark.parametrize("theirs", ["my-notes.txt", "README.md"])
def test_an_interrupted_folder_that_holds_something_of_the_persons_is_left_alone(place, theirs):
    root, line = place
    url, half = publish(line, "0.10.0"), root.parent / "archivist-0.10.0"

    def stop(folder, log):
        for made in ("services/arann/.venv/bin/python", "services/arann/mnem_arann.egg-info/PKG-INFO", ".DS_Store"):
            (folder / made).parent.mkdir(parents=True, exist_ok=True)
            (folder / made).write_text("made by setup")
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        go(root, url, setup=stop)
    was = (half / theirs).read_text() if (half / theirs).exists() else None
    (half / theirs).write_text("mine")
    with pytest.raises(zi.ZipInstallError, match=f"holds files that update did not put there .{theirs}.*left alone. Nothing was"):
        go(root, url)
    assert (half / theirs).read_text() == "mine" and running(root) == "0.9.0"
    (half / theirs).write_text(was) if was else (half / theirs).unlink()              # as `unzip -o` over it leaves it
    assert go(root, url)["applied"]


def test_a_file_the_person_adds_while_a_release_is_set_up_survives_its_failure(place):
    root, line = place

    def bad(folder, log):
        (folder / "my-notes.txt").write_text("mine")
        raise zi.ZipInstallError("its setup failed")
    with pytest.raises(zi.ZipInstallError, match="its setup failed"):
        go(root, publish(line, "0.10.0"), setup=bad)
    assert (root.parent / "archivist-0.10.0/my-notes.txt").read_text() == "mine" and running(root) == "0.9.0"


@pytest.mark.parametrize("moment", ["rename", "rmtree", "rmdir"])
def test_an_interrupted_clean_up_never_blocks_the_next_try(place, monkeypatch, moment):
    root, line = place
    url = publish(line, "0.10.0")

    def stop(*a, **k):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        go(root, url, setup=stop)
    real = os.rmdir

    def last(path, *a, **k):                                     # the folder itself, its marker gone already
        if Path(path).name.startswith(("archivist-", "staging-")):
            stop()
        return real(path, *a, **k)
    with monkeypatch.context() as mp:
        mp.setattr(zi.shutil if moment == "rmtree" else zi.os, moment, last if moment == "rmdir" else stop)
        with pytest.raises(KeyboardInterrupt):
            go(root, url)
    assert running(root) == "0.9.0"
    assert go(root, url)["applied"] and running(root) == "0.10.0"


def test_everything_is_on_the_disk_before_a_version_is_noted_as_ready(place, monkeypatch):
    root, line = place
    did, real = [], zi.Install.write
    monkeypatch.setattr(zi.os, "sync", lambda: did.append("sync"))
    monkeypatch.setattr(zi.Install, "write", lambda i, body: did.append(
        (body["members"].get("0.10.0") or {}).get("state")) or real(i, body))
    go(root, publish(line, "0.10.0"), setup=lambda folder, log: did.append("setup"))
    assert did == ["preparing", "setup", "sync", "ready"]


def test_a_version_the_person_unzipped_again_is_still_the_one_to_go_back_to(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    ours = root.parent / "archivist-0.10.0"
    zi.shutil.rmtree(ours)                                                # its kit was damaged, say
    theirs = by_hand(root.parent, "0.10.0")
    assert go(theirs, publish(line, "0.11.0"))["from"] == "0.10.0"
    back = zi.rollback(theirs, check=lambda *a: None)
    assert back["to"] == "0.10.0" and running(root) == "0.10.0" and (ours / "my-notes.txt").read_text() == "mine"
    e = zi.Install(root).read()["members"]["0.10.0"]
    assert e["by"] == "unzipped by hand" and "token" not in e and e["came_from"] == "0.9.0"


def test_another_version_put_where_the_current_one_was_is_not_taken_for_it(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    zi.shutil.rmtree(root.parent / "archivist-0.10.0")
    by_hand(root.parent, "0.9.0", "archivist-0.10.0")
    go(root, publish(line, "0.11.0"))
    with pytest.raises(zi.ZipInstallError, match="is not here any more"):
        zi.rollback(root, check=lambda *a: None)


def test_a_version_deleted_after_a_rollback_is_installed_again(place):
    root, line = place
    url = publish(line, "0.10.0")
    go(root, url)
    zi.rollback(root, check=lambda *a: None)
    zi.shutil.rmtree(root.parent / "archivist-0.10.0")
    out = go(root, url)
    assert out["applied"] and running(root) == "0.10.0" and (root.parent / "archivist-0.10.0/README.md").exists()


def test_a_copy_unzipped_where_a_rolled_back_version_was_runs_itself(place):
    root, line = place
    url = publish(line, "0.10.0")
    go(root, url)
    zi.rollback(root, check=lambda *a: None)
    zi.shutil.rmtree(root.parent / "archivist-0.10.0")
    theirs = by_hand(root.parent, "0.10.0")
    assert running(theirs) == "0.10.0" and running(root) == "0.9.0"          # never handed to 0.9.0 without a word
    with pytest.raises(zi.ZipInstallError, match="was left alone"):
        go(root, url)
    assert (theirs / "my-notes.txt").exists()
    assert go(theirs, publish(line, "0.11.0"))["from"] == "0.10.0" and running(root) == "0.11.0"      # and joins from there


def test_when_the_version_in_use_is_deleted_the_one_that_is_left_runs_and_says_so(place):
    root, line = place
    url = publish(line, "0.10.0")
    go(root, url)
    zi.shutil.rmtree(root.parent / "archivist-0.10.0")
    assert running(root) == "0.9.0" and zi.current_arann(root) is None
    with pytest.raises(zi.ZipInstallError, match="The folder of 0.10.0.*0.9.0. is already what runs. Nothing was changed"):
        zi.rollback(root)
    out = go(root, url)
    assert out["applied"] and out["from"] == "0.9.0" and running(root) == "0.10.0"
    assert zi.rollback(root, check=lambda *a: None)["to"] == "0.9.0"


def test_a_kept_version_is_used_again_only_unchanged_the_same_release_and_starting(place):
    root, line = place
    url = publish(line, "0.10.0")
    go(root, url)
    new = root.parent / "archivist-0.10.0"
    zi.rollback(root, check=lambda *a: None)

    def bad(*a):
        raise zi.ZipInstallError("it did not start")
    with pytest.raises(zi.ZipInstallError, match="it did not start. You are still on 0.9.0"):
        go(root, url, check=bad)
    assert new.exists() and running(root) == "0.9.0"                 # a finished version is never deleted
    other = publish(line, "0.10.0", blob=zip_of("0.10.0", release_files("0.10.0", more="x")))
    with pytest.raises(zi.ZipInstallError, match="did not come from this release"):
        go(root, other)
    url = publish(line, "0.10.0")
    assert zi.edited(new) == []
    (new / "README.md").write_text("edited")
    (new / "ops/migrations/v0.10.0").mkdir(parents=True)
    (new / "ops/migrations/v0.10.0/01-planted").write_text("x")
    assert zi.edited(new) == ["README.md", "ops/migrations/v0.10.0/01-planted"]
    with pytest.raises(zi.ZipInstallError, match="not as they were installed .README.md, ops/migrations.*Move that folder"):
        go(root, url)
    assert running(root) == "0.9.0"
    new.rename(root.parent / "set-aside")
    assert go(root, url)["applied"] and (new / "README.md").read_text() == "version 0.10.0\n"


def test_files_changed_in_this_version_are_named_and_stop_an_automatic_update():
    body = {"available": True, "code_moves": True, "install": "zip", "latest": "0.11.0", "services": [], "edited": True,
            "release": {"signed": True, "tag": "v0.11.0"}}
    assert "were changed since it was installed" in up.auto_allowed(body)[1]
    assert up.auto_allowed({**body, "edited": False})[0]


def with_list(files):
    """A release's files and its own list of them, as ops/release-zip.py makes it."""
    return {**files, "FILES.json": json.dumps({"schema": "mnem-release-files/v1", "files": {
        rel: {"size": len(b.encode()), "sha256": hashlib.sha256(b.encode()).hexdigest()} for rel, b in files.items()}})}


def test_a_copy_unzipped_by_hand_is_compared_with_the_list_in_its_zip(place):
    root, _ = place
    assert zi.edited(root) is None and zi.differs(root, ["ops"]) is None             # an older zip has no list
    root = root.parent / "by-hand"
    zi.unpack(zi.open_zip(zip_of("0.9.0", with_list(release_files("0.9.0"))), product="mnem-archivist", version="0.9.0",
                          commit=C["0.9.0"]), root)
    (root / "my-notes.txt").write_text("mine")                                       # a note beside the release changes nothing
    assert zi.edited(root) == [] and zi.differs(root, ["ops"]) == []
    (root / "README.md").write_text("edited")
    assert zi.edited(root) == ["README.md"] and zi.differs(root, ["ops"]) == []
    (root / "ops/setup.sh").unlink()
    (root / "ops/new.py").write_text("x")
    assert zi.edited(root) == ["README.md", "ops/setup.sh"] and zi.differs(root, ["ops"]) == ["ops/new.py", "ops/setup.sh"]
    (root / "FILES.json").write_text("[]")
    assert zi.edited(root) == ["FILES.json"]


def test_what_was_noted_when_it_was_unpacked_counts_before_the_list_in_the_folder(place):
    """Whoever edits a file and the list beside it is still seen in a copy arann installed."""
    root, line = place
    go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", with_list(release_files("0.10.0")))))
    new = root.parent / "archivist-0.10.0"
    assert zi.edited(new) == []
    (new / "README.md").write_text("edited")
    (new / "FILES.json").write_text(with_list({**release_files("0.10.0"), "README.md": "edited"})["FILES.json"])
    assert zi.edited(new) == ["FILES.json", "README.md"]


# ---- a program a download cannot fetch --------------------------------------------------------------------------------

def test_the_noted_list_is_only_for_the_folder_arann_made(place):
    """The person deleted 0.10.0 and unzipped it again there: what was noted for arann's folder does not describe theirs."""
    import shutil
    root, line = place
    new = Path(go(root, publish(line, "0.10.0"))["folder"])
    assert zi.file_list(new) == zi.Install(new).listed("0.10.0")
    shutil.rmtree(new)
    by_hand(root.parent, "0.10.0")
    assert zi.file_list(new) is None and zi.edited(new) is None


def test_a_link_to_the_very_same_bytes_is_not_the_releases_file(tmp_path):
    (tmp_path / "real").write_text("same")
    (tmp_path / "f").symlink_to(tmp_path / "real")
    sha = hashlib.sha256(b"same").hexdigest()
    assert zi._not_same(tmp_path, {"f": sha, "real": sha}) == ["f"]


@pytest.mark.parametrize("body", [None, "{", "[]", '{"files": []}', '{"files": {"a": 1}}'])
def test_a_list_that_should_be_there_counts_as_changed_and_an_older_release_never_had_one(place, body):
    root, _ = place
    assert zi.edited(root) is None                                                 # 0.9.0 here: from before the list
    me = json.loads((root / "RELEASE.json").read_text())
    (root / "RELEASE.json").write_text(json.dumps({**me, "files": "FILES.json"}))
    if body is not None:
        (root / "FILES.json").write_text(body)
    assert zi.edited(root) == ["FILES.json"] == zi.differs(root, ["ops"])
    (root / "FILES.json").write_text(json.dumps({"files": {"a\0b": {"sha256": "0"}}}))
    assert zi.edited(root) == ["a\0b"]                                             # a name no file can have: said, no crash


def test_a_file_put_into_the_half_made_folder_during_the_download_is_never_deleted(place):
    """The folder is looked at again right before it is deleted: the download in between can take minutes."""
    root, line = place
    url = publish(line, "0.10.0")

    def cut(folder, log):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        go(root, url, setup=cut)
    half = root.parent / "archivist-0.10.0"

    def fetch(u, want):
        (half / "my-notes.txt").write_text("mine")
        return zi.download(u, want)
    with pytest.raises(zi.ZipInstallError, match="my-notes.txt"):
        go(root, url, fetch=fetch)
    assert (half / "my-notes.txt").read_text() == "mine" and running(root) == "0.9.0"


def test_a_version_is_noted_as_ready_before_it_is_switched_to(place, monkeypatch):
    root, line = place
    seen, switch = [], zi.Install.switch

    def looks(self, folder):
        e = self.read()["members"].get(folder.name.removeprefix("archivist-"), {})
        seen.append((folder.name, e.get("state")))
        return switch(self, folder)
    monkeypatch.setattr(zi.Install, "switch", looks)
    go(root, publish(line, "0.10.0"))
    assert seen[-1] == ("archivist-0.10.0", "ready")


def _media(**more):
    return {"binary:mnem-media-server": {"platforms": {}, **more}}


def test_only_a_release_that_requires_its_new_program_is_refused_before_anything_is_written(place):
    root, line = place
    before = names(root)
    url = publish(line, "0.10.0", binaries=_media(required=True))
    with pytest.raises(zi.ZipInstallError, match=r"0.10.0 runs only with the new program.*mnem-media-server.*Nothing was changed"):
        go(root, url)
    seen = zi.look(root, url=url, pins=keys())
    assert "cannot fetch a program, so it is not installed here" in seen["warnings"][0] and names(root) == before
    go(root, publish(line, "0.10.0", binaries={**_media(), "binary:metarium-node": {"required": True}}))
    assert running(root) == "0.10.0"


def test_a_required_program_of_a_release_on_the_way_counts_and_one_already_run_does_not(place):
    root, line = place
    hist = lambda **s: {"complete": True, "releases": [                                                 # noqa: E731
        {"version": "0.10.0", "commit": C["0.10.0"], "sources": _media(required=True)},
        {"version": "0.9.0", "commit": C["0.9.0"], "sources": _media(required=True)}]}
    pin = pin_of("0.11.0", b"x", history=hist())
    assert "Release 0.10.0 runs only with" in zi.needs_program(pin, "0.9.0") and zi.needs_program(pin, "0.10.0") is None
    assert zi.needs_program(pin, "0.9.0", only={"binary:another"}) is None
    with pytest.raises(zi.ZipInstallError, match="Release 0.10.0 runs only with"):
        go(root, publish(line, "0.11.0", history=hist()))


# ---- whose record it is -------------------------------------------------------------------------------------------------

def test_a_record_someone_else_could_have_written_is_not_used(place, monkeypatch):
    root, line = place
    go(root, publish(line, "0.10.0"))
    d = root.parent / zi.STATE
    assert zi.Install(root)._owners() == {os.geteuid()}
    d.chmod(0o777)
    assert running(root) == "0.9.0"                                    # it steers nothing
    with pytest.raises(zi.ZipInstallError, match="Other people on this computer can write.*Nothing was changed.*chmod go-w"):
        go(root, publish(line, "0.11.0"))
    d.chmod(0o700)
    assert running(root) == "0.10.0"
    with monkeypatch.context() as mp:
        mp.setattr(zi.Install, "_owners", lambda i: {os.geteuid() + 1})
        assert running(root) == "0.9.0"
        with pytest.raises(zi.ZipInstallError, match="is not a folder of yours"):
            go(root, publish(line, "0.11.0"))
    d.rename(root.parent / "real")
    d.symlink_to(root.parent / "real")
    assert running(root) == "0.9.0"


@pytest.mark.parametrize("name", ["../elsewhere", "a/b", "..", ".", ""])
def test_a_record_that_names_a_folder_outside_is_not_used(place, name):
    root, line = place
    go(root, publish(line, "0.10.0"))
    f = root.parent / zi.STATE / "state.json"
    body = json.loads(f.read_text())
    body["members"]["0.10.0"]["dir"] = name
    f.write_text(json.dumps(body))
    with pytest.raises(zi.ZipInstallError, match="cannot be read"):
        zi.Install(root).read()
    assert running(root) == "0.9.0"


def test_only_a_finished_version_is_ever_the_current_one(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    f = root.parent / zi.STATE / "state.json"
    body = json.loads(f.read_text())
    body["members"]["0.10.0"]["state"] = "preparing"
    f.write_text(json.dumps(body))
    assert zi.Install(root).current() is None and running(root) == "0.9.0"


def test_a_saved_pin_is_checked_again_each_time(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    ask = lambda **kw: zi.saved_pin("0.10.0", kw.pop("commit", C["0.10.0"]), root, **{"pins": keys(), **kw})   # noqa: E731
    assert ask()["pin"]["version"] == "0.10.0"
    assert ask(commit="f" * 40) is None and ask(pins=keys(OTHER_SEED)) is None
    f = root.parent / zi.STATE / "pins/0.10.0.json"
    env = json.loads(f.read_text())
    env["pin"]["breaking"] = True
    f.write_text(json.dumps(env))
    assert ask() is None


# ---- unpacking, setting up and the self-test ---------------------------------------------------------------------------

def test_unpacking_never_writes_over_or_through_what_is_there(tmp_path, monkeypatch):
    with pytest.raises(FileExistsError):
        zi.unpack([("a", 0o644, b"1"), ("a", 0o644, b"2")], tmp_path / "x")
    assert (tmp_path / "x/a").read_bytes() == b"1"
    flags, real = [], os.open
    monkeypatch.setattr(zi.os, "open", lambda p, f, *a, **k: flags.append(f) or real(p, f, *a, **k))
    zi.unpack([("a", 0o644, b"1")], tmp_path / "y")
    assert flags and all(f & os.O_EXCL and f & os.O_NOFOLLOW for f in flags)


def test_a_new_version_inherits_no_other_trees_code_and_no_deployments_settings(monkeypatch):
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP", "MNEM_X", "ARANN_HOME"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("KEPT", "yes")
    env = zi.clean_env(MORE="1")
    assert env["KEPT"] == "yes" and env["MORE"] == "1"
    assert not [k for k in env if k.startswith(("MNEM_", "ARANN_", "PYTHONPATH", "PYTHONHOME", "VIRTUAL", "PYTHONST"))]


@pytest.mark.parametrize("says", [{}, {"version": "0.9.0"}, {"commit": "f" * 40}, {"root": "/elsewhere"}])
def test_the_self_test_wants_this_version_this_commit_and_this_folder(tmp_path, says):
    b = _fake_arann(tmp_path)
    out = {"version": "0.10.0", "commit": C["0.10.0"], "root": str(tmp_path.resolve()), **says}
    b.with_name("python").unlink()
    b.with_name("python").write_text(f"#!/bin/sh\necho \"$ARANN_STAY_ON_THIS_VERSION\" > '{tmp_path}/stay'\n"
                                     f"echo '{json.dumps(out)}'\n")
    b.with_name("python").chmod(0o755)
    b.write_text(f"#!/bin/sh\necho \"$ARANN_STAY_ON_THIS_VERSION\" > '{tmp_path}/stay-help'\n")
    if says:
        with pytest.raises(zi.ZipInstallError, match="it started as"):
            zi.selftest(tmp_path, "0.10.0", C["0.10.0"])
    else:
        zi.selftest(tmp_path, "0.10.0", C["0.10.0"])
    assert (tmp_path / "stay").read_text() == (tmp_path / "stay-help").read_text() == "1\n"


@pytest.mark.parametrize("moment", ["write", "switch"])
def test_a_rollback_that_fails_says_what_is_running(place, monkeypatch, moment):
    root, line = place
    go(root, publish(line, "0.10.0"))
    with monkeypatch.context() as mp:
        def full(*a):
            raise OSError(28, "No space left on device")
        mp.setattr(zi.Install, moment, full)
        with pytest.raises(zi.ZipInstallError, match="No space left on device.*You are still on 0.10.0"):
            zi.rollback(root, check=lambda *a: None)
    assert running(root) == "0.10.0"
    assert zi.rollback(root, check=lambda *a: None)["rolled_back"] and running(root) == "0.9.0"


@pytest.mark.parametrize("moment", ["write", "switch"])
def test_an_interrupted_rollback_leaves_a_version_working_and_can_be_asked_again(place, monkeypatch, moment):
    root, line = place
    go(root, publish(line, "0.10.0"))
    with monkeypatch.context() as mp:
        def stop(*a):
            raise KeyboardInterrupt
        mp.setattr(zi.Install, moment, stop)
        with pytest.raises(KeyboardInterrupt):
            zi.rollback(root, check=lambda *a: None)
    assert running(root) == "0.10.0"
    assert zi.rollback(root, check=lambda *a: None)["rolled_back"] and running(root) == "0.9.0"


@pytest.mark.parametrize("where", ["setup", "check", "migrate"])
def test_a_version_that_cannot_be_set_up_or_started_is_removed_and_the_old_one_stays(place, where):
    root, line = place

    def bad(*a):
        raise zi.ZipInstallError("it did not start (boom)")
    with pytest.raises(zi.ZipInstallError) as e:
        go(root, publish(line, "0.10.0"), **{where: bad})
    assert "You are still on 0.9.0, which was not changed" in str(e.value)
    assert running(root) == "0.9.0" and not (root.parent / "archivist-0.10.0").exists()


def test_a_rollback_to_a_version_that_no_longer_starts_is_refused(place):
    root, line = place
    go(root, publish(line, "0.10.0"))

    def bad(*a):
        raise zi.ZipInstallError("it did not start")
    with pytest.raises(zi.ZipInstallError, match="You are still on 0.10.0"):
        zi.rollback(root, check=bad)
    assert running(root) == "0.10.0"


def test_a_copy_that_was_never_updated_has_nothing_to_roll_back_to(place):
    with pytest.raises(zi.ZipInstallError, match="never updated here. Nothing was changed"):
        zi.rollback(place[0])
    assert not (place[0].parent / zi.STATE).exists()


# ---- migrations: the existing rules, one record for every version ---------------------------------------------------

def test_a_migration_runs_once_even_after_a_rollback_and_a_failed_one_stops_the_update(place, tmp_path):
    root, line = place
    log = tmp_path / "ran"
    step = f"#!/bin/sh\necho 01 >> '{log}'\n"
    bad = "#!/bin/sh\necho no >&2\nexit 1\n"
    files = release_files("0.10.0", **{"ops/migrations/v0.10.0/01-a": step})
    out = go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", files)))
    assert out["migrations"] == ["v0.10.0/01-a"] and log.read_text() == "01\n"
    back = zi.rollback(root, check=lambda *a: None)
    assert back["migrations_not_undone"] == ["v0.10.0/01-a"]
    files = release_files("0.11.0", **{"ops/migrations/v0.10.0/01-a": step, "ops/migrations/v0.11.0/01-b": step,
                                       "ops/migrations/v0.11.0/02-c": bad})
    with pytest.raises(zi.ZipInstallError) as e:
        go(root, publish(line, "0.11.0", blob=zip_of("0.11.0", files)))
    assert "v0.11.0/01-b" in str(e.value) and "will not run again" in str(e.value) and running(root) == "0.9.0"
    assert log.read_text() == "01\n01\n"                            # 01-a not again; 01-b once


def test_a_migration_that_calls_its_own_arann_is_answered_by_its_own_release(place, tmp_path, monkeypatch):
    root, line = place
    log = tmp_path / "saw"
    step = f"#!/bin/sh\necho \"${{ARANN_STAY_ON_THIS_VERSION:-no}} ${{PYTHONPATH:-none}} ${{KEPT:-no}}\" > '{log}'\n"
    monkeypatch.setenv("PYTHONPATH", os.environ.get("PYTHONPATH") or "/the/old/version")
    monkeypatch.setenv("KEPT", "kept")
    files = release_files("0.10.0", **{"ops/migrations/v0.10.0/01-a": step})
    go(root, publish(line, "0.10.0", blob=zip_of("0.10.0", files)))
    assert log.read_text() == "1 none kept\n"


# ---- older folders follow the current version --------------------------------------------------------------------

def _fake_arann(root):
    b = zi.arann_of(root)
    b.parent.mkdir(parents=True)
    b.write_text("#!/bin/sh\n")
    b.chmod(0o755)
    b.with_name("python").symlink_to(sys.executable)
    return b


def test_a_command_is_handed_on_at_most_once_and_only_to_a_version_that_can_start(place, monkeypatch):
    root, line = place
    go(root, publish(line, "0.10.0"))
    new = root.parent / "archivist-0.10.0"
    b, said, seen = _fake_arann(new), [], []
    monkeypatch.setenv("PYTHONPATH", "/this/version")
    never = lambda *a: pytest.fail("not handed on")                                      # noqa: E731
    zi.hand_over(["x"], root=root, env={}, note=said.append,
                 execv=lambda *a: seen.append((os.environ.get(zi.DISPATCHED), os.environ.get("PYTHONPATH"))))
    assert seen == [("1", None)] and said == []                       # the next one knows, and imports none of this one's code
    assert zi.DISPATCHED not in os.environ and os.environ["PYTHONPATH"] == "/this/version"
    zi.hand_over(["x"], root=root, env={zi.DISPATCHED: "1"}, execv=never, note=said.append)
    assert "already handed from one version to another" in said.pop()
    monkeypatch.setenv(zi.DISPATCHED, "1")
    zi.hand_over(["x"], root=new, env={}, execv=never, note=said.append)
    assert zi.DISPATCHED not in os.environ and said == []               # arrived

    def gone(*a):
        raise FileNotFoundError(2, "No such file or directory")
    zi.hand_over(["x"], root=root, env={}, execv=gone, note=said.append)       # it goes on as this version
    assert "did not start (No such file or directory). This is 0.9.0" in said.pop() and zi.DISPATCHED not in os.environ
    b.with_name("python").unlink()
    b.with_name("python").symlink_to("/gone/python3")                          # Homebrew removed it
    zi.hand_over(["x"], root=root, env={}, execv=never, note=said.append)
    assert "Version 0.10.0 is the one in use, but it cannot start" in said.pop()
    assert zi.command("rollback", root=root)[0] == sys.executable and zi.current_arann(root) is None
    with pytest.raises(zi.ZipInstallError, match="0.10.0 is the one in use, but it cannot start.*ops/setup.sh in"):
        go(root, publish(line, "0.10.0"))                              # never "already on 0.10.0", as if all were well
    assert zi.rollback(root, check=lambda *a: None)["to"] == "0.9.0"


def test_an_older_version_never_converges_the_services_in_place_of_one_that_cannot_start(monkeypatch, tmp_path):
    monkeypatch.setattr(zi, "current_arann", lambda *a: None)
    assert up.converge_cmd("home")[1:3] == ["-m", "arann"]
    monkeypatch.setattr(zi, "current_root", lambda *a: tmp_path)
    with pytest.raises(up.UpgradeError, match="cannot start.*No service was touched"):
        up.converge_cmd("home")


def test_an_older_versions_command_hands_over_to_the_current_one(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    new = root.parent / "archivist-0.10.0"
    b = _fake_arann(new)
    ran = []
    zi.hand_over(["launch", "home", "index"], root=root, env={}, execv=lambda p, argv: ran.append((p, argv)))
    assert ran == [(str(b), [str(b), "launch", "home", "index"])]
    zi.hand_over(["x"], root=new, env={}, execv=lambda *a: pytest.fail("the current version runs itself"))
    zi.hand_over(["x"], root=root, env={zi.STAY: "1"}, execv=lambda *a: pytest.fail("told to stay"))
    # a timer names the link, so it follows every later update without being made again
    assert zi.current_arann(new) == zi.arann_of(root.parent / zi.STATE / "current")
    assert zi.current_arann(REPO_ROOT) is None


def test_a_damaged_record_never_stops_the_version_that_is_there(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    (root.parent / zi.STATE / "state.json").write_text("{")
    assert zi.current_root(root) == root and zi.current_arann(root) is None and zi.previous_root(root) is None
    with pytest.raises(zi.ZipInstallError, match="cannot be read. Nothing was changed"):
        go(root, publish(line, "0.11.0"))


def test_a_copy_unzipped_by_hand_joins_when_newer_and_is_refused_when_older(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    by_hand = root.parent / "archivist-0.11.0"
    zi.unpack(zi.open_zip(zip_of("0.11.0"), product="mnem-archivist", version="0.11.0", commit=C["0.11.0"]), by_hand)
    assert zi.current_root(by_hand) == by_hand                         # it runs itself until an update makes it current
    stray = root.parent / "older-copy"
    zi.unpack(zi.open_zip(zip_of("0.9.0"), product="mnem-archivist", version="0.9.0", commit=C["0.9.0"]), stray)
    with pytest.raises(zi.ZipInstallError, match="is on 0.10.0"):
        go(stray, publish(line, "0.11.0"))


def test_a_copy_unzipped_by_hand_takes_over_only_when_its_update_finishes(place):
    root, line = place
    go(root, publish(line, "0.10.0"))
    mine = by_hand(root.parent, "0.11.0")
    url = publish(line, "0.12.0")

    def bad(*a):
        raise OSError(28, "No space left on device")
    for step in ("fetch", "setup", "check", "migrate"):
        with pytest.raises((zi.ZipInstallError, OSError)):
            go(mine, url, **{step: bad})
        assert running(root) == "0.10.0" and running(mine) == "0.11.0"         # "Nothing was changed" is true
        assert "0.11.0" not in zi.Install(root).read()["members"]
    out = go(mine, url)
    assert out["from"] == "0.11.0" and running(root) == running(mine) == "0.12.0"
    assert zi.rollback(root, check=lambda *a: None)["to"] == "0.11.0" and (mine / "my-notes.txt").exists()


# ---- the plan's flags, from the signed history ----------------------------------------------------------------------

def _latest(version="0.11.0", **over):
    return {**pin_of(version, b"x", **over), "_signed": True, "_signature": "signed by throwaway", "_tag": f"v{version}"}


def test_a_breaking_release_in_between_shows_in_the_flags():
    hist = {"complete": True, "releases": [
        {"version": "0.10.0", "commit": C["0.10.0"], "breaking": True, "chain_write": False, "migrations": ["v0.10.0/01-a"]},
        {"version": "0.9.0", "commit": C["0.9.0"], "breaking": True}]}
    rows, covered = up.releases_in(_latest(history=hist), "0.9.0")
    flags = up.release_flags(_latest(history=hist), rows)
    assert covered and flags["releases"] == ["0.10.0", "0.11.0"] and flags["breaking"] and flags["signed"]
    assert flags["migrations"] == ["v0.10.0/01-a"] and not flags["chain_write"]


def _crossing(line):
    """0.11.0, over a 0.10.0 that was breaking, wrote to a chain and carried a migration."""
    return publish(line, "0.11.0", history={"complete": True, "releases": [
        {"version": "0.10.0", "commit": C["0.10.0"], "breaking": True, "chain_write": True, "migrations": ["v0.10.0/01-a"]},
        {"version": "0.9.0", "commit": C["0.9.0"]}]})


def test_the_check_and_the_update_say_what_every_release_on_the_way_does(place):
    root, line = place
    seen = zi.look(root, url=_crossing(line), pins=keys())
    assert (seen["current"], seen["latest"], seen["update_available"]) == ("0.9.0", "0.11.0", True)
    assert seen["breaking"] and seen["chain_write"] and seen["releases"] == ["0.10.0", "0.11.0"]
    assert seen["release_migrations"] == ["v0.10.0/01-a"] and "note" not in seen and seen["warnings"] == []
    assert names(root) == [root.name]                                              # it only reads
    out = go(root, _crossing(line), pin_sha=seen["pin"])
    assert out["breaking"] and out["chain_write"] and out["releases"] == ["0.10.0", "0.11.0"] and out["migrations"] == []
    after = zi.look(root, url=_crossing(line), pins=keys())
    assert not after["update_available"] and not after["breaking"] and after["releases"] == []


def test_a_breaking_release_that_already_runs_is_not_a_warning(place):
    root, line = place
    seen = zi.look(root, url=publish(line, "0.9.0", breaking=True, migrations=["v0.9.0/01-a"]), pins=keys())
    assert not seen["update_available"] and not seen["breaking"] and seen["release_migrations"] == []


def test_the_check_says_when_a_release_in_between_is_not_described(place):
    root, line = place
    seen = zi.look(root, url=publish(line, "0.11.0", history={"complete": True, "releases": []}), pins=keys())
    assert seen["breaking"] and seen["chain_write"] and "does not describe every release after 0.9.0" in seen["note"]


def test_the_check_says_when_the_feed_went_back(place):
    root, line = place
    go(root, publish(line, "0.11.0"))
    zi.rollback(root, check=lambda *a: None)
    seen = zi.look(root, url=publish(line, "0.10.0"), pins=keys())
    assert "now names 0.10.0, but this Archivist has already seen the newer 0.11.0" in seen["warnings"][0]


def test_only_the_description_that_was_shown_is_installed(place):
    root, line = place
    shown = zi.look(root, url=publish(line, "0.10.0"), pins=keys())["pin"]
    kept = {**json.loads((line / "latest.json").read_text())["suite_pin"]["pin"], "_signed": True, "_signature": "s",
            "_tag": "v0.10.0"}
    assert up.release_flags(kept)["pin_sha256"] == shown                         # the plan names the same one
    other = publish(line, "0.10.0", breaking=True)                               # signed too, and the same version
    with pytest.raises(zi.ZipInstallError, match="describes 0.10.0 differently from what the plan showed. Nothing"):
        go(root, other, to="v0.10.0", pin_sha=shown)
    assert running(root) == "0.9.0"


@pytest.mark.parametrize("hist", [None, {"complete": True, "releases": []},
                                  {"complete": True, "releases": [{"version": "0.10.0", "commit": C["0.10.0"]}]},
                                  {"complete": False, "releases": [{"version": "0.10.0", "commit": C["0.10.0"]}]},
                                  {"complete": False, "releases": "nonsense"}])
def test_a_history_that_does_not_reach_back_counts_as_breaking(hist):
    rows, covered = up.releases_in(_latest(history=hist), "0.9.0")
    flags = up.release_flags(_latest(history=hist), rows)
    assert not covered and flags["breaking"] and flags["chain_write"]
    body = {"available": True, "code_moves": True, "install": "zip", "release": flags, "services": []}
    ok, why = up.auto_allowed(body)
    assert not ok and "breaking" in why


def test_the_automatic_update_applies_a_plain_signed_release_and_waits_after_a_rollback():
    rows, _ = up.releases_in(_latest(), "0.9.0")
    body = {"available": True, "code_moves": True, "install": "zip", "latest": "0.11.0", "services": [],
            "release": up.release_flags(_latest(), rows)}
    assert up.auto_allowed(body)[0]
    assert "you went back from 0.11.0" in up.auto_allowed({**body, "rolled_back_from": "0.11.0"})[1]
    assert "feed could not be read" in up.auto_allowed({**body, "fetch_error": "offline"})[1]
    unsigned = {**body, "release": {**body["release"], "signed": False}}
    assert "not verified" in up.auto_allowed(unsigned)[1]
    assert up.auto_mode(Path("/nonexistent")) == "off"


# ---- a feed that goes back, or stands still ------------------------------------------------------------------------

def _dep(tmp_path):
    from arann.manifest import parse
    return parse({"apiVersion": "arann/v1", "kind": "Deployment", "spec": {"project": "p", "services": [
        {"name": "index", "run": {"process": [sys.executable]}, "health": {"http": "http://127.0.0.1:1/health"}}]}},
        deployment="home", data=tmp_path / "data", tools_dir=tmp_path / "tools")


def test_the_check_and_the_daily_tick_do_not_count_a_kept_program_as_behind_and_name_it(place, tmp_path, monkeypatch):
    from arann.manifest import host_platform
    root, line = place
    m = _dep(tmp_path)
    ins.record(m.data, "home", {"media": {"where": "local", "source": "binary:mnem-media-server", "version": "0.9.0",
                                          "commit": C["0.9.0"], "digest": "1" * 64}}, by="t")
    url = publish(line, "0.10.0", binaries={"binary:mnem-media-server": {
        "platforms": {host_platform(): {"asset": "x", "sha256": "2" * 64, "bin_sha256": "2" * 64}}}})
    out = feed.check(m, repo=root, pins=keys(), env={feed.ENV: url})
    [row] = out["services"]
    assert out["ok"] and out["behind"] == [] and not row["behind"] and row["kept_program"]
    clone = tmp_path / "mnem-archivist"                        # a git clone fetches programs, so there it is behind
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    out = feed.check(m, repo=clone, pins=keys(), env={feed.ENV: url}, tag_commit=lambda *a, **k: C["0.10.0"])
    [row] = out["services"]
    assert out["ok"] and out["behind"] == ["media"] and row["behind"] and "kept_program" not in row
    monkeypatch.setattr(up, "check", lambda *a, **k: {
        "schema": up.CHECK_SCHEMA, "available": True, "code_moves": True, "install": "zip", "current": "0.9.0", "latest": "0.10.0", "behind": [], "services": [],
        "auto": "nightly", "checked_at": "now", "kept_programs": ["media"], "release": {"signed": True, "tag": "v0.10.0"}})
    said = up.daily(m, apply=lambda *a, **k: {"applied": True})
    assert "auto-update applied; media kept on the program it runs" in said
    assert up.read_check(m.data)["last_auto"]["kept_programs"] == ["media"]


def test_the_highest_release_seen_is_kept_when_the_feed_goes_back(place, tmp_path):
    root, line = place
    m = _dep(tmp_path)
    ask = lambda url: feed.check(m, repo=root, pins=keys(), env={feed.ENV: url})                 # noqa: E731
    kept = lambda: feed.kept_release(m.data, root, pins=keys())                                   # noqa: E731
    out = ask(publish(line, "0.11.0"))
    assert out["ok"] and not out["went_back"] and out["warnings"] == [] and out["created_at"] and kept()["version"] == "0.11.0"
    out = ask(publish(line, "0.10.0"))
    assert out["went_back"] and "already seen the newer 0.11.0" in out["warnings"][0] and kept()["version"] == "0.11.0"
    body = {"available": True, "code_moves": True, "install": "zip", "latest": "0.11.0", "services": [], "feed": out,
            "release": {"signed": True, "tag": "v0.11.0"}}
    assert "older release than one already seen" in up.auto_allowed(body)[1]
    assert not ask(publish(line, "0.12.0"))["went_back"] and kept()["version"] == "0.12.0"


def test_a_kept_release_proves_nothing_by_itself(place, tmp_path):
    root, line = place
    m = _dep(tmp_path)
    feed.check(m, repo=root, pins=keys(), env={feed.ENV: publish(line, "0.11.0")})
    assert feed.kept_release(m.data, root) is None                              # not signed by a key this copy pins
    f = feed.kept_file(m.data)
    rec = json.loads(f.read_text())
    rec["suite_pin"]["pin"]["breaking"] = True
    f.write_text(json.dumps(rec))
    assert feed.kept_release(m.data, root, pins=keys()) is None
    out = feed.check(m, repo=root, pins=keys(), env={feed.ENV: publish(line, "0.10.0")})     # nor can it hold the feed back
    assert not out["went_back"] and feed.kept_release(m.data, root, pins=keys())["version"] == "0.10.0"


def test_a_feed_that_stands_still_is_said_to_be_old():
    from datetime import datetime, timedelta, timezone
    now = datetime(2027, 3, 1, tzinfo=timezone.utc)
    at = lambda days: {"created_at": (now - timedelta(days=days)).isoformat()}                      # noqa: E731
    assert feed.old_release(at(10), now) is None and feed.old_release({}, now) is None
    assert "signed on 2026-12-01, 90 days ago" in feed.old_release(at(90), now)


def test_a_redirect_to_anything_but_https_is_refused(monkeypatch):
    import urllib.request
    got = []
    monkeypatch.setattr(urllib.request, "build_opener", lambda h: got.append(h) or type("O", (), {
        "open": lambda self, url, timeout: None})())
    feed.open_url("https://get.example/latest.json")
    h, req = got[0](), urllib.request.Request("https://get.example/latest.json")
    for bad in ("http://get.example/x", "ftp://get.example/x", "file:///etc/hosts"):
        with pytest.raises(feed.FeedError, match="not https"):
            h.redirect_request(req, None, 302, "", {}, bad)
    assert h.redirect_request(req, None, 302, "", {}, "https://cdn.example/x").full_url == "https://cdn.example/x"


# ---- what `arann upgrade` does in a downloaded copy -----------------------------------------------------------------

def test_the_code_half_is_told_which_release_was_shown(monkeypatch, tmp_path):
    monkeypatch.setattr(zi, "is_zip", lambda *a: True)
    argv = up.code_cmd("apply", to="v0.10.0", url="file:///f", line="nightly", pin="5" * 64)
    tail = argv[argv.index("apply"):]
    assert tail == ["apply", "--yes", "--to", "v0.10.0", "--exit-code", "--pin", "5" * 64, "--feed", "file:///f", "--line", "nightly"]
    assert up.feed_args(_dep(tmp_path), {"pin_sha256": "5" * 64})["pin"] == "5" * 64
    calls = []
    up.orchestrate("home", code_moves=True, to="v0.10.0", pin="5" * 64, call=lambda a: calls.append(a) or 0)
    assert calls[0][calls[0].index("--to") + 1] == "v0.10.0" and calls[0][calls[0].index("--pin") + 1] == "5" * 64


def test_a_second_rollback_never_says_rolled_back(monkeypatch, tmp_path):
    monkeypatch.setattr(zi, "is_zip", lambda *a: True)
    at = {"root": REPO_ROOT}
    monkeypatch.setattr(zi, "current_root", lambda *a: at["root"])
    calls = []
    out = up.orchestrate("home", code_moves=False, rollback=True, call=lambda a: calls.append(a) or 0)
    assert out["rolled_back"] is False and "nothing further to go back to" in out["reason"]
    assert len(calls) == 2                                      # the services are still brought to the version in use
    monkeypatch.setattr(zi, "current_arann", lambda *a: tmp_path / "arann")

    def moves(argv):
        at["root"] = tmp_path
        return 0
    assert up.orchestrate("home", code_moves=False, rollback=True, call=moves) == {"rolled_back": True}


def _as_installed(monkeypatch, root):
    """This suite runs in a checkout: here `root` is the copy whose `arann` was started."""
    for f in ("current_root", "is_zip", "rolled_back_from"):
        real = getattr(zi, f)
        monkeypatch.setattr(zi, f, lambda r=root, real=real: real(r))
    monkeypatch.setattr(zi, "current_arann", lambda r=None: root / "arann")


@pytest.mark.parametrize("how", ["as released", "edited", "added"])
def test_a_rollback_onto_a_version_with_edited_files_takes_its_services_back_and_says_so(tmp_path, monkeypatch, how):
    """Two releases with different console commits, the real rollback and the real converge; gcloud is a fake."""
    import test_console_bridge as B
    import test_upgrade as U
    from arann import console_bridge as cb

    def rel(v):
        d = tmp_path / f"src-{v}"
        B._kit(d, commit=CONSOLE[v])
        (d / "services/content/content").mkdir(parents=True)
        (d / "services/content/content/core.py").write_text(f"x = {v!r}")
        return with_list({**release_files(v), **{p.relative_to(d).as_posix(): p.read_text() for p in d.rglob("*") if p.is_file()}})
    base = tmp_path / "apps"
    base.mkdir()
    old = base / "archivist-0.9.0"
    zi.unpack(zi.open_zip(zip_of("0.9.0", rel("0.9.0")), product="mnem-archivist", version="0.9.0", commit=C["0.9.0"]), old)
    go(old, publish(tmp_path / "feed", "0.10.0", blob=zip_of("0.10.0", rel("0.10.0"))))
    named = {"edited": "services/content/content/core.py", "added": "services/content/notes.txt"}.get(how)
    if named:
        (old / named).write_text("mine")
    _as_installed(monkeypatch, old)
    m = U.manifest(tmp_path)
    U.placed(m)
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    ins.record(m.data, "dep", {n: {"where": "appengine", "source": "console", "version": "0.10.0", "commit": CONSOLE["0.10.0"],
                                   "detail": {"settings": str(settings)}} for n in ("auth", "console")}, by="t")
    deploys, said = [], []

    def call(argv):
        if "rollback" in argv:
            out = zi.rollback(old, check=lambda *a: None)
            assert not out["rolled_back"] or (named in out["warning"] if named else "warning" not in out)
            return 0
        here = {"version": "0.9.0", "commit": C["0.9.0"], "install": "zip",
                "pin": {"sources": {"console": {"commit": CONSOLE["0.9.0"]}}}}
        up.Converge(m=m, here=here, run=U.Gcloud(), fetch=lambda u: 200, backend=U.Backend(), say=said.append,
                    sleep=lambda s: None, console=cb.console_upgrader(m, here, repo_root=old, say=said.append,
                                                                     call=lambda v: deploys.append(v) or 0)).all()
        return 0
    out = up.orchestrate("dep", code_moves=False, rollback=True, call=call)
    assert out["rolled_back"] and running(old) == "0.9.0" and len(deploys) == 1
    assert deploys[0][deploys[0].index("--archivist-dir") + 1] == str(old)
    if named:
        assert named in out["warning"] and any(named in s for s in said)
    else:
        assert out == {"rolled_back": True} and not any("not as the release" in s for s in said)


@pytest.mark.parametrize("rc, moves, says", [
    (1, True, None), (-9, True, None), (1, False, "You are still on the version you had"),
    (2, True, "Another update had already moved")])
def test_what_is_said_after_the_code_half_is_what_runs(place, monkeypatch, rc, moves, says):
    """Its exit code can be lost after the switch (a closed pipe, a kill): the version in use decides."""
    root, line = place
    url = publish(line, "0.10.0")
    _as_installed(monkeypatch, root)
    said, ran = [], []

    def call(argv):
        if "apply" in argv:
            if moves:
                go(root, url)
            return rc
        ran.append("rollback" if "rollback" in argv else "converge")
        return 1 if rc == 2 else 0
    if says:
        with pytest.raises(up.UpgradeError, match=says):
            up.orchestrate("dep", code_moves=True, call=call, say=said.append)
        assert ran == (["converge"] if moves else [])              # another's update is never rolled back
    else:
        assert up.orchestrate("dep", code_moves=True, call=call, say=said.append) == {"applied": True}
        assert ran == ["converge"] and "0.10.0 is installed and in use" in said[0]
    assert running(root) == ("0.10.0" if moves else "0.9.0")


def test_a_rollback_whose_exit_code_was_lost_still_brings_the_services_back(place, monkeypatch):
    root, line = place
    go(root, publish(line, "0.10.0"))
    _as_installed(monkeypatch, root)
    ran = []

    def call(argv):
        ran.append(argv)
        if "rollback" in argv:
            zi.rollback(root, check=lambda *a: None)
            return -9
        return 0
    assert up.orchestrate("dep", code_moves=False, rollback=True, call=call) == {"rolled_back": True} and len(ran) == 2


@pytest.mark.parametrize("act", ["apply", "rollback"])
def test_a_reader_that_went_away_does_not_turn_a_finished_update_into_a_failed_one(tmp_path, act):
    """`arann upgrade … | head`: stdout is closed before the last line. In a process of its own, for its exit code."""
    code = ("import os, sys\nfrom arann import zipinstall as zi\n"
            "r, w = os.pipe(); os.close(r); os.dup2(w, 1)\n"
            "zi.identity = lambda *a: {'version': '0.9.0'}\nzi.current_root = lambda *a: zi.REPO_ROOT\n"
            "zi.apply = lambda **k: {'applied': True}\nzi.rollback = lambda: {'rolled_back': True}\n"
            f"raise SystemExit(zi.main([{act!r}, '--yes', '--exit-code', '--feed', 'file:///none']))\n")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert (p.returncode, p.stderr) == (0, "")


def test_what_a_downloaded_copy_never_does(place, tmp_path):
    root, _ = place
    with pytest.raises(up.UpgradeError, match="its services move together.*Nothing moved"):
        up.move_service(_dep(tmp_path), "index", repo=root)
    here = up.checkout(root)
    assert here["tag"] == "v0.9.0" and up.pin_verified(here, REPO_ROOT) is False


def test_a_download_is_never_a_verified_checkout_whatever_the_tag_says(monkeypatch):
    env = {"pin": {}}
    monkeypatch.setattr(ins.suite_pin(), "from_tag", lambda *a: env)
    monkeypatch.setattr(ins.suite_pin(), "verify", lambda *a, **k: (True, "signed"))
    here = {"version": "0.9.0", "commit": C["0.9.0"], "dirty": False, "tag": "v0.9.0"}
    assert up.pin_verified(here) is True and up.pin_verified({**here, "install": "zip"}) is False


def test_a_pin_is_taken_for_this_copy_only_when_the_commit_is_its_own(monkeypatch, tmp_path):
    monkeypatch.setattr(feed, "kept_release", lambda *a, **k: _latest())
    here = {"version": "0.10.0", "commit": C["0.10.0"], "install": "zip", "pin": None}
    m = _dep(tmp_path)
    assert up.with_pin(m, here)["pin"]["sources"]["console"]["commit"] == CONSOLE["0.10.0"]
    assert up.with_pin(m, {**here, "commit": "f" * 40})["pin"] is None


def test_a_feed_that_cannot_be_read_stops_the_automatic_update(monkeypatch, tmp_path):
    here = {"version": "0.9.0", "commit": C["0.9.0"], "dirty": False, "tag": "v0.9.0", "install": "zip", "pin": None}
    monkeypatch.setattr(up, "checkout", lambda *a: here)
    monkeypatch.setattr(feed, "kept_release", lambda *a, **k: _latest())                # a newer one is known already
    monkeypatch.setattr(zi, "saved_pin", lambda *a, **k: None)

    def offline(url):
        raise RuntimeError("offline")
    body = up.check(_dep(tmp_path), feed_call=None, feed_read=offline)
    assert body["code_moves"] and body["fetch_error"] == "offline" and "feed could not be read" in up.auto_allowed(body)[1]


def test_the_next_version_is_started_without_this_ones_modules(monkeypatch):
    monkeypatch.setattr(zi, "is_zip", lambda *a: True)
    for k in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        monkeypatch.setenv(k, "/this/version")
    got = []
    monkeypatch.setattr(up.subprocess, "run", lambda argv, env: got.append(env) or subprocess.CompletedProcess(argv, 0))
    assert up._call(["x"]) == 0
    assert not {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"} & set(got[0]) and got[0][up.CONVERGE_MARK] == "1"


def test_an_image_built_from_a_download_is_named_by_its_files(place):
    root, _ = place
    d = root / "vendor/mnem-media-server"
    (d / "target").mkdir(parents=True)
    (d / "a.rs").write_text("1")
    t = up.tree(root, "vendor/mnem-media-server")
    (d / "target/out").write_text("build output")
    assert len(t) == 40 and up.tree(root, "vendor/mnem-media-server") == t
    (d / "a.rs").write_text("2")
    assert up.tree(root, "vendor/mnem-media-server") != t


# ---- the whole command, as a person runs it: `arann upgrade` in a tree with no git ---------------------------------

KEYS = {"about": "test", "keys": None}


def _real_tree(version, tmp_path):
    """This checkout's arann and the ops files a release ships, as a release; its setup is a small real venv."""
    import site
    files = release_files(version)
    for rel in ("ops/version.py", "ops/suite-pin.py", "ops/update.py"):
        files[rel] = (REPO_ROOT / rel).read_text()
    files["ops/release-pins.json"] = json.dumps({**KEYS, "keys": keys()})
    for p in (REPO_ROOT / "services/arann/arann").iterdir():
        if p.is_file() and p.suffix in (".py", ".yaml"):
            files[f"services/arann/arann/{p.name}"] = p.read_text()
    siblings = [str(p.parent) for p in sorted((REPO_ROOT / "services").glob("*/pyproject.toml")) if p.parent.name != "arann"]
    deps = [p for p in sys.path if "site-packages" in p] or site.getsitepackages()
    # a hard stop on how deep one version's Python may start another: a loop ends here, never on the machine
    depth = ("import os\\nd = int(os.environ.get('TEST_DEPTH', '0')) + 1\\nos.environ['TEST_DEPTH'] = str(d)\\n"
             "if d > 8:\\n    os.write(2, b'STARTED TOO DEEP')\\n    os._exit(97)\\n")
    pth = "\\n".join(["import arann_test_depth", "$PWD/services/arann", *siblings, *deps])
    files["ops/setup.sh"] = ("#!/bin/bash\nset -e\n"
                             '"$PYTHON" -m venv --without-pip services/arann/.venv\n'
                             "sp=$(ls -d services/arann/.venv/lib/python*/site-packages)\n"
                             f'printf "%b" "{depth}" > "$sp/arann_test_depth.py"\n'
                             f'printf "%b\\n" "{pth}" > "$sp/tree.pth"\n'
                             "b=services/arann/.venv/bin/arann\n"
                             'printf "#!%s/services/arann/.venv/bin/python\\nimport sys\\nfrom arann.cli import main\\n'
                             'sys.exit(main())\\n" "$PWD" > $b\nchmod +x $b\n')
    return files


@pytest.fixture
def person(tmp_path):
    base = tmp_path / "apps"
    base.mkdir()
    root = base / "archivist-0.9.0"
    zi.unpack(zi.open_zip(zip_of("0.9.0", _real_tree("0.9.0", tmp_path)), product="mnem-archivist", version="0.9.0",
                          commit=C["0.9.0"]), root)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MNEM_", "ARANN_", "PYTHON"))}
    env.update(PYTHON=getattr(sys, "_base_executable", sys.executable), HOME=str(tmp_path / "home"),
               ARANN_HOME=str(tmp_path / "home" / ".arann"))
    (tmp_path / "home").mkdir()
    subprocess.run(["bash", "ops/setup.sh"], cwd=root, env=env, check=True)
    line = tmp_path / "archivist" / "nightly"
    env["MNEM_ARCHIVIST_FEED"] = (line / "latest.json").as_uri()

    def run(*argv, at=root, rc=0):
        p = subprocess.run([str(zi.arann_of(at)), *argv], env=env, capture_output=True, text=True, timeout=300)
        assert p.returncode == rc, p.stdout + p.stderr
        return p
    run("init", "home")
    return root, line, run, env


def test_check_plan_apply_and_rollback_from_a_download_with_no_git(person, tmp_path):
    root, line, run, env = person
    data = Path(env["ARANN_HOME"]) / "home" / "arann"
    out = run("upgrade", "home", "--check")
    assert "on 0.9.0" in out.stdout and "no feed at this address yet" in out.stdout
    new = _real_tree("0.10.0", tmp_path)               # its migration asks its own arann, which must be 0.10.0's
    asked = tmp_path / "home" / "asked.json"
    new["ops/migrations/v0.10.0/01-ask"] = (f"#!/bin/sh\nservices/arann/.venv/bin/arann upgrade home --check --json > '{asked}'\n")
    publish(line, "0.10.0", blob=zip_of("0.10.0", new), metarium="e" * 40, migrations=["v0.10.0/01-ask"])
    seen = json.loads(run("upgrade", "home", "--check", "--json").stdout)
    assert (seen["current"], seen["latest"], seen["install"], seen["auto"]) == ("0.9.0", "0.10.0", "zip", "off")
    assert seen["release"]["signed"] and seen["fetch_error"] is None and seen["available"]
    cu = seen["chain_upgrade"]
    assert cu["title"] == "chain upgrade available" and cu["to"] == "e" * 40 and len(cu["from"]) == 40
    assert not (root.parent / "archivist-0.10.0").exists()                       # a check only reads and records
    plan = run("upgrade", "home", "--plan").stdout
    assert "code: 0.9.0 → 0.10.0" in plan and "pin signed" in plan and "chain upgrade available" in plan
    assert run("upgrade", "home", "--apply", rc=1).stderr.count("ask the person") == 1
    before = sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_file() and "upgrade" not in p.parts)
    done = run("upgrade", "home", "--apply", "--yes")
    assert "home: every service runs 0.10.0" in done.stdout and "upgraded" in done.stdout
    assert running(root) == "0.10.0" and json.loads(asked.read_text())["current"] == "0.10.0"
    assert sorted(str(p.relative_to(data)) for p in data.rglob("*") if p.is_file() and "upgrade" not in p.parts) == before
    rec = up.read_check(data)                      # the check after the move is the NEW version's own
    assert rec["current"] == "0.10.0" and not rec["code_moves"]
    assert "on 0.10.0" in run("upgrade", "home", "--check").stdout              # from the OLD folder: handed over
    back = run("upgrade", "home", "--rollback", "--yes")
    assert "home: every service runs 0.9.0" in back.stdout and running(root) == "0.9.0"
    assert up.read_check(data)["rolled_back_from"] == "0.10.0"
    again = run("upgrade", "home", "--rollback", "--yes")
    assert "nothing further to go back to" in again.stdout and "rolled back" not in again.stdout and running(root) == "0.9.0"
    # and the same through the one command AGENTS.md names
    tool = [sys.executable, str(root / "ops/update.py")]
    p = subprocess.run([*tool, "--json"], env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0 and json.loads(p.stdout)["latest"] == "0.10.0", p.stderr
    p = subprocess.run([str(zi.arann_of(root).with_name("python")), "-P", "-m", "arann.zipinstall", "apply"], env=env,
                       capture_output=True, text=True, timeout=300)
    assert p.returncode == 2 and "Nothing was changed. Ask the person" in p.stderr and running(root) == "0.9.0"
    publish(line, "0.9.0")                                   # nothing newer: the caller is told by the exit code
    for more, rc in (([], 0), (["--exit-code"], zi.NOTHING_APPLIED)):
        p = subprocess.run([*tool, "--apply", "--yes", *more], env=env, capture_output=True, text=True, timeout=300)
        assert p.returncode == rc and "already on 0.9.0" in p.stdout, p.stdout + p.stderr
    publish(line, "0.10.0", blob=zip_of("0.10.0", new), metarium="e" * 40, migrations=["v0.10.0/01-ask"])
    p = subprocess.run([*tool, "--apply", "--yes", "--pin", "0" * 64], env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 2 and "differently from what the plan showed" in p.stderr and running(root) == "0.9.0"


def test_a_current_version_whose_python_is_gone_starts_no_loop_and_can_be_left(person, tmp_path):
    """Homebrew removed the Python 0.10.0 was made with. Every command from the 0.9.0 folder used to start itself again,
    for ever; `arann_test_depth` stops such a loop at 8."""
    root, line, run, env = person
    publish(line, "0.10.0", blob=zip_of("0.10.0", _real_tree("0.10.0", tmp_path)))
    run("upgrade", "home", "--apply", "--yes")
    new = root.parent / "archivist-0.10.0"
    tool = [sys.executable, str(root / "ops/update.py")]
    ask = lambda *a, **e: subprocess.run([*tool, *a], env={**env, **e}, capture_output=True, text=True, timeout=120)  # noqa: E731
    p = ask("--json")                                                    # one hop, to 0.10.0, which answers
    assert p.returncode == 0 and json.loads(p.stdout)["current"] == "0.10.0", p.stderr
    p = ask("--json", ARANN_HANDED_OVER="1")                             # a second hop is refused
    assert p.returncode == 2 and "already handed from one version to another" in p.stderr
    py = zi.arann_of(new).with_name("python")
    for f in py.parent.glob("python*"):
        f.unlink()
    py.symlink_to("/gone/python3")
    p = ask("--json")
    assert p.returncode == 0 and "TOO DEEP" not in p.stderr, p.stderr
    out = json.loads(p.stdout)
    assert out["current"] == "0.10.0" and "Version 0.10.0 is the one in use, but it cannot start" in out["warnings"][0]
    p = run("upgrade", "home", "--apply", "--yes", rc=1)
    assert "cannot start" in p.stderr and "no service was touched" in p.stderr and running(root) == "0.10.0"
    back = run("upgrade", "home", "--rollback", "--yes")
    assert "rolled back" in back.stdout and "This is 0.9.0, running instead" in back.stderr and running(root) == "0.9.0"


def test_a_tampered_download_stops_the_command_with_no_service_touched(person, tmp_path):
    root, line, run, _env = person
    blob = zip_of("0.10.0", _real_tree("0.10.0", tmp_path))
    publish(line, "0.10.0", blob=blob, serve=_swap(blob))
    out = run("upgrade", "home", "--apply", "--yes", rc=1)
    assert "was not opened. Nothing was changed" in out.stderr and "no service was touched" in out.stderr
    assert running(root) == "0.9.0" and not (root.parent / "archivist-0.10.0").exists()


def test_a_release_that_does_not_start_is_not_switched_to(person, tmp_path):
    root, line, run, _env = person
    files = _real_tree("0.10.0", tmp_path)
    files["services/arann/arann/controller.py"] = "raise RuntimeError('broken release')\n"
    publish(line, "0.10.0", blob=zip_of("0.10.0", files))
    out = run("upgrade", "home", "--apply", "--yes", rc=1)
    assert "it did not start (RuntimeError: broken release)" in out.stderr and "still on 0.9.0" in out.stderr
    assert running(root) == "0.9.0" and "on 0.9.0" in run("upgrade", "home", "--check").stdout


def test_the_daily_tick_applies_only_with_the_switch_on(person, tmp_path):
    root, line, run, env = person
    publish(line, "0.10.0", blob=zip_of("0.10.0", _real_tree("0.10.0", tmp_path)))
    tick = ("from pathlib import Path; from arann import cli, upgrade as u; m = cli.open_manifest('home');"
            "print(u.daily(m))")
    py = zi.arann_of(root).with_name("python")

    def daily():
        for note in (up.check_file, up.tick_file):                                             # a day later
            note(Path(env["ARANN_HOME"]) / "home" / "arann").unlink(missing_ok=True)
        return subprocess.run([str(py), "-P", "-c", tick], env=env, capture_output=True, text=True, timeout=300)
    p = daily()
    assert "waiting for the person" in p.stdout and running(root) == "0.9.0", p.stderr
    run("upgrade", "home", "--auto", "nightly", "--yes")
    p = daily()
    assert "auto-update applied" in p.stdout and running(root) == "0.10.0", p.stdout + p.stderr

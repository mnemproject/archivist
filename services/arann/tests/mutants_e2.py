"""Mutation check for arann/custenv.py (E2) and the `kind` parameter of arann/tenantenv.py: `python services/arann/tests/mutants_e2.py`.

Needs the Reading Room's sealed package (MNEM_READING_ROOM_DIR): without it the tests skip and no mutant can be killed.
Each mutant is one text edit of a module, written to a temp copy of the arann package; the E2 and SA4 test files run against it
and must FAIL (killed). Prints killed/survived and exits 1 if any survives. A collection error or crash is not a kill."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent / "arann"
TESTS = ("test_e2_custenv.py", "test_sa4_tenantenv.py")

# (name, module, old text (must match exactly once), new text)
M = [
    ("create: address mismatch allowed", "custenv.py", "    if address is not None and address != derived:", "    if False:"),
    ("create: duplicate address allowed", "custenv.py", "    if folders_with_address(address, home):\n        raise EnvError(\"an environment for that address already", "    if False:\n        raise EnvError(\"an environment for that address already"),
    ("create: existing folder allowed", "custenv.py", "    if os.path.lexists(folder):\n        raise EnvError(\"an environment folder for that archive already exists", "    if False:\n        raise EnvError(\"an environment folder for that archive already exists"),
    ("create: folder not 0700", "custenv.py", "        os.chmod(work, 0o700)\n        os.mkdir", "        os.chmod(work, 0o755)\n        os.mkdir"),
    ("create: vault not 0700", "custenv.py", "        os.chmod(os.path.join(work, VAULT), 0o700)\n        _write_new(os.path.join(work, VAULT", "        os.chmod(os.path.join(work, VAULT), 0o755)\n        _write_new(os.path.join(work, VAULT"),
    ("create: key file 0644", "custenv.py", "    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)", "    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)"),
    ("create: leaves a partial folder on failure", "custenv.py", "    except BaseException:\n        shutil.rmtree(work, ignore_errors=True)\n        raise", "    except BaseException:\n        raise"),
    ("create: sidecar fingerprint null", "custenv.py", "package=package_name(archive), fingerprint=fingerprint, port=port, now=now)", "package=package_name(archive), fingerprint=None, port=port, now=now)"),
    ("create: sidecar names the wrong kind", "custenv.py", "    sc = {\"schema\": SCHEMA, \"kind\": KIND,", "    sc = {\"schema\": SCHEMA, \"kind\": \"person\","),
    ("create: sidecar validity not enforced", "custenv.py", "    if bad:\n        raise EnvError(\"the sidecar would not be valid", "    if False:\n        raise EnvError(\"the sidecar would not be valid"),
    ("create: package kind person-handover", "custenv.py", "container = sp.seal(KIND, manifest, backup, passphrase, params=params)", "container = sp.seal(\"person-handover\", {\"handle\": archive}, backup, passphrase, params=params)"),
    ("create: sealed with a different passphrase than the backup's", "custenv.py", "container = sp.seal(KIND, manifest, backup, passphrase, params=params)", "container = sp.seal(KIND, manifest, backup, passphrase + \"x\", params=params)"),
    ("backup: header not bound (aad empty)", "custenv.py", "    return json.dumps(arr, separators=(\",\", \":\"), ensure_ascii=False).encode(\"utf-8\")", "    return b\"\""),
    ("backup: iterations floor off", "custenv.py", "    if not PBKDF2_MIN <= iterations <= 10000000:", "    if False:"),
    ("backup: short password allowed", "custenv.py", "len(password) < 10", "len(password) < 1"),
    ("backup: open accepts a tiny iteration count", "custenv.py", "if not (type(it) is int and PBKDF2_MIN <= it <= 10000000):", "if not (type(it) is int):"),
    ("restore: key/address match not checked", "custenv.py", "    if not (addr == b.get(\"address\") == m.get(\"custodian\")):", "    if False:"),
    ("restore: existing address allowed", "custenv.py", "    folder = _refuse_taken(name, addr, home)\n    _lay_out(folder, phrase=phrase", "    folder = folder_for(name, home)\n    _lay_out(folder, phrase=phrase"),
    ("restore: symlinked package followed", "custenv.py", "        if not stat.S_ISREG(st.st_mode):\n            raise EnvError(\"the package is not a plain file\")", "        if False:\n            raise EnvError(\"the package is not a plain file\")"),
    ("restore: any package kind opens", "custenv.py", "opened = sp.open_package(raw, passphrase, door=KIND)", "opened = sp.open_package(raw, passphrase, door=json.loads(raw)['kind'])"),
    ("restore: package re-written, not copied", "custenv.py", "package_bytes=raw, archive=name", "package_bytes=raw.rstrip() + b\"\\n\\n\", archive=name"),
    ("restore: wrong archive name allowed", "custenv.py", "    if archive is not None and archive != name:", "    if False:"),
    ("check: package fingerprint not compared", "custenv.py", "package_fingerprint=fp if fp is not None else None, name_files=False)", "package_fingerprint=None, name_files=False)"),
    ("check: missing package allowed", "custenv.py", "        return None, \"the package the sidecar names is missing\"", "        return None, None"),
    ("check: package symlink allowed", "custenv.py", "    if not stat.S_ISREG(st.st_mode):\n        return None, \"the package is not a plain file\"", "    if False:\n        return None, \"the package is not a plain file\""),
    ("check: package mode not checked", "custenv.py", "    if stat.S_IMODE(st.st_mode) & 0o177 or st.st_uid != os.geteuid() or st.st_nlink != 1:", "    if False:"),
    ("check: unreadable package allowed", "custenv.py", "        return None, \"the package cannot be read as a sealed package\"", "        return None, None"),
    ("check: duplicate address not flagged", "custenv.py", "        if others:\n            rep.problems.append", "        if False:\n            rep.problems.append"),
    ("check: key file not required", "custenv.py", "require_vault_file=KEY_FILE if require_key else None", "require_vault_file=None"),
    ("check: kind not passed (tenant check)", "custenv.py", "rep = tenantenv.check(folder, archive, kind=KIND,", "rep = tenantenv.check(folder, archive,"),
    ("resolve: several environments, none named, picks one", "custenv.py", "    if len(found) > 1:\n        raise EnvError", "    if False:\n        raise EnvError"),
    ("resolve: no environment allowed", "custenv.py", "    if not found:\n        raise EnvError(\"there is no environment on this machine\")", "    if not found:\n        return folder_for(\"x\" * 3, home)"),
    ("delete: confirm not required", "custenv.py", "    if confirm != archive:", "    if False:"),
    ("delete: symlink followed", "custenv.py", "    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):", "    if not stat.S_ISDIR(os.stat(folder).st_mode):"),
    ("delete: any folder removed", "custenv.py", "    if not (isinstance(sc, dict) and sc.get(\"archive\") == archive and sc.get(\"kind\") == KIND):", "    if False:"),
    ("delete: kind not checked", "custenv.py", "and sc.get(\"archive\") == archive and sc.get(\"kind\") == KIND):", "and sc.get(\"archive\") == archive):"),
    ("delete: leaves the folder", "custenv.py", "    shutil.rmtree(folder)\n", "    shutil.rmtree(os.path.join(folder, VAULT))\n"),
    ("find: a symlinked folder is not listed", "custenv.py", " or os.path.islink(p):", ":"),
    ("tenantenv: custodian schema string", "tenantenv.py", "CUSTODIAN_SCHEMA = \"mnem.environment/1\"", "CUSTODIAN_SCHEMA = \"mnem.environment/2\""),
    ("tenantenv: custodian kind string", "tenantenv.py", "CUSTODIAN_KIND = \"custodian-env\"", "CUSTODIAN_KIND = \"custodian\""),
    ("tenantenv: custodian requires a tenant url", "tenantenv.py", "         CUSTODIAN_KIND: (CUSTODIAN_SCHEMA, COMMON_REQUIRED,", "         CUSTODIAN_KIND: (CUSTODIAN_SCHEMA, REQUIRED,"),
    ("tenantenv: custodian allows a tenant url", "tenantenv.py", "COMMON_REQUIRED + COMMON_OPTIONAL + TENANT_OPTIONAL)}", "FIELDS)}"),
    ("tenantenv: custodian drops principal_book/genesis", "tenantenv.py", "COMMON_REQUIRED + COMMON_OPTIONAL + TENANT_OPTIONAL)}", "COMMON_REQUIRED + COMMON_OPTIONAL)}"),
    ("tenantenv: kind not compared", "tenantenv.py", "    if \"kind\" in sc and sc[\"kind\"] != kind:", "    if False:"),
    ("tenantenv: schema not compared", "tenantenv.py", "    if \"schema\" in sc and sc[\"schema\"] != schema:", "    if False:"),
    ("tenantenv: allowed fields ignored in scan", "tenantenv.py", "known = isinstance(k, str) and k in fields", "known = isinstance(k, str) and k in FIELDS"),
    ("tenantenv: check ignores kind", "tenantenv.py", "found = validate_sidecar(sc, kind)", "found = validate_sidecar(sc)"),
    ("package: default name for a bare fingerprint ignored", "custenv.py", "    if name is None and sc.get(\"package_fingerprint\") is not None and", "    if False and"),
    ("light read: more than one link allowed", "custenv.py", "or st.st_nlink != 1 or st.st_size > tenantenv.MAX_SIDECAR_BYTES:", "or st.st_size > tenantenv.MAX_SIDECAR_BYTES:"),
    ("light read: swap not noticed", "custenv.py", "            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or fst.st_nlink != 1 or not stat.S_ISREG(fst.st_mode):\n                return None", "            if False:\n                return None"),
    ("check: vault entries named", "custenv.py", "package_fingerprint=fp if fp is not None else None, name_files=False)", "package_fingerprint=fp if fp is not None else None, name_files=True)"),
    ("vault: counts dropped", "tenantenv.py", "P.append(msg if n == 1 else f\"{msg} (x{n})\")", "P.append(msg)"),
    ("vault: key at 0601 passes", "tenantenv.py", "elif _mode(s) != 0o600 or s.st_uid != os.geteuid():", "elif _mode(s) & 0o006 or s.st_uid != os.geteuid():"),
    ("package: link count not checked", "custenv.py", " or st.st_uid != os.geteuid() or st.st_nlink != 1:\n        return None, \"the package is not owner-only", " or st.st_uid != os.geteuid():\n        return None, \"the package is not owner-only"),
    ("restore: swap during open not noticed", "custenv.py", "            if (fst.st_ino, fst.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISREG(fst.st_mode):\n                raise EnvError(\"the package changed while it was opened\")", "            if False:\n                raise EnvError(\"the package changed while it was opened\")"),
    ("room: its root put on sys.path", "custenv.py", "            sys.modules[_PRIVATE_NAME] = mod", "            sys.path.append(root)\n            sys.modules[_PRIVATE_NAME] = mod"),
    # ── review round 2: build-then-rename, leftovers, repeated fields, the package's kind, FIFO opens
    ("create: built under the final name (no partial folder)", "custenv.py", "    work = os.path.join(parent, f\".{archive}{PARTIAL}{secrets.token_hex(8)}\")\n    os.mkdir(work, 0o700)", "    work = folder\n    os.mkdir(work, 0o700)"),
    ("create: rename replaces a folder that appeared", "custenv.py", "        if os.path.lexists(folder):          # rename()", "        if False:          # rename()"),
    ("find: a leftover taken for an environment", "custenv.py", "        if _PARTIAL_RE.fullmatch(n):\n            continue", "        if False:\n            continue"),
    ("list: leftovers not reported", "custenv.py", "    for f in partial_leftovers(home):", "    for f in []:"),
    ("check: leftover not noted", "custenv.py", "        rep.warnings.append(LEFTOVER_NOTE)", "        pass"),
    ("delete: leftovers kept", "custenv.py", "    leftovers = partial_leftovers(home, archive)", "    leftovers = []"),
    ("delete: every archive's leftovers removed", "custenv.py", "    leftovers = partial_leftovers(home, archive)", "    leftovers = partial_leftovers(home)"),
    ("light read: repeated fields last-wins", "custenv.py", ".decode(\"utf-8\"), object_pairs_hook=tenantenv.no_repeated_fields)", ".decode(\"utf-8\"))"),
    ("tenantenv: repeated fields last-wins", "tenantenv.py", ".decode(\"utf-8\"), object_pairs_hook=no_repeated_fields)", ".decode(\"utf-8\"))"),
    ("tenantenv: repeated field check off", "tenantenv.py", "        if k in out:\n            raise RepeatedField", "        if False:\n            raise RepeatedField"),
    ("check: package kind not compared", "custenv.py", "    if not isinstance(hdr, dict) or hdr.get(\"kind\") != KIND:", "    if not isinstance(hdr, dict):"),
    ("tenantenv: sidecar open blocks on a FIFO", "tenantenv.py", "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)", "os.O_RDONLY | os.O_NOFOLLOW)"),
]


def baseline_is_green() -> bool:
    """The unmutated package must pass the tests, or every mutant would look killed."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
        (root / "tests").mkdir()
        (root / "tests" / "__init__.py").write_text("")
        for t in (*TESTS, "conftest.py"):
            shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS above)
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-W", "ignore",
                            *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])})
    print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-300:])
    return r.returncode == 0


def main() -> int:
    if not baseline_is_green():
        print("the unmutated baseline FAILS: fix the tests first")
        return 2
    survived, srcs = [], {n: (PKG / n).read_text() for n in {m[1] for m in M}}  # ship-closure: optional (the two arann modules named in the table above)
    for name, mod, old, new in M:
        assert srcs[mod].count(old) == 1, f"mutant {name!r}: pattern must match exactly once ({srcs[mod].count(old)})"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shutil.copytree(PKG, root / "arann", ignore=shutil.ignore_patterns("__pycache__"))
            (root / "arann" / mod).write_text(srcs[mod].replace(old, new))
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            shutil.copy(HERE / "conftest.py", root / "tests" / "conftest.py")
            for t in TESTS:
                shutil.copy(HERE / t, root / "tests" / t)  # ship-closure: optional (the test files named in TESTS above)
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore",
                                *[f"tests/{t}" for t in TESTS]], cwd=root, capture_output=True, text=True,
                               env={**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])})
        killed = r.returncode == 1 and "failed" in r.stdout            # a collection error or crash is not a kill
        print(("KILLED  " if killed else "SURVIVED"), name, flush=True)
        if not killed:
            survived.append(name)
    print(f"{len(M) - len(survived)} killed, {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())

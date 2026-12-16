"""Tiny mutation runner: `python tests/mutation/mutate.py <mutants-module> [name-substring]`, run from services/custodian-toolbox.

A mutants module defines SOURCE, TEST and MUTANTS = [(name, old, new), ...]: each `old` must occur exactly once in SOURCE.
For each mutant the source is rewritten, the test file is run with `pytest -x`, and the source is restored (also on error).
KILLED = the tests failed (good); SURVIVED = they passed (add a test, or document the mutant as equivalent). Exit 1 on a survivor."""
import importlib.util
import pathlib
import subprocess
import sys


def main(argv):
    spec = importlib.util.spec_from_file_location("mutants", argv[1])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src = pathlib.Path(mod.SOURCE)
    orig = src.read_text()
    only = argv[2] if len(argv) > 2 else ""
    survived = []
    try:
        for name, old, new in mod.MUTANTS:
            if only not in name:
                continue
            if orig.count(old) != 1:
                print(f"BAD     {name}: `old` occurs {orig.count(old)} times")
                survived.append(name)
                continue
            src.write_text(orig.replace(old, new))
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-W", "ignore",
                                mod.TEST], capture_output=True, text=True)
            verdict = "KILLED  " if r.returncode else "SURVIVED"
            if r.returncode == 0:
                survived.append(name)
            print(verdict, name)
    finally:
        src.write_text(orig)
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

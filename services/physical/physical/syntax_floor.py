"""The SYNTAX-FLOOR check — does this source PARSE on the interpreter it will actually run on?

STDLIB ONLY, and loadable by file path without importing the `physical` package: this is a repo-wide gate
(`ops/check-syntax-floor.py`) as much as a deploy preflight, and a gate that needs jsonschema installed to
tell you a file is a SyntaxError is a gate nobody runs.

Row 18's import preflight (`physical.appengine`) answers "is every import satisfiable". It cannot answer the
prior question: does the file parse where it runs. Those diverge whenever the author's local python is newer
than the target's, and the divergence is invisible — the source is valid where it is written and a hard
`SyntaxError` where it runs, so every local check, every test run, and the whole suite stay green.

The live case (archivist #601): `f'…{" class=\\"active\\"" if e["slug"] == active else ""}'` — a backslash
inside an f-string EXPRESSION part. PEP 701 made that legal in 3.12; on 3.11 it is a `SyntaxError` at import.
`services/content/content/canvas.py` carried it from the commit that introduced the file, and
`services/index/index/site_app.py` does `from content import canvas`, so the site engine was unimportable on
its own `python:3.11-slim` image. Writing this module immediately found a second instance in
`services/physical/tests/test_service_config.py`, which had silently un-collected a whole shell-injection
test module for every 3.11 runner while passing for everyone on 3.12+.

TWO THINGS THAT DO NOT WORK, both measured rather than assumed:

  * `ast.parse(src, feature_version=(3, 11))` on a 3.12+ interpreter ACCEPTS the f-string above. Verified on
    3.12, 3.13 and 3.14. `feature_version` gates a handful of grammar productions; PEP 701 was implemented in
    the TOKENIZER, which it does not reach. A guard built on it reports clean.
  * Trusting one deploy descriptor. `services/index` declares `runtime: python312` in `deploy/app.yaml`
    while its Cloud Run `Dockerfile` is `python:3.11-slim` — ONE service, TWO floors. "It worked on App
    Engine" is not evidence about the container image, and vice versa; the floor that binds is the lowest.

So the only honest check is to run the floor interpreter itself. When the checking process is already at or
below the floor that is free and in-process; when it is newer we shell out to `python<major>.<minor>`, and
if that interpreter is not installed we REFUSE rather than report clean — the same fail-closed choice
`physical.appengine._is_stdlib` makes for an interpreter too old to answer.
"""
from __future__ import annotations

import ast
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence, Tuple


class SyntaxFloorError(Exception):
    """The floor could not be CHECKED (not: a file failed it). Raised rather than reported clean, because an
    unverified floor is precisely the blindspot this module exists to close."""


# Directories a source tree never ships from, so never worth parsing. Same set the App Engine build-context
# walk uses; kept here because this is the module both walks come from.
SKIP_DIRS = ("__pycache__", ".git", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache")


def walk_python_files(root: str, *, skip_dirs: Sequence[str] = SKIP_DIRS) -> list:
    """Every `.py` under `root`, sorted, minus the noise directories. Deliberately knows nothing about
    `.gcloudignore`: that is a deploy-UPLOAD concern, and honouring one here would let a stray ignore file
    blind a repo-wide gate to a whole subtree."""
    skip = set(skip_dirs)
    out = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith(".egg-info"))
        out.extend(os.path.join(base, f) for f in sorted(files) if f.endswith(".py"))
    return out


_RUNTIME_VERSION_RE = re.compile(r"\Apython(\d)(\d{1,2})\Z")

# `sys.argv` is finite; ~200 paths keeps a chunk far under every platform's ARG_MAX with room for long paths.
_PROBE_CHUNK = 200

# Printed one failure per line as `<path>\t<message>`; a clean file prints nothing. Kept to one statement
# per line so it survives being passed as a `-c` argument.
_SYNTAX_PROBE = (
    "import ast,sys\n"
    "for p in sys.argv[1:]:\n"
    "    try:\n"
    "        ast.parse(open(p,encoding='utf-8',errors='replace').read(),filename=p)\n"
    "    except SyntaxError as e:\n"
    "        sys.stdout.write('%s\\t%s: line %s\\n' % (p, e.msg, e.lineno))\n"
)


def runtime_python_version(runtime: Optional[str]) -> Optional[Tuple[int, int]]:
    """App Engine's `runtime:` token → the interpreter version it pins. `python312` → `(3, 12)`.

    None when the token pins no minor version (`python3`, `custom`, anything unrecognised) — there is then
    no floor to check against, and inventing one would block deploys on a guess."""
    m = _RUNTIME_VERSION_RE.match((runtime or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def floor_interpreter(floor: Tuple[int, int]) -> str:
    """The executable name a floor is checked with — `(3, 11)` → `python3.11`."""
    return f"python{floor[0]}.{floor[1]}"


def syntax_floor_probe_argv(floor: Tuple[int, int], paths: Sequence[str]) -> list:
    """The argv that parses `paths` under the floor interpreter. Pure, so the wiring is unit-testable."""
    return [floor_interpreter(floor), "-c", _SYNTAX_PROBE, *paths]


def parse_syntax_floor_output(text: str) -> list:
    """The probe's stdout → `[(path, message)]`. Lines without the separator are ignored: a warning the
    interpreter emitted on its own is not a finding, and treating it as one would name a file that is fine."""
    out = []
    for line in (text or "").splitlines():
        if "\t" not in line:
            continue
        path, _, message = line.partition("\t")
        if path:
            out.append((path, message.strip()))
    return out


@dataclass
class SyntaxFloorReport:
    """What the floor parse found. `.ok` iff every file scanned parses at the floor.

    `stricter` records that the parse was done by an interpreter OLDER than the floor. A clean result is
    still sound — an older grammar rejects everything the floor rejects — but a failure may be the
    checker's age rather than the code's, so the summary says which."""
    floor: Tuple[int, int]
    checked_by: str                                  # "in-process (3.11)" | "python3.11"
    scanned: int = 0
    failures: list = field(default_factory=list)     # [(relpath, message)]
    stricter: bool = False

    @property
    def ok(self) -> bool:
        return not self.failures

    def summary(self) -> str:
        floor = f"{self.floor[0]}.{self.floor[1]}"
        if self.ok:
            return (f"syntax-floor preflight OK: {self.scanned} files parse on python{floor} "
                    f"(checked by {self.checked_by})")
        lines = [f"{path} ({message})" for path, message in self.failures[:5]]
        more = "" if len(self.failures) <= 5 else f" (+{len(self.failures) - 5} more)"
        caveat = ""
        if self.stricter:
            caveat = (f" — NOTE: parsed by {self.checked_by}, which is OLDER than the python{floor} floor, "
                      f"so a finding here may be this interpreter rather than the target's. Re-run under "
                      f"python{floor} to settle it.")
        return (f"syntax-floor preflight FAILED — {len(self.failures)} file(s) are a SyntaxError on "
                f"python{floor}, the floor they must run on: " + "; ".join(lines) + more + caveat)


def subprocess_probe(argv: Sequence[str]) -> Tuple[int, str]:  # pragma: no cover — real subprocess
    """The production `probe` seam: run argv, return `(rc, stdout)`. A missing interpreter comes back as
    rc=127 with an explanatory line rather than an exception, so the caller decides what it means."""
    import subprocess
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=300)  # noqa: S603
    except FileNotFoundError as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _floor_interpreter_available(floor: Tuple[int, int],
                                 probe: Optional[Callable[[Sequence[str]], Tuple[int, str]]]) -> bool:
    """Is `python<floor>` runnable here? Cheap, and it decides which arm reads the source.

    Asked separately from the parse itself so a MISSING interpreter falls back to the conservative
    in-process arm instead of raising: for a floor NEWER than this process, "I cannot check exactly" is a
    reason to over-report and say so, not a reason to refuse a deploy. The `>` case still raises — there
    the in-process arm proves nothing, which is the blindspot this module exists to close."""
    runner = probe or subprocess_probe
    try:
        rc, _out = runner([floor_interpreter(floor), "-c", ""])
    except Exception:  # noqa: BLE001 — an unusable probe is an unavailable interpreter
        return False
    return rc == 0


def preflight_syntax_floor(workdir: str, floor: Tuple[int, int], *,
                           paths: Optional[Sequence[str]] = None,
                           probe: Optional[Callable[[Sequence[str]], Tuple[int, str]]] = None,
                           ) -> SyntaxFloorReport:
    """Parse `paths` (default: every `.py` under `workdir`) at `floor`, and report the ones that do not.

    `paths` is how a caller narrows the set to what it is actually responsible for — the App Engine arm
    passes exactly what `.gcloudignore` leaves in the upload, so a `tests/` tree the deploy never sends
    cannot block it while a file that IS sent cannot escape. Findings are reported relative to `workdir`.

    Raises `SyntaxFloorError` when the floor cannot be CHECKED at all (this process is newer than the floor
    and no `python<major>.<minor>` is installed). That is deliberate: an unverifiable floor is exactly the
    blindspot this exists to close, and reporting it clean would recreate the bug inside its own guard."""
    files = list(paths) if paths is not None else list(walk_python_files(workdir))
    rels = {os.path.abspath(f): os.path.relpath(f, workdir) for f in files}

    here_version = sys.version_info[:2]
    # ASK THE FLOOR'S OWN INTERPRETER WHENEVER IT IS HERE AND THIS PROCESS IS OLDER. The in-process arm
    # below is exact for `==` and merely CONSERVATIVE for `<` — and "conservative" reads gently right up
    # to the point it blocks a legal deploy: a 3.11 host checking a `python312` target rejects every
    # PEP-701 f-string the target accepts, and `deploy_appengine` refuses before gcloud is ever called.
    # One subprocess removes that whole false-positive class. When the binary is absent we still fall
    # back rather than raise, and `stricter` says why.
    use_in_process = here_version <= floor and not (
        here_version < floor and _floor_interpreter_available(floor, probe))
    if use_in_process:
        # This process rejects everything the floor rejects (its grammar is the floor's, or older), so a
        # CLEAN result here is the floor's answer and the blindspot — reporting clean where the target
        # fails — is closed. `<=` rather than `==` on purpose: requiring an exact interpreter would mean
        # every python312 deploy needs python3.12 installed to proceed, and a guard that blocks good
        # deploys on a missing toolchain is a guard that gets switched off. The cost is the harmless
        # direction (an older checker can over-report), and `stricter` labels it so nobody debugs the
        # wrong thing.
        here = f"in-process ({here_version[0]}.{here_version[1]})"
        report = SyntaxFloorReport(floor=floor, checked_by=here, scanned=len(files),
                                   stricter=here_version < floor)
        for full in files:
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    ast.parse(fh.read(), filename=full)
            except SyntaxError as exc:
                report.failures.append((rels[os.path.abspath(full)], f"{exc.msg}: line {exc.lineno}"))
            except OSError as exc:
                # A BROKEN SYMLINK OR AN UNREADABLE FILE IS A FINDING, NOT A CRASH. Unwrapped, this
                # escaped `deploy_appengine` as a bare `OSError` — past the caller's
                # `except AppEngineError`, which is the handler that exists to record a refused deploy.
                # A file the checker cannot read is a file it cannot vouch for, so it is reported.
                report.failures.append((rels[os.path.abspath(full)], f"unreadable: {exc}"))
        return report

    runner = probe or subprocess_probe
    report = SyntaxFloorReport(floor=floor, checked_by=floor_interpreter(floor), scanned=len(files))
    for start in range(0, len(files), _PROBE_CHUNK):
        chunk = files[start:start + _PROBE_CHUNK]
        rc, out = runner(syntax_floor_probe_argv(floor, chunk))
        if rc != 0:
            raise SyntaxFloorError(
                f"cannot verify the python{floor[0]}.{floor[1]} syntax floor: `{floor_interpreter(floor)}` "
                f"did not run (rc={rc}). This process is {sys.version_info[0]}.{sys.version_info[1]}, which "
                f"ACCEPTS syntax the target rejects, so parsing here would prove nothing (mnem-gcp-deploy §7 "
                f"row 46). Install it (`brew install python@{floor[0]}.{floor[1]}`) and re-run — refusing "
                f"rather than reporting a floor it did not check. Output: {(out or '')[-300:]}")
        for path, message in parse_syntax_floor_output(out):
            report.failures.append((rels.get(os.path.abspath(path), path), message))
    return report

"""The PACKAGING regression behind the live `fork_codebook` 501.

`custodian_toolbox.tools.deploy.live_kilai` used to import its stack seam from `ops.kilai` — but `ops/` is
the archivist's CLI script dir: no `__init__.py`, never staged into a service image. It only ever imported
because PEP-420 namespace packages resolve it when the repo ROOT happens to be on `sys.path`, so the
dependency was invisible to packaging and surfaced only in production:

    501 {"detail":"fork_codebook driver unavailable: … (No module named 'ops')"}

The wiring now lives in `bootstrap.kilai`, a package the image installs. These tests hold that line, and
they hold the `ops/kilai.py` CLI surface that still runs on it (the operator drives real tenants with it).
"""
import importlib.util
import json
import os
import subprocess
import sys
import textwrap

_TESTS = os.path.dirname(os.path.abspath(__file__))
_SERVICES = os.path.dirname(os.path.dirname(_TESTS))          # .../services
_REPO = os.path.dirname(_SERVICES)

#: the seam the custodian toolbox's `live_kilai` binds to, plus the worktree-state family that moved with it
SEAM = ("build_stacks", "save_worktree", "load_state", "save_state", "is_shallow",
        "make_rpc_resilient", "shallow_factory", "worktree_state_path")


def _service_path() -> list:
    """EXACTLY what a service image gives you: the installed sibling packages, and NOT the repo root — so
    `ops/` is unreachable, the same as in the deployed toolbox."""
    return [os.path.join(_SERVICES, s) for s in ("bootstrap", "content", "mnembook", "physical", "index")]


def test_the_seam_imports_with_ops_unreachable():
    """`bootstrap.kilai` must import + expose the whole seam with the repo root OFF sys.path.

    MUTATION CAUGHT: moving `build_stacks`/`save_worktree` back into `ops/kilai.py` (or adding any
    module-level `from ops…` to `bootstrap.kilai`) — the child then dies with ModuleNotFoundError/
    AttributeError instead of printing the seam. This is the exact production failure, reproduced offline.
    """
    prog = textwrap.dedent(f"""
        import json, os, sys
        # keep the interpreter's own stdlib/site-packages, drop the REPO ROOT and cwd — the only two
        # entries that make the PEP-420 `ops` namespace package resolvable. This is the image's shape.
        sys.path = [p for p in sys.path
                    if p and os.path.abspath(p) != {_REPO!r}] + {_service_path()!r}
        import bootstrap.kilai as k
        try:
            # the archivist CLI module must NOT be reachable — proves the isolation is real.
            # (a bare `import ops` is NOT the check: services/index ships its own unrelated `ops` package)
            import ops.kilai
            reachable = True
        except ImportError:
            reachable = False
        print(json.dumps({{"ops_kilai_reachable": reachable,
                          "missing": [n for n in {SEAM!r} if not callable(getattr(k, n, None))]}}))
    """)
    # env stripped of PYTHONPATH: nothing may sneak the repo root back onto the child's path.
    out = subprocess.run([sys.executable, "-c", prog], capture_output=True, text=True,
                         env={"PATH": os.environ.get("PATH", "")})
    assert out.returncode == 0, f"bootstrap.kilai did not import without ops/:\n{out.stderr}"
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["ops_kilai_reachable"] is False, "the test did not actually hide ops/ — it proves nothing"
    assert got["missing"] == []


def test_the_seam_pulls_in_no_chain_client_at_import_time():
    """Importing the seam must stay cheap + offline: every live dependency (`substrateinterface`,
    `mnembook.relay_client`, `content.*`) is imported INSIDE the function bodies.

    MUTATION CAUGHT: hoisting `from substrateinterface import …` (or any content/mnembook import) to
    `bootstrap.kilai`'s module level — an import that would make the toolbox's lazy `live_kilai` guard fire
    on environments that merely lack the `live` extra."""
    import bootstrap.kilai  # noqa: F401 — the import itself is the assertion
    # B11 wave c: `bootstrap.kilai` is an alias of mnem_core.kilai_stacks, so the source that must stay light is
    # core's (the archivist's own file is the three-line shim). Core's imports are relative.
    src = open(bootstrap.kilai.__file__, encoding="utf-8").read()
    assert bootstrap.kilai.__name__ == "mnem_core.kilai_stacks"
    head = src.split("STATE_FILE", 1)[0]
    for heavy in ("substrateinterface", "from content", "from bootstrap.stack", "from mnembook", "from .",
                  "import mnem_core"):
        assert heavy not in head, f"{heavy!r} was hoisted to bootstrap.kilai's module level"


def _load_ops_kilai():
    """Load `ops/kilai.py` the way the operator runs it (by path, as a script)."""
    path = os.path.join(_REPO, "ops", "kilai.py")
    spec = importlib.util.spec_from_file_location("ops_kilai_undertest", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ops_kilai_cli_still_resolves_the_moved_functions():
    """The live operator CLI (`clone --shallow` / `file` / `push` against a real tenant) must be unchanged:
    every moved name still resolves off the `kilai` module, and resolves to the SAME object as the seam.

    MUTATION CAUGHT: dropping a name from `ops/kilai.py`'s re-import (or letting it drift to a private copy)
    — which would break `ops/kilai.py push` and the sibling migration scripts at runtime, where nothing but
    a live tenant run would notice."""
    import bootstrap.kilai as seam
    kilai = _load_ops_kilai()
    for name in SEAM:
        assert getattr(kilai, name) is getattr(seam, name), f"ops/kilai.py's {name} is not the moved one"
    assert kilai.STATE_FILE == seam.STATE_FILE == "kilai.json"


def test_ops_kilai_keeps_the_underscore_aliases_the_sibling_scripts_import():
    """`ops/migrate-book-registrations.py`, `ops/migrate-flat-records.py`, `ops/file-request-kilai.py` and
    `ops/refile-whoami.py` all reach `kilai._build_stacks`. The public name is `build_stacks` now, but the
    historical aliases stay so a stale invocation of any of those live migration scripts still runs.

    MUTATION CAUGHT: deleting the back-compat aliases — an AttributeError that would only appear the next
    time an operator ran a migration against a live tenant."""
    kilai = _load_ops_kilai()
    assert kilai._build_stacks is kilai.build_stacks
    assert kilai._shallow_factory is kilai.shallow_factory
    assert kilai._make_rpc_resilient is kilai.make_rpc_resilient
    assert kilai._is_shallow is kilai.is_shallow


def test_ops_kilai_command_bodies_call_the_moved_seam():
    """The CLI's own call sites (`_open`, `clone`, and the `save_worktree` after every mutating command)
    still reference the moved names — the parser builds and the module is internally consistent.

    MUTATION CAUGHT: a half-finished move that leaves `ops/kilai.py` calling a name it no longer defines
    (NameError at the first `clone`/`push`), since these bodies are `# pragma: no cover` live wiring."""
    kilai = _load_ops_kilai()
    parser = kilai.build_parser()
    args = parser.parse_args(["clone", "--as", "/tmp/wt", "--origin-book", "BK", "--origin-channel", "1"])
    assert args.cmd == "clone" and args.dep_dir == "/tmp/wt"
    import mnem_core.ops.kilai as core_cli   # B11 wave d: ops/kilai.py is a wrapper of it; the bodies live there
    src = open(core_cli.__file__, encoding="utf-8").read()
    body = src.split("def collect_dir_items", 1)[1]
    assert "build_stacks(" in body and "save_worktree(" in body and "is_shallow(" in body
    # and the CLI no longer carries its own copies of the moved bodies
    for gone in ("def build_stacks(", "def save_worktree(", "def _make_rpc_resilient(", "def load_state("):
        assert gone not in src, f"{gone!r} is still defined in mnem_core.ops.kilai — the move left a duplicate"


def test_THE_SHALLOW_FACTORY_ACTUALLY_THREADS_CACHE_WRITES_TO_THE_BACKEND():
    """**THE PLUMBING IS THE DELIVERABLE, AND IT WAS PROVED BY NOTHING.** Dropping
    `cache_writes=cache_writes` at the `CachingProxyBackend(...)` call left all 599 bootstrap tests
    green — every container would have gone on caching every write, and the only symptom would have
    been memory that grows until an instance is killed.

    The three claims the flag itself makes are instrumented in `content/tests/test_store.py`; this
    is the seam between them and the caller. Registered is not reachable."""
    import tempfile

    from bootstrap.kilai import shallow_factory

    class _Backend:
        def read(self, kuri):
            raise KeyError(kuri)

        def write(self, kuri, data):
            pass

        def exists(self, kuri):
            return False

    class _Origin:
        def book_store(self, book_uuid):
            return type("S", (), {"backend": _Backend()})()

    with tempfile.TemporaryDirectory() as d:
        assert shallow_factory(_Origin(), d, cache_writes=False)("BK").cache_writes is False, (
            "the factory dropped the flag — every deployed worktree still caches what it writes")
        assert shallow_factory(_Origin(), d)("BK").cache_writes is True, (
            "the default changed, which would alter every operator's laptop")

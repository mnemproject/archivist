#!/usr/bin/env python3
"""The IMPORT CLOSURE of `ops/chain-book.py` inside an archivist tree — what `install-host-pusher.sh` ships
to an archive node, and nothing else.

    host-pusher-closure.py <tree> [--entry ops/chain-book.py] [--also <file>]… [--manifest <out.json>]

<tree> is an extracted `git archive` of one archivist commit. The walk is STATIC (ast), over module-level
AND function-level imports — a function-level import is still an import the push makes at run time, and the
vendored-set lesson (mnem-gcp-deploy §5a, ledger 47) is that a set closed only at module level ships a tool
that dies on its first real call. Three more edges are followed because chain-book.py relies on them:

  * `importlib.util.spec_from_file_location(..., os.path.join(_OPS, "<name>.py"))` — a sibling script loaded
    by file name (chain-book.py loads `file-request-kilai.py` this way): any string constant naming an
    existing `<name>.py` beside the importing file is an edge.
  * `import kilai` from ops/ resolves to ops/kilai.py (ops/ is on sys.path), like any other root.
  * package `__init__.py` files on the way to every included module.

The search roots are chain-book.py's own `sys.path` inserts (ops/ + services/{content,physical,index,
mnembook,bootstrap}). They are CHECKED against the entry's source, not assumed: if chain-book.py stops
naming exactly these, this tool refuses rather than ship a tree laid out for a different path.

REFUSES (exit 2, every problem listed, nothing written) when:
  * an in-tree import does not resolve (a module the push needs is missing from the tree), unless the
    import is guarded by `try: … except ImportError/ModuleNotFoundError/Exception` (an optional import);
  * an unguarded import is neither in the tree, nor the standard library, nor a third-party module this
    tool knows how to install (THIRD_PARTY below). An unknown dependency is a refusal, never a guess;
  * the Python running this is older than 3.10 (it needs `sys.stdlib_module_names` to tell stdlib apart).

Writes (with --manifest) JSON: {entry, roots, modules[], data[], third_party{name: requirement},
optional_missing[]}. `modules` and `data` are paths relative to <tree>; `data` is every non-.py file inside an
included package directory (the bundled ytypes / taxonomies / wordlists the content package reads at run
time — mnem-content's `package-data`), minus caches.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys

ENTRY = "ops/chain-book.py"
SERVICE_ROOTS = ("content", "physical", "index", "mnembook", "bootstrap")
ROOTS = ("ops",) + tuple(f"services/{s}" for s in SERVICE_ROOTS)

#: Third-party top-level module -> the pip requirement installed for it on the node. Pins follow the floor
#: the archivist services declare (services/*/pyproject.toml); the node's venv installs exactly the ones the
#: closure needs. A module not listed here REFUSES the install — add it here deliberately, with its pin.
THIRD_PARTY = {
    "substrateinterface": "substrate-interface>=1.7.4",
    "scalecodec": "scalecodec>=1.2",
    # B10: content/*.py (and mnembook.client) are re-exports of mnem_core, so the closure reaches it. It is not in the
    # tree: install-host-pusher.sh ships the hash-pinned wheel from services/_wheels and the node installs it from there
    # (the version here is only the name the manifest records; the pin that is installed is services/_wheels/mnem-core.txt).
    "mnem_core": "mnem-core==0.26.0",
    "blake3": "blake3>=0.4",
    "cryptography": "cryptography>=42",
    "certifi": "certifi>=2024",
    "nacl": "PyNaCl>=1.5",
    "websocket": "websocket-client>=1.6",
    "requests": "requests>=2.31",
    "yaml": "PyYAML>=6",
    "jsonschema": "jsonschema>=4",
    "urllib3": "urllib3>=1.26",
    "PIL": "Pillow>=10",
    "google": None,   # google.* (cloud clients) — resolved per submodule below, never as a bare "google"
}
GOOGLE = {
    "google.cloud.storage": "google-cloud-storage>=2.14",
    "google.cloud.datastore": "google-cloud-datastore>=2.19",
    "google.cloud.secretmanager": "google-cloud-secret-manager>=2.16",
    "google.cloud.tasks_v2": "google-cloud-tasks>=2.14",
    "google.auth": "google-auth>=2.23",
    "google.api_core": "google-api-core>=2.11",
    "google.protobuf": "protobuf>=4.21",
}

_SIBLING_PY = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*\.py$")
_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


class Refused(SystemExit):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__(2)


def _check_roots(tree: str, entry: str) -> None:
    """chain-book.py must still put exactly these service dirs (plus ops/) on sys.path."""
    src = open(os.path.join(tree, entry), encoding="utf-8").read()
    want = "for _s in (" + ", ".join(f'"{s}"' for s in SERVICE_ROOTS) + "):"
    if want not in src:
        raise Refused([f"{entry} no longer inserts exactly services/{{{','.join(SERVICE_ROOTS)}}} into sys.path "
                       f"(looked for `{want}`); update ROOTS in {os.path.basename(__file__)} deliberately"])


def _guarded(node, parents) -> bool:
    """True when `node` sits in the body of a `try` whose handlers catch an import failure."""
    child = node
    for p in parents:
        if isinstance(p, ast.Try) and child in p.body:
            for h in p.handlers:
                names = []
                if h.type is None:
                    return True
                for t in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]):
                    if isinstance(t, ast.Name):
                        names.append(t.id)
                    elif isinstance(t, ast.Attribute):
                        names.append(t.attr)
                if _IMPORT_ERRORS & set(names):
                    return True
        child = p
    return False


def _walk_with_parents(tree_ast):
    stack = [(tree_ast, [])]
    while stack:
        node, parents = stack.pop()
        yield node, parents
        for c in ast.iter_child_nodes(node):
            stack.append((c, [node] + parents))


class Closure:
    def __init__(self, tree: str):
        self.tree = os.path.abspath(tree)
        self.modules: set = set()           # relpaths of included .py files
        self.third: dict = {}               # top-level/qualified name -> requirement
        self.problems: list = []
        self.optional_missing: set = set()

    # resolution ---------------------------------------------------------------------------------------
    def _find(self, dotted: str):
        """`(relpath, is_package)` for a dotted module inside the tree's roots, else None."""
        parts = dotted.split(".")
        for root in ROOTS:
            base = os.path.join(self.tree, root, *parts)
            if os.path.isfile(os.path.join(base, "__init__.py")):
                return os.path.relpath(os.path.join(base, "__init__.py"), self.tree), True
            if os.path.isfile(base + ".py"):
                return os.path.relpath(base + ".py", self.tree), False
        return None

    def _top_in_tree(self, top: str) -> bool:
        return any(os.path.isdir(os.path.join(self.tree, r, top)) or os.path.isfile(os.path.join(self.tree, r, top + ".py"))
                   for r in ROOTS)

    def _third_party(self, dotted: str, where: str, guarded: bool) -> None:
        top = dotted.split(".")[0]
        if top in sys.stdlib_module_names or top == "__future__":
            return
        if top == "google":
            for pref, req in GOOGLE.items():
                if dotted == pref or dotted.startswith(pref + "."):
                    self.third[pref] = req
                    return
            if guarded:
                self.optional_missing.add(dotted)
                return
            self.problems.append(f"{where}: imports {dotted!r}, a google.* module with no pinned requirement")
            return
        if top in THIRD_PARTY and THIRD_PARTY[top]:
            self.third[top] = THIRD_PARTY[top]
            return
        if guarded:
            self.optional_missing.add(dotted)
            return
        self.problems.append(f"{where}: imports {dotted!r} — neither in the tree, the standard library, nor a "
                             f"known third-party module (THIRD_PARTY); refusing to guess its requirement")

    def _need(self, dotted: str, where: str, guarded: bool) -> None:
        top = dotted.split(".")[0]
        if not self._top_in_tree(top):
            self._third_party(dotted, where, guarded)
            return
        # every package on the way down, then the module itself
        parts = dotted.split(".")
        for i in range(1, len(parts) + 1):
            hit = self._find(".".join(parts[:i]))
            if hit is None:
                if guarded:
                    self.optional_missing.add(dotted)
                else:
                    self.problems.append(f"{where}: imports {dotted!r}, which is NOT in the tree (a module the "
                                         f"push needs is missing)")
                return
            self._add(hit[0])

    def _pkg_of(self, relpath: str) -> "list[str]":
        """The dotted package a module file lives in (relative to its root)."""
        for root in ROOTS:
            if relpath.startswith(root + "/"):
                rest = relpath[len(root) + 1:]
                parts = rest[:-3].split("/")
                if parts[-1] == "__init__":
                    return parts[:-1]
                return parts[:-1]
        return []

    def _binds(self, relpath: str, name: str) -> bool:
        """Whether a package's `__init__.py` binds `name` at module level (def, class, assignment, import),
        looking inside top-level if/try/with blocks. A star import or a module `__getattr__` could bind
        anything, so either counts as "yes" — the walk refuses only what it can show is missing."""
        try:
            mod = ast.parse(open(os.path.join(self.tree, relpath), encoding="utf-8").read())
        except (OSError, SyntaxError, ValueError):
            return False
        stack = list(mod.body)
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if n.name in (name, "__getattr__"):
                    return True
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    if a.name == "*" or (a.asname or a.name.split(".")[0]) == name:
                        return True
            elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in targets:
                    for x in ast.walk(t):
                        if isinstance(x, ast.Name) and x.id == name:
                            return True
            elif isinstance(n, (ast.If, ast.Try, ast.With)):
                stack.extend(getattr(n, "body", []) + getattr(n, "orelse", []) + getattr(n, "finalbody", []))
                for h in getattr(n, "handlers", []):
                    stack.extend(h.body)
        return False

    # the walk ---------------------------------------------------------------------------------------------
    def _add(self, relpath: str) -> None:
        if relpath in self.modules:
            return
        self.modules.add(relpath)
        path = os.path.join(self.tree, relpath)
        try:
            src = open(path, encoding="utf-8").read()
            mod = ast.parse(src, filename=relpath)
        except (OSError, SyntaxError, ValueError) as e:
            self.problems.append(f"{relpath}: cannot be parsed ({e})")
            return
        here = os.path.dirname(path)
        pkg = self._pkg_of(relpath)
        for node, parents in _walk_with_parents(mod):
            where = f"{relpath}:{getattr(node, 'lineno', '?')}"
            if isinstance(node, ast.Import):
                g = _guarded(node, parents)
                for a in node.names:
                    self._need(a.name, where, g)
            elif isinstance(node, ast.ImportFrom):
                g = _guarded(node, parents)
                if node.level:
                    if node.level - 1 > len(pkg):
                        self.problems.append(f"{where}: relative import beyond the top-level package")
                        continue
                    base = pkg[:len(pkg) - (node.level - 1)]
                    dotted = ".".join(base + ([node.module] if node.module else []))
                else:
                    dotted = node.module or ""
                if not dotted:
                    continue
                if dotted.split(".")[0] == "google" and not self._top_in_tree("google"):
                    # `from google.cloud import storage`: the requirement is named by module + name
                    for a in node.names:
                        self._third_party(f"{dotted}.{a.name}", where, g)
                    continue
                self._need(dotted, where, g)
                if self._top_in_tree(dotted.split(".")[0]):
                    hit = self._find(dotted)
                    for a in node.names:       # `from pkg import submodule` — or a name the package defines
                        if a.name == "*":
                            continue
                        if self._find(f"{dotted}.{a.name}"):
                            self._need(f"{dotted}.{a.name}", where, g)
                        elif hit and hit[1] and not self._binds(hit[0], a.name):
                            if g:
                                self.optional_missing.add(f"{dotted}.{a.name}")
                            else:
                                self.problems.append(f"{where}: imports {dotted}.{a.name}, which is NOT in the tree "
                                                     f"(no such module, and {hit[0]} does not define it)")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _SIBLING_PY.match(node.value):
                sib = os.path.join(here, node.value)
                if os.path.isfile(sib):
                    self._add(os.path.relpath(sib, self.tree))

    def data_files(self) -> list:
        """Non-.py files inside every included package dir (bundled schemas, taxonomies, wordlists)."""
        pkg_dirs = {os.path.dirname(m) for m in self.modules if m.endswith("/__init__.py")}
        out = set()
        for d in pkg_dirs:
            for dirpath, dirnames, filenames in os.walk(os.path.join(self.tree, d)):
                dirnames[:] = [x for x in dirnames if x != "__pycache__" and not os.path.isfile(
                    os.path.join(dirpath, x, "__init__.py"))]   # a sub-package's data is its own
                for f in filenames:
                    if f.endswith((".py", ".pyc")):
                        continue
                    out.add(os.path.relpath(os.path.join(dirpath, f), self.tree))
        return sorted(out)


def compute(tree: str, entry: str = ENTRY, extra: "tuple | list" = ()) -> dict:
    if sys.version_info < (3, 10):
        raise Refused([f"python {sys.version.split()[0]} is too old to tell the standard library apart "
                       f"(needs 3.10+ for sys.stdlib_module_names); pass a newer interpreter"])
    if not os.path.isfile(os.path.join(tree, entry)):
        raise Refused([f"{entry} is not in the tree at {tree}"])
    _check_roots(tree, entry)
    c = Closure(tree)
    c._add(entry)
    for e in extra:                       # e.g. host-push-vault.py, placed at the tree root by the installer
        if not os.path.isfile(os.path.join(tree, e)):
            raise Refused([f"{e} is not in the tree at {tree}"])
        c._add(e)
    if c.problems:
        raise Refused(sorted(set(c.problems)))
    return {"entry": entry, "extra": list(extra), "roots": list(ROOTS), "modules": sorted(c.modules), "data": c.data_files(),
            "third_party": dict(sorted(c.third.items())), "optional_missing": sorted(c.optional_missing)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tree")
    ap.add_argument("--entry", default=ENTRY)
    ap.add_argument("--also", action="append", default=[], help="another entry file (relative to <tree>)")
    ap.add_argument("--manifest", default="")
    a = ap.parse_args(argv)
    try:
        out = compute(a.tree, a.entry, a.also)
    except Refused as e:
        print("REFUSED: the import closure of " + a.entry + " is not shippable:", file=sys.stderr)
        for p in e.problems:
            print("  " + p, file=sys.stderr)
        return 2
    if a.manifest:
        with open(a.manifest, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, sort_keys=True)
    print(f"closure of {a.entry}: {len(out['modules'])} module(s), {len(out['data'])} data file(s), "
          f"third-party: {', '.join(sorted(set(out['third_party'].values()))) or 'none'}"
          + (f"; optional (guarded, not shipped): {', '.join(out['optional_missing'])}" if out['optional_missing'] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

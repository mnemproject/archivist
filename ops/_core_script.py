"""Make an `ops/` script an ALIAS of the mnem-core module it moved to (B11 wave d, docs/b11-split-plan.md).

Six flows moved to `mnem_core.ops` (join-request, register-join, file-request-kilai, read-correspondence, _vault_cli,
kilai). Their scripts stay at the same paths as thin wrappers, because three kinds of caller still reach them there:

- the command line (`python3 ops/join-request.py ...`): `alias` runs the core module's `main()` exactly as the
  script's own `if __name__ == "__main__": raise SystemExit(main())` did;
- a sibling script's `import _vault_cli` / `import kilai` (with `ops/` on `sys.path`): `sys.modules[name]` becomes
  the core module itself, so the importer gets it;
- a load BY PATH (`importlib.util.spec_from_file_location(...)` + `exec_module`), which the tests and the Reading
  Room's `ops_module(name)` use. The loader hands back its OWN module object, which `sys.modules` cannot replace. So
  that object is turned into a forwarding alias: every attribute it does not hold itself (only the dunders) is read
  from the core module, and every write or delete goes TO the core module. `monkeypatch.setattr(jr, "discover", f)`
  then patches `mnem_core.ops.join_request.discover`, which is what the code calls; a copy would hide the patch.

Each wrapper also keeps the `sys.path` entries its script used to add (`add_service_paths`: code that loaded the
script relied on them), and imports, as plain `import` statements (the Reading Room's vendoring follows those), what
registers the archivist's edges with core where the flow needs them: `bootstrap` for the stack wiring and the kilai
edges, `physical.requests` for the request record's params wall.
"""
from __future__ import annotations

import gc
import importlib
import os
import sys
import types

_OPS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_OPS)
_CORE = "__mnem_core_module__"


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


class CoreAlias(types.ModuleType):
    """A script module whose non-dunder attributes ARE the core module's (read, write and delete). `__getattr__` and
    `__setattr__` cover names the core module gains later; `_alias_class` adds a descriptor per name it has."""

    def __getattr__(self, name: str):
        core = self.__dict__.get(_CORE)
        if core is None:
            raise AttributeError(name)
        return getattr(core, name)

    def __setattr__(self, name: str, value) -> None:
        if _is_dunder(name):
            super().__setattr__(name, value)
        else:
            setattr(self.__dict__[_CORE], name, value)

    def __delattr__(self, name: str) -> None:
        if _is_dunder(name):
            super().__delattr__(name)
        else:
            delattr(self.__dict__[_CORE], name)

    def __dir__(self):
        return sorted(set(dir(self.__dict__[_CORE])) | set(self.__dict__))


def _forward(name: str) -> property:
    """A data descriptor for `name` that reads, writes and deletes the core module's attribute."""
    return property(lambda self: getattr(self.__dict__[_CORE], name),
                    lambda self, v: setattr(self.__dict__[_CORE], name, v),
                    lambda self: delattr(self.__dict__[_CORE], name))


_CLASSES: dict = {}


def _alias_class(core: types.ModuleType) -> type:
    """`CoreAlias` with a forwarding data descriptor per name the core module has. Without them, a tool that reads the
    old value from the module's own `__dict__` (pytest's `monkeypatch.setattr` since 9.x) finds nothing there, and
    its undo would DELETE the core function instead of restoring it."""
    cls = _CLASSES.get(core.__name__)
    if cls is None:
        names = [n for n in vars(core) if not _is_dunder(n)]
        cls = type(f"CoreAlias[{core.__name__}]", (CoreAlias,), {n: _forward(n) for n in names})
        _CLASSES[core.__name__] = cls
    return cls


def _module_of(g: dict) -> types.ModuleType:
    """The module object whose namespace is `g` (the wrapper being executed)."""
    mod = sys.modules.get(g.get("__name__", ""))
    if isinstance(mod, types.ModuleType) and mod.__dict__ is g:
        return mod
    f = sys._getframe(2)     # the loader's frames hold the module it is executing (exec_module(module))
    while f is not None:
        for v in list(f.f_locals.values()):
            if isinstance(v, types.ModuleType) and v.__dict__ is g:
                return v
        f = f.f_back
    for ref in gc.get_referrers(g):   # last resort; not reached by the importlib loaders
        if isinstance(ref, types.ModuleType) and ref.__dict__ is g:
            return ref
    raise RuntimeError(f"cannot find the module being loaded from {g.get('__file__')!r}")


def add_service_paths(*services: str) -> None:
    """Put `services/<pkg>` for each of `services` on `sys.path`, as the script did (same order), and `ops/`."""
    for s in services:
        sys.path.insert(0, os.path.join(_REPO, "services", s))  # ship-closure: optional (the services named by the calling script; each is a shipped service folder)
    if _OPS not in sys.path:
        sys.path.insert(0, _OPS)


def alias(g: dict, core_name: str, *, ops_scripts: dict = None) -> None:
    """Turn the wrapper whose globals are `g` into an alias of `core_name`; run its `main()` when run as a script.

    `ops_scripts`: `{edge: file}` registers `mnem_core.ops` edges that name a file in this `ops/` folder."""
    if ops_scripts:
        from mnem_core.ops import register_ops_edges
        register_ops_edges(**{edge: (lambda p=os.path.join(_OPS, f): p) for edge, f in ops_scripts.items()})  # ship-closure: optional (the ops files named by the calling script; each is a shipped ops script)
    core = importlib.import_module(core_name)
    mod = _module_of(g)
    for name in [n for n in g if not _is_dunder(n)]:
        del g[name]                       # the wrapper's own helpers; every other name is the core module's
    g[_CORE] = core
    g["__all__"] = list(getattr(core, "__all__", [n for n in dir(core) if not n.startswith("_")]))
    mod.__class__ = _alias_class(core)
    name = g.get("__name__")
    if name == "__main__" and hasattr(core, "main"):
        raise SystemExit(core.main())
    if sys.modules.get(name) is mod:
        sys.modules[name] = core          # imported by name (`import _vault_cli`): the importer gets core itself

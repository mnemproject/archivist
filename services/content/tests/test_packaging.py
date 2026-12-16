"""Regression guard: every runtime-loaded BUNDLE data file of THIS package must be shipped by packaging
(the yType schemas moved to mnem-core in wave 3; see `_BUNDLE_DIRS` below).

WHY THIS EXISTS (a real deployed-image bug, 2026-07-05): `content` loaded yType schemas
(`schema._BUNDLE` → `content/schemas/yettagam/*.ytype`, now `mnem_core/schemas/` since wave 3) and taxonomies (`taxonomy._BUNDLE` →
`content/taxonomies/*.json`) from disk at runtime. Dev + the whole test suite run from the SOURCE tree,
where those files are present — so they were green while `pip install content` SILENTLY DROPPED the data
files (pyproject declared no `package-data`). The first place `content` is installed as a package rather
than run from source — the intake Cloud Run image — crashed with `FileNotFoundError: …/schemas/yettagam/
base.ytype` on the first deposit it schema-gated.

The lesson: source-tree-green ≠ installed-artifact-green. This test asserts the `[tool.setuptools.
package-data]` globs cover EVERY file under each `_BUNDLE` directory, so a future edit that adds a data
dir (or drops the package-data) fails HERE, in-repo, instead of only in a deployed image.
"""
import os
import re

try:
    import tomllib  # py311+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

_CONTENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # services/content
_PKG = os.path.join(_CONTENT_ROOT, "content")

# The runtime BUNDLE dirs of THIS package (keep in sync with taxonomy._BUNDLE) — data, not modules.
# `schemas` moved to mnem-core with `schema` (wave 3): mnem_core/schemas is shipped by mnem-core's package-data and
# guarded there by tests/test_packaging.py; here tests/test_host_pusher.py checks the pinned wheel really contains it.
_BUNDLE_DIRS = ["taxonomies"]


def _glob_to_regex(pat: str) -> re.Pattern:
    """setuptools package-data glob → regex, relative to the package dir. `**` spans path segments,
    `*` stays within one segment."""
    out, i = [], 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif pat.startswith("**", i):
            out.append(".*"); i += 2
        elif pat[i] == "*":
            out.append("[^/]*"); i += 1
        else:
            out.append(re.escape(pat[i])); i += 1
    return re.compile("".join(out) + r"\Z")


def _package_data_patterns() -> list:
    with open(os.path.join(_CONTENT_ROOT, "pyproject.toml"), "rb") as f:
        cfg = tomllib.load(f)
    pd = cfg.get("tool", {}).get("setuptools", {}).get("package-data", {})
    assert "content" in pd, "pyproject [tool.setuptools.package-data].content is missing — bundled schemas/taxonomies would be dropped by `pip install`"
    return pd["content"]


def test_every_bundle_file_is_declared_package_data():
    pats = [_glob_to_regex(p) for p in _package_data_patterns()]
    missing = []
    for d in _BUNDLE_DIRS:
        base = os.path.join(_PKG, d)
        assert os.path.isdir(base), f"expected bundle dir {d}/ under content/ — update _BUNDLE_DIRS if it moved"
        for root, _dirs, files in os.walk(base):
            for fn in files:
                if fn.endswith(".pyc"):
                    continue
                rel = os.path.relpath(os.path.join(root, fn), _PKG)  # e.g. schemas/yettagam/base.ytype
                if not any(p.match(rel) for p in pats):
                    missing.append(rel)
    assert not missing, ("these runtime data files match NO package-data glob → a `pip install` would drop "
                         f"them (the deployed-image FileNotFoundError class): {missing}")

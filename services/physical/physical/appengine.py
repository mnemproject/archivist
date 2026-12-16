"""The APP ENGINE build+deploy arm — the App-Engine-STANDARD sibling of the Cloud Run deploy arm in
`custodian_toolbox.tools.deploy` (docs/app-engine-deploy-support-design.md PR 3; `mnem-gcp-deploy`
§7 rows 18 + 19).

Same shape as the Cloud Run arm on purpose: the orchestration and every `gcloud` argv are PURE and
unit-tested, and the infra-touching seams stay INJECTED (`checkout`, `run`, `fetch`, `read_dispatch`,
`write_dispatch`) so the whole path runs under a unit test with no gcloud, no network, and no code book.

Why App Engine is not just "Cloud Run with a different verb" — four platform facts this module exists to
handle, each learned the hard way and recorded in the skill:

1. **Standard cannot install path/workspace deps** (row 18), so a service VENDORS its sibling package
   sources side-by-side and ships a hand-maintained `requirements.txt` — which DRIFTS. A dep added to a
   vendored package is not reflected in the bundling service's requirements, and the service then 502s at
   boot with `ModuleNotFoundError`. Worse for DEFERRED imports (`import httpx` inside a method): a bare
   `import <svc>.app` check passes locally while boot crashes. So the preflight here is a static AST scan
   of every `.py` in the build context, which sees function-level imports too.
2. **Never promote blind** (row 18). `gcloud app deploy --no-promote` → hit the NEW version's own URL →
   only then `set-traffic`. Every one of the row-18 crashes was caught this way with zero production
   impact, so the promotion split is not optional politeness — it is the thing that made those failures
   survivable.
3. **`dispatch.yaml` is shared mutable state for the whole App Engine app, not per-tenant** — it is how
   mnem.com reaches `mnem-web` while every other host falls through to `default` (propertyBook.AI). A
   regenerate-and-deploy would silently take another tenant's routing with it, so the merge here is
   TEXTUAL and preserves every byte it did not come to change.
4. **A service runs as the default `<project>@appspot` SA** unless `app.yaml` says otherwise (row 19), so a
   secret granted to a dedicated SA is invisible to it and the service 403s at boot. This module therefore
   REPORTS the exact grant needed and never performs it: the skill's own row-19 note records that these
   bindings are operator IAM and that an agent-inferred grant is refused by the auto-mode classifier. The
   operator runs the command; we make sure they are told precisely which one.
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Sequence, Tuple

from .cloudrun import runtime_class_for
from .requests import AE_ENVS
# Row 46's floor check lives in its own STDLIB-ONLY module: it is a repo-wide gate
# (`ops/check-syntax-floor.py`) as much as a deploy preflight, and that gate must load without the
# `physical` package's jsonschema/content dependency chain. Re-exported here so the App Engine arm reads as
# one preflight surface.
from .syntax_floor import (SyntaxFloorError, SyntaxFloorReport, floor_interpreter,  # noqa: F401
                           parse_syntax_floor_output, preflight_syntax_floor,
                           runtime_python_version, syntax_floor_probe_argv, walk_python_files)

APPENGINE_RUNTIME = "app_engine"


class AppEngineError(Exception):
    """The App Engine arm refused to ship, or gcloud failed. Raised so the caller records NOTHING — a
    half-deployed App Engine service with a promoted broken version is the outcome this whole module is
    arranged to prevent."""


# ---------------------------------------------------------------------------------------------------------
# Row 18 · the import preflight (a STATIC AST scan, not an import)
# ---------------------------------------------------------------------------------------------------------

# Import name → PyPI distribution name, for the cases where they differ. Only entries that have actually
# bitten (or are one keystroke from biting) belong here: a wrong guess here reports a FALSE missing dep and
# blocks a good deploy, which is worse than the drift it is guarding.
IMPORT_TO_DIST = {
    "yaml": "pyyaml",
    "jwt": "pyjwt",
    "dateutil": "python-dateutil",
    "dotenv": "python-dotenv",
    "PIL": "pillow",
    "bs4": "beautifulsoup4",
    "attr": "attrs",
    "OpenSSL": "pyopenssl",
    "cv2": "opencv-python",
    "zxingcpp": "zxing-cpp",
    "pyotp": "pyotp",
    "httpx": "httpx",
    # `substrateinterface` (the module) ships as the `substrate-interface` distribution — the hyphen the
    # namespace/segment logic can't reintroduce, so a service that requires the CORRECT `substrate-interface`
    # is otherwise false-flagged as missing (the mnem chain stack imports it in mnembook/index).
    "substrateinterface": "substrate-interface",
}
# A DOTTED import whose distribution the namespace-prefix rule below still gets WRONG, so it is mapped
# outright. Two shapes bite: a versioned client surface (`google.cloud.tasks_v2` ships as `google-cloud-tasks`,
# not `…-tasks-v2`) and a compound leaf whose dist name is HYPHENATED where the module is fused
# (`google.cloud.secretmanager` ships as `google-cloud-secret-manager`). The segment-join rule can only ever
# produce `google-cloud-tasks-v2` / `google-cloud-secretmanager`, which no real requirement matches — so a
# correct requirements.txt would be false-blocked. Consulted FIRST in `_dist_candidates` (below). Only entries
# that have actually bitten a mnem App-Engine-Standard build belong here.
DOTTED_TO_DIST = {
    "google.cloud.tasks_v2": "google-cloud-tasks",
    "google.cloud.secretmanager": "google-cloud-secret-manager",
}
# A dotted import whose DISTRIBUTION is the dotted prefix — `google.cloud.datastore` ships as
# `google-cloud-datastore`, and matching only the first segment (`google`) would never find it.
NAMESPACE_PREFIXES = ("google.cloud", "google.auth", "google.api_core", "azure", "opentelemetry")


def _requirement_name(line: str) -> Optional[str]:
    """The distribution name from one `requirements.txt` line, or None for a blank/comment/flag line."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("-"):
        return None
    s = s.split("#", 1)[0].strip()
    # strip extras, version specifiers, environment markers, and any URL form
    s = s.split(";", 1)[0].strip()
    if "@" in s:                                     # `name @ https://…` direct reference
        s = s.split("@", 1)[0].strip()
    s = re.split(r"[\[<>=!~ ]", s, maxsplit=1)[0].strip()
    return _canon(s) or None


def _canon(name: str) -> str:
    """PEP 503 normalization — `-`/`_`/`.` all fold, case-insensitive, so `PyYAML` == `pyyaml`."""
    return re.sub(r"[-_.]+", "-", (name or "").strip()).lower()


def requirements_packages(requirements_text: str) -> set:
    """Every distribution named in a `requirements.txt`, PEP-503-normalized."""
    out = set()
    for line in (requirements_text or "").splitlines():
        name = _requirement_name(line)
        if name:
            out.add(name)
    return out


def scan_imports(source: str) -> set:
    """Every module a Python source file imports, as DOTTED names — including imports nested inside
    functions, methods, and `try:` blocks.

    That nesting is the entire point (row 18): the failures this guards against were DEFERRED imports —
    `import httpx` inside `BrevoMailer.__init__` — which a module-level import check never reaches, so the
    service "passed" locally and 502'd on boot. `ast.walk` visits every node regardless of depth.

    Syntax it cannot parse raises, deliberately: a build context holding an unparseable `.py` is not
    something to shrug past on the way to a deploy."""
    tree = ast.parse(source)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            # `level > 0` is an explicit relative import (`from . import x`) — always local, never a dep.
            if node.level and node.level > 0:
                continue
            if not node.module:
                continue
            if _is_namespace_prefix(node.module):
                # `from google.cloud import datastore` imports google.cloud.DATASTORE, and the distribution
                # is `google-cloud-datastore`. Recording only the module (`google.cloud`) would look for a
                # `google-cloud` dist that does not exist and report a false miss, so carry the child.
                for alias in node.names:
                    names.add(f"{node.module}.{alias.name}")
            else:
                names.add(node.module)
    return names


def _is_namespace_prefix(dotted: str) -> bool:
    """Whether `dotted` is exactly one of the namespace packages whose distribution name is the dotted path
    (`google.cloud` → the dist is `google-cloud-<child>`, never `google-cloud` alone)."""
    return dotted in NAMESPACE_PREFIXES


def _dist_candidates(dotted: str) -> list:
    """The distribution name(s) a dotted import could be satisfied by, most specific first."""
    # An exact override wins outright — these are the dotted names the segment-join rule below provably gets
    # wrong (a versioned client surface / a hyphenated compound leaf); see DOTTED_TO_DIST.
    if dotted in DOTTED_TO_DIST:
        return [_canon(DOTTED_TO_DIST[dotted])]
    for prefix in NAMESPACE_PREFIXES:
        if dotted == prefix or dotted.startswith(prefix + "."):
            # google.cloud.datastore → google-cloud-datastore, then google-cloud
            parts = dotted.split(".")
            return [_canon("-".join(parts[:n])) for n in range(len(parts), 1, -1)]
    top = dotted.split(".", 1)[0]
    mapped = IMPORT_TO_DIST.get(top)
    return [_canon(mapped)] if mapped else [_canon(top)]


def _is_stdlib(dotted: str) -> bool:
    top = dotted.split(".", 1)[0]
    # `sys.stdlib_module_names` is 3.10+. The skill's row-18 note is explicit that a local check must run on
    # python3.12 because system python3 is often older — so on an old interpreter we must NOT silently treat
    # everything as third-party (that would report the whole stdlib as missing).
    names = getattr(sys, "stdlib_module_names", None)
    if names is None:                                    # pragma: no cover — 3.9 and older
        raise AppEngineError(
            "the import preflight needs python3.10+ for sys.stdlib_module_names; run it under python3.12 "
            "(mnem-gcp-deploy §7 row 18: an older interpreter yields FALSE NEGATIVES)")
    return top in names or top == "__future__"


# ---------------------------------------------------------------------------------------------------------
# `.gcloudignore` — the set of files the deploy will actually UPLOAD
# ---------------------------------------------------------------------------------------------------------
#
# `gcloud app deploy` honours a `.gcloudignore` in the source directory and does not upload what it matches.
# A preflight that scans what the deploy never receives fails on imports that are CORRECTLY absent from
# requirements.txt — most sharply `tests/` importing `pytest`, and the live consequence was a test suite
# deleted from a codebook to get a deploy through. So the scan is narrowed to the upload set.
#
# The narrowing is the dangerous direction, and every choice below is made to FAIL CLOSED. A file wrongly
# SKIPPED is a boot-time `ModuleNotFoundError` in production; a file wrongly SCANNED is only a blocked deploy
# an operator can read. So a pattern this matcher does not fully understand is made INERT (it never causes a
# skip) rather than approximated — and because an unsupported NEGATION would silently leave files ignored
# that gcloud would have re-included, a single unsupported negation discards the whole ignore file and the
# scan reverts to everything.
#
# Deliberately unsupported, and therefore inert:
#   * character classes (`[a-z]`, `[!abc]`) — approximating them could skip the wrong files
#   * `\` escapes other than a leading `\!` / `\#`
#   * consecutive asterisks that are not a whole path segment (`a**b`), which gitignore calls invalid
#   * `#!include:` directives (gcloud's own extension) — a leading `#` is a comment, so the included file's
#     patterns simply never apply, which can only widen the scan

_GCLOUDIGNORE = ".gcloudignore"


@dataclass(frozen=True)
class _IgnoreRule:
    regex: Any                                           # compiled, anchored, full-match
    negated: bool
    dir_only: bool


class GcloudIgnore:
    """A parsed `.gcloudignore` (gitignore syntax), asked one relative path at a time.

    Empty — no file, or a file disowned for holding an unsupported negation — matches NOTHING, which is
    exactly the pre-existing behaviour of scanning the whole build context."""

    def __init__(self, rules: Sequence[_IgnoreRule] = ()):
        self._rules = list(rules)

    def __bool__(self) -> bool:
        return bool(self._rules)

    def _decide(self, rel: str, is_dir: bool) -> Optional[bool]:
        """LAST match wins (gitignore's rule) — True ignored, False re-included, None unmatched."""
        decision = None
        for rule in self._rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.match(rel):
                decision = not rule.negated
        return decision

    def ignores(self, relpath: str, *, is_dir: bool = False) -> bool:
        """Whether `gcloud` would leave `relpath` out of the upload.

        An explicit re-include of the path itself wins outright, even under an excluded parent — git would
        keep such a file excluded, so this errs toward SCANNING, which is the safe error."""
        rel = relpath.replace(os.sep, "/").strip("/")
        if not rel or not self._rules:
            return False
        own = self._decide(rel, is_dir)
        if own is not None:
            return own
        # An ignored DIRECTORY takes its whole subtree with it. Walking the ancestors gets that without
        # pruning the traversal, so which files are visited is decided by the patterns and nothing else.
        parts = rel.split("/")
        for n in range(1, len(parts)):
            if self._decide("/".join(parts[:n]), True) is True:
                return True
        return False


def _ignore_segment_regex(seg: str) -> str:
    """One path segment of a pattern → regex. `*` and `?` never cross a `/`."""
    out = []
    for ch in seg:
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _ignore_pattern_regex(body: str, anchored: bool) -> Optional[str]:
    """A pattern body → an anchored full-match regex, or None when it uses syntax this matcher refuses to
    approximate (the caller then makes it inert)."""
    if "[" in body or "]" in body or "\\" in body:
        return None
    segs = body.split("/")
    if any(seg == "" for seg in segs):                   # `a//b` and friends — malformed, not guessed at
        return None
    out = []
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            out.append("(?:.+)" if last else "(?:[^/]+/)*")
            continue
        if "**" in seg:                                  # gitignore calls other consecutive `*` invalid
            return None
        out.append(_ignore_segment_regex(seg))
        if not last:
            out.append("/")
    # A pattern with no `/` matches its BASENAME at any depth; one with a `/` is anchored at the context root.
    prefix = "" if anchored else "(?:.*/)?"
    return "".join(("\\A", prefix, *out, "\\Z"))


def parse_gcloudignore(text: str) -> GcloudIgnore:
    """Parse `.gcloudignore` text (gitignore syntax) into a matcher."""
    rules = []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line or line.startswith("#"):             # blank, comment, and `#!include:` directives
            continue
        negated = False
        body = line
        if body.startswith("!"):
            negated, body = True, body[1:]
        elif body.startswith("\\!") or body.startswith("\\#"):
            body = body[1:]                              # an escaped leading `!`/`#` is a literal
        dir_only = body.endswith("/")
        if dir_only:
            body = body[:-1]
        if body.startswith("/"):
            anchored, body = True, body[1:]
        else:
            anchored = "/" in body
        if not body:
            continue
        regex = _ignore_pattern_regex(body, anchored)
        if regex is None:
            if negated:
                # We cannot tell WHICH files this would have re-included, so no positive rule in this file
                # can be trusted either. Disown the lot and scan everything.
                return GcloudIgnore()
            continue                                     # inert: an unreadable exclusion never skips
        rules.append(_IgnoreRule(re.compile(regex), negated, dir_only))
    return GcloudIgnore(rules)


def load_gcloudignore(workdir: str, *, filename: str = _GCLOUDIGNORE) -> GcloudIgnore:
    """The `.gcloudignore` at the build-context root, or an empty (matches-nothing) matcher."""
    try:
        with open(os.path.join(workdir, filename), encoding="utf-8", errors="replace") as fh:
            return parse_gcloudignore(fh.read())
    except OSError:
        return GcloudIgnore()


def local_module_names(workdir: str, *, ignore: Optional[GcloudIgnore] = None) -> set:
    """The module/package names the build context itself provides — a vendored sibling package directory or a
    top-level `.py`. These are exactly what must NOT be reported as a missing dependency: vendoring them
    side-by-side IS the row-18 workaround for Standard's inability to install path deps.

    An entry the `.gcloudignore` excludes is NOT such a name: it does not get uploaded, so a module importing
    it boots into `ModuleNotFoundError`. Dropping it here reports a missing dep — a blocked deploy — which is
    the direction that costs an operator a look rather than a 502."""
    if ignore is None:
        ignore = load_gcloudignore(workdir)
    names = set()
    try:
        entries = sorted(os.listdir(workdir))
    except OSError:
        return names
    for entry in entries:
        full = os.path.join(workdir, entry)
        if os.path.isdir(full) and not entry.startswith(".") and entry != "__pycache__":
            if ignore.ignores(entry, is_dir=True):
                continue
            names.add(entry)                             # a vendored package (with or without __init__.py)
        elif entry.endswith(".py"):
            if ignore.ignores(entry):
                continue
            names.add(entry[:-3])
    return names


def iter_python_files(workdir: str, *, ignore: Optional[GcloudIgnore] = None) -> Iterable[str]:
    """Every `.py` the deploy will UPLOAD, skipping the noise directories a deploy never ships from and
    anything the context-root `.gcloudignore` excludes."""
    if ignore is None:
        ignore = load_gcloudignore(workdir)
    # The noise-directory walk is `syntax_floor.walk_python_files`; the `.gcloudignore` narrowing is the
    # layer this function adds on top. Two copies of "which files are source" would drift into two answers.
    for full in walk_python_files(workdir):
        if ignore.ignores(os.path.relpath(full, workdir)):
            continue
        yield full


@dataclass
class PreflightReport:
    """What the row-18 scan found. `.ok` iff nothing third-party is imported but unrequired AND every file
    the deploy uploads parsed.

    `unparseable` is FATAL, and was not until row 46. A file this scan cannot read is a file whose imports
    were never checked, so it was skipped in the one direction the rest of this module refuses to be
    skipped in — and the row-46 case makes it worse than a gap: source that parses for the author and not
    for the target lands here, and a preflight that shrugged reported the deploy clean."""
    missing: dict = field(default_factory=dict)     # dist name -> [source files that import it]
    scanned: int = 0
    requirements: set = field(default_factory=set)
    unparseable: list = field(default_factory=list)  # [(path, message)]

    @property
    def ok(self) -> bool:
        return not self.missing and not self.unparseable

    def summary(self) -> str:
        if self.ok:
            return (f"import preflight OK: {self.scanned} files scanned against "
                    f"{len(self.requirements)} requirements")
        parts = []
        if self.missing:
            lines = [f"{dist} (imported by {', '.join(sorted(set(files))[:3])})"
                     for dist, files in sorted(self.missing.items())]
            parts.append("third-party imports absent from requirements.txt: " + "; ".join(lines))
        if self.unparseable:
            here = f"{sys.version_info[0]}.{sys.version_info[1]}"
            lines = [f"{path} ({message})" for path, message in sorted(self.unparseable)[:5]]
            parts.append(f"unparseable on the scanning interpreter (python{here}), so their imports were "
                         f"never checked: " + "; ".join(lines))
        return "import preflight FAILED — " + "; and ".join(parts)


def preflight_imports(workdir: str, *, requirements_filename: str = "requirements.txt",
                      extra_provided: Sequence[str] = ()) -> PreflightReport:
    """Row 18's guard: statically scan every `.py` `gcloud` will UPLOAD from `workdir` and report third-party
    imports that `requirements.txt` does not name.

    "Will upload" is the `.gcloudignore` at the context root: scanning what the deploy never receives fails
    on deps that are correctly absent from requirements (a `tests/` tree importing `pytest`), and the way
    that gets "fixed" in the field is by deleting the tests.

    An import is a MISSING dep only when it is none of: stdlib, a module the build context itself vendors,
    something already required, or explicitly declared provided (`extra_provided` — e.g. App Engine's own
    preinstalled surface). Anything else is a boot-time `ModuleNotFoundError` waiting to happen.

    Conservative in the direction that matters: a name we cannot classify is reported rather than passed, so
    the failure mode is a blocked deploy the operator can inspect, not a 502 in production."""
    req_path = os.path.join(workdir, requirements_filename)
    requirements = set()
    if os.path.isfile(req_path):
        with open(req_path, encoding="utf-8", errors="replace") as fh:
            requirements = requirements_packages(fh.read())

    provided = {_canon(p) for p in extra_provided}
    # Read once and share, so the file set scanned and the vendored names credited come from the SAME
    # answer to "what does the deploy upload".
    ignore = load_gcloudignore(workdir)
    local = local_module_names(workdir, ignore=ignore)
    report = PreflightReport(requirements=requirements)

    for path in iter_python_files(workdir, ignore=ignore):
        rel = os.path.relpath(path, workdir)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                imported = scan_imports(fh.read())
        except SyntaxError as exc:
            report.unparseable.append((rel, str(exc)))
            continue
        report.scanned += 1
        for dotted in sorted(imported):
            top = dotted.split(".", 1)[0]
            if top in local or _is_stdlib(dotted):
                continue
            candidates = _dist_candidates(dotted)
            if any(c in requirements or c in provided for c in candidates):
                continue
            report.missing.setdefault(candidates[0], []).append(rel)
    return report


# ---------------------------------------------------------------------------------------------------------
# The gcloud argv builders (pure)
# ---------------------------------------------------------------------------------------------------------

# Flags this function already decides — gcloud honours the LAST occurrence of a repeated flag, so an
# `extra` entry naming one of these would silently override the safety-critical choice made above it
# (most acutely `--promote`, which would defeat row 18's whole no-promote-until-verified guarantee).
# Refused outright rather than trusted to not collide.
_RESERVED_DEPLOY_FLAGS = ("--quiet", "--project", "--version", "--promote", "--no-promote")


def gcloud_app_deploy_argv(*, app_yaml: str, project: Optional[str] = None, version: Optional[str] = None,
                           promote: bool = False, extra: Sequence[str] = ()) -> list:
    """`gcloud app deploy <app.yaml>` (pure). `promote=False` is the DEFAULT and emits `--no-promote`: row 18
    is emphatic that a new version must serve its own URL and be verified before it takes traffic."""
    if not app_yaml:
        raise AppEngineError("an app.yaml path is required (App Engine Standard deploys a descriptor, not a "
                             "Dockerfile — that is the Flex/Cloud Run shape)")
    stray = [f for f in extra if f in _RESERVED_DEPLOY_FLAGS]
    if stray:
        raise AppEngineError(f"extra {stray} would override a flag this function already sets — gcloud "
                             f"honours the LAST occurrence, so this could silently defeat --no-promote or "
                             f"redirect --project/--version. Pass project/version/promote as their own "
                             f"named params instead.")
    argv = ["gcloud", "app", "deploy", app_yaml, "--quiet"]
    if project:
        argv += ["--project", project]
    if version:
        argv += ["--version", version]
    argv.append("--promote" if promote else "--no-promote")
    argv += list(extra)
    return argv


def gcloud_set_traffic_argv(*, service: str, version: str, project: Optional[str] = None) -> list:
    """`gcloud app services set-traffic <svc> --splits=<ver>=1` (pure) — the PROMOTION half of row 18."""
    if not service:
        raise AppEngineError("a service name is required to set traffic")
    if not version:
        raise AppEngineError("a version id is required to set traffic (nothing to promote)")
    argv = ["gcloud", "app", "services", "set-traffic", service,
            f"--splits={version}=1", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_list_services_argv(*, project: Optional[str] = None) -> list:
    """`gcloud app services list` (pure) — the probe behind `default_service_exists`."""
    argv = ["gcloud", "app", "services", "list", "--format=value(id)", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_app_describe_argv(*, project: Optional[str] = None) -> list:
    """`gcloud app describe` (pure) — the probe for "has an App Engine application ever been created in this
    project?". Non-zero rc means no application exists, which is a DIFFERENT and much larger fact than "this
    service does not exist yet": before any App Engine deploy can land, `gcloud app create --region` must
    have run, and that call fixes the application's region PERMANENTLY (see `gcloud_app_create_argv`).

    A `--project` is not optional in spirit here — every gcloud call without one falls back to the ambient
    `gcloud config` project — but it is accepted as optional to match every other builder in this module,
    which take the same shape and are all called with one."""
    argv = ["gcloud", "app", "describe", "--format=value(id)", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_app_create_argv(*, region: str, project: Optional[str] = None) -> list:
    """`gcloud app create --region=<r>` (pure) — the one-time, PER-PROJECT, IRREVERSIBLE act that brings an
    App Engine application into existence.

    IRREVERSIBLE IS LITERAL AND IS WHY THIS IS ITS OWN BUILDER RATHER THAN A LINE INSIDE THE DEPLOY. An App
    Engine application's region is fixed at creation and can never be changed; the only way to move it is to
    delete the whole GCP project. This call is the reason `policy.NON_DELEGABLE_PARAMS` refuses to
    auto-delegate a `platform="app_engine"` deploy. So the region
    is REQUIRED and has no default: a caller that did not name one has not made a permanent decision, and
    inheriting the Cloud Run `region` param would let a routine deploy fix a project's App Engine region as
    a side effect of a flag meant for something else."""
    if not region:
        raise AppEngineError(
            "`gcloud app create` requires a region, and it has no default: an App Engine application's "
            "region is fixed PERMANENTLY at creation (the only way to change it is to delete the GCP "
            "project), so it is not a choice to make on a caller's behalf")
    argv = ["gcloud", "app", "create", f"--region={region}", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def app_exists(rc: int) -> bool:
    """Whether `gcloud app describe` found an application. A rc of 0 is the only "yes" — gcloud exits
    non-zero both when no application exists and when the caller cannot see the project, and neither is a
    state a deploy may proceed from, so they collapse to the same answer here."""
    return rc == 0


# The one DNS target every App Engine custom domain points at — a DNS-ONLY (never proxied) CNAME. App Engine
# routes by Host header, so a proxied CNAME 404s exactly as `skills/mnem-domains/SKILL.md` records for
# host-routed backends. This is the App Engine analogue of Cloud Run's per-service `run.app` host — but there
# is only one, shared by every mapped domain, because routing to the right service happens via dispatch.yaml.
GHS_HOST = "ghs.googlehosted.com"


def gcloud_domain_mappings_list_argv(*, project: Optional[str] = None) -> list:
    """`gcloud app domain-mappings list` (pure) — the probe behind `domain_mapping_exists`, so a re-expose
    does not call `create` on a domain already mapped (which errors `ALREADY_EXISTS` and would abort an
    otherwise-idempotent expose)."""
    argv = ["gcloud", "app", "domain-mappings", "list", "--format=value(id)", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_domain_mapping_create_argv(*, domain: str, project: Optional[str] = None) -> list:
    """`gcloud app domain-mappings create <domain>` (pure). App Engine's custom-domain mechanism is NOT a
    proxied CNAME to a run.app host (Cloud Run's shape) — it is a domain MAPPING plus a DNS-only CNAME to
    `ghs.googlehosted.com`, and it REQUIRES the domain's apex be verified in the project first (an operator
    act; an unverified domain makes this command fail). `--certificate-management=automatic` lets App Engine
    provision and renew the managed TLS cert once DNS resolves."""
    if not domain:
        raise AppEngineError("a domain is required to create an App Engine domain mapping")
    argv = ["gcloud", "app", "domain-mappings", "create", domain,
            "--certificate-management=automatic", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_dispatch_deploy_argv(*, dispatch_yaml: str, project: Optional[str] = None) -> list:
    """`gcloud app deploy <dispatch.yaml>` (pure). Dispatch is APP-WIDE routing, not a versioned service, so
    it takes no `--promote`/`--version` (those are for service versions) — deploying it applies the whole
    merged routing table at once. Contrast `gcloud_app_deploy_argv`, which deploys a service descriptor and
    defaults to `--no-promote` precisely because a service version must be verified before it takes traffic."""
    if not dispatch_yaml:
        raise AppEngineError("a dispatch.yaml path is required to deploy dispatch routing")
    argv = ["gcloud", "app", "deploy", dispatch_yaml, "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_domain_mapping_describe_argv(*, domain: str, project: Optional[str] = None) -> list:
    """`gcloud app domain-mappings describe <domain>` (pure) — the READ that recovers a mapping's REQUIRED
    DNS RECORDS when the mapping already exists.

    It exists because `create` is the only call that reports those records, and `create` on an existing
    mapping errors `ALREADY_EXISTS`. Without this read an idempotent re-bind has two options and both are
    wrong: fail on a mapping that is exactly what was asked for, or write DNS from values this code carries
    itself — and the values are Google's front-end addresses, which this estate must never hard-code."""
    if not domain:
        raise AppEngineError("a domain is required to describe an App Engine domain mapping")
    argv = ["gcloud", "app", "domain-mappings", "describe", domain, "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def gcloud_domain_mapping_delete_argv(*, domain: str, project: Optional[str] = None) -> list:
    """`gcloud app domain-mappings delete <domain>` (pure) — the first half of a RE-CREATE.

    It exists for one reason and should be used for no other: a managed certificate that was minted before
    its DNS resolved never retries to a conclusion, and deleting the mapping is the only way to mint a fresh
    one (see `apex_binding.settle_certificate`, which is the sole caller and which does it at most once).
    Deleting a mapping takes the host offline until the create that follows, so this is not a teardown tool —
    a retire goes through `publish.fulfil_retire_domain` and the book."""
    if not domain:
        raise AppEngineError("a domain is required to delete an App Engine domain mapping")
    argv = ["gcloud", "app", "domain-mappings", "delete", domain, "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def certificate_state(output: str) -> dict:
    """The managed-certificate state a domain mapping reports: `{"certificate_id", "pending_id"}`, each a
    string or `""`.

    App Engine's `sslSettings` carries BOTH ids and the difference between them is the difference between a
    host that serves HTTPS and one that does not:

        sslSettings:
          certificateId: 12345                    # ISSUED — the host serves HTTPS
          pendingManagedCertificateId: 67890      # being validated — the host does not, yet

    Parsed rather than assumed, and both are read even though only one decides, because "pending with no
    certificate" and "pending alongside an issued certificate" are different states and only the first is
    the stall (`apex_binding.settle_certificate`). Values are returned as strings — they are opaque ids, and
    the estate compares them for presence and for change, never for magnitude."""
    out = {"certificate_id": "", "pending_id": ""}
    for raw in (output or "").splitlines():
        key, sep, val = raw.strip().partition(":")
        if not sep:
            continue
        key, val = key.strip(), val.strip().strip("'\"")
        if key == "certificateId":
            out["certificate_id"] = val
        elif key == "pendingManagedCertificateId":
            out["pending_id"] = val
    return out


# The record types an App Engine domain mapping can require. A SUBDOMAIN mapping asks for one CNAME to
# `ghs.googlehosted.com`; an APEX mapping asks for a SET of A and AAAA records, because a zone root cannot
# hold a CNAME (RFC 1034 §3.6.2 — a CNAME may not coexist with the SOA/NS records every apex carries).
# That is the whole reason the apex path cannot reuse the subdomain one.
DNS_RECORD_TYPES = ("A", "AAAA", "CNAME")

# What a plausible value for each type looks like — used ONLY to reject a false positive from gcloud's
# prose ("A record", "AAAA entries") when scanning its table output. Not a validator of Google's answer:
# the addresses themselves are never checked against a list, because a list is the hard-coding this whole
# parser exists to avoid.
_RECORD_DATA_RE = {
    "A": re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$"),
    "AAAA": re.compile(r"^[0-9a-fA-F:]{2,}$"),
    "CNAME": re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?$"),
}


def required_dns_records(output: str) -> list:
    """The DNS records the PLATFORM says a domain mapping requires, as `[(type, data), …]` in the order
    reported, de-duplicated. `[]` when the output names none.

    **THE RECORDS COME FROM GOOGLE'S ANSWER, NEVER FROM A CONSTANT IN THIS REPO.** App Engine's apex
    front-end addresses are Google's to change, are not documented as stable, and differ per app in ways
    nothing here can predict. A hard-coded set is a zone that silently points at the wrong place on the day
    they rotate — with every gate in the bind path green, because nothing would have asked. So this parses
    what `domain-mappings create`/`describe` reported and the caller REFUSES to write DNS when it parsed
    nothing, rather than falling back to a remembered value.

    TWO SHAPES, because gcloud emits two. `describe` (and `create`, whose default format echoes the created
    resource) prints the resource as YAML:

        resourceRecords:
        - rrdata: 216.239.32.21
          type: A

    while `create` also prints a human table of the entries to add (`A    216.239.32.21`). The YAML shape
    wins when present — it is the structured one — and the table scan is the fallback. The fallback checks
    each candidate's DATA against `_RECORD_DATA_RE` so that the word "A" in a sentence of gcloud's prose
    cannot become an A record pointing at the next word."""
    text = output or ""
    pairs: list = []
    cur: dict = {}
    for raw in text.splitlines():
        s = raw.strip()
        if s.startswith("- "):
            cur = {}
            s = s[2:].strip()
        key, sep, val = s.partition(":")
        key = key.strip()
        if not sep or key not in ("rrdata", "type"):
            continue
        cur[key] = val.strip().strip("'\"")
        if cur.get("type") and cur.get("rrdata"):
            pairs.append((cur["type"].strip().upper(), cur["rrdata"].strip()))
            cur = {}
    if not pairs:
        for raw in text.splitlines():
            tokens = raw.split()
            for i, tok in enumerate(tokens[:-1]):
                rtype = tok.strip().upper()
                if rtype not in DNS_RECORD_TYPES:
                    continue
                data = tokens[i + 1].strip()
                if _RECORD_DATA_RE[rtype].match(data):
                    pairs.append((rtype, data))
                break
    out: list = []
    for rtype, data in pairs:
        if rtype in DNS_RECORD_TYPES and (rtype, data) not in out:
            out.append((rtype, data))
    return out


def domain_mapping_exists(list_output: str, domain: str) -> bool:
    """Whether `domain` is already among the mappings `gcloud app domain-mappings list` reported — the
    idempotency probe that keeps a re-exposed host from erroring on a second `create`. Compared
    case-insensitively because a hostname's case is not significant, and gcloud echoes ids verbatim."""
    want = (domain or "").strip().lower()
    return bool(want) and any(line.strip().lower() == want for line in (list_output or "").splitlines())


_VERSION_RE = re.compile(r"[\w.-]*?(\d{8}t\d{6})", re.IGNORECASE)


def deployed_version(output: str) -> Optional[str]:
    """The version id from `gcloud app deploy` output. gcloud prints a timestamp id like `20260728t143512`
    (and echoes it in the version URL), so that shape is what is matched."""
    m = _VERSION_RE.search(output or "")
    return m.group(1) if m else None


def version_url(*, project: str, service: str, version: str, domain: str = "as.r.appspot.com") -> str:
    """The URL that addresses ONE version directly, bypassing traffic splits — the `-dot-` form. This is what
    row 18 means by "hit the version URL": it reaches the new code even while it serves 0% of traffic, which
    is the only reason --no-promote is verifiable at all."""
    if not (project and service and version):
        raise AppEngineError("project, service and version are all required to address a version URL")
    return f"https://{version}-dot-{service}-dot-{project}.{domain}"


def appspot_default_sa(project: str) -> str:
    """The SA an App Engine service runs as unless `app.yaml` sets `service_account:` (row 19)."""
    if not project:
        raise AppEngineError("a project is required to name its default App Engine service account")
    return f"{project}@appspot.gserviceaccount.com"


def secret_accessor_grant_argv(*, project: str, secret: str, member_sa: Optional[str] = None) -> list:
    """The EXACT command that fixes a row-19 boot 403, for the operator to run.

    Deliberately returns argv instead of executing: the skill's row-19 note records that these bindings are
    operator IAM and that an agent-inferred grant is refused by the auto-mode classifier. So the useful thing
    this code can do is remove all ambiguity about WHICH grant is needed — never to attempt it."""
    sa = member_sa or appspot_default_sa(project)
    return ["gcloud", "secrets", "add-iam-policy-binding", secret,
            "--member", f"serviceAccount:{sa}",
            "--role", "roles/secretmanager.secretAccessor",
            "--project", project, "--quiet"]


# ---------------------------------------------------------------------------------------------------------
# app.yaml / dispatch.yaml
# ---------------------------------------------------------------------------------------------------------

# The branch a deploy builds from. A codebook is a kilai repo: its source lives in the `/worktrees/<branch>/`
# projection of a BRANCH, and `main` is the one a deploy checks out. This is not a default that a codebook
# may decline — a book with no branches has nothing for a deploy to build, and that is a defect in how the
# book was WRITTEN, not a second supported codebook shape.
DEPLOY_BRANCH = "main"


def build_context_is_empty(workdir: str) -> bool:
    """Whether `workdir` holds NO FILES AT ALL (missing, or a tree of empty dirs) — the state a checkout of
    a codebook with no deployable branch leaves behind, as distinct from a tree that landed but lacks a
    particular descriptor. An `os.walk` rather than `os.listdir`, because a checkout that created the folder
    SKELETON and no leaves is just as empty as one that created nothing."""
    if not os.path.isdir(workdir or ""):
        return True
    for _root, _dirs, files in os.walk(workdir):
        if files:
            return False
    return True


def app_yaml_path(workdir: str, *, filename: str = "app.yaml", ae_env: str = "standard",
                  code_book: Optional[str] = None) -> str:
    """The descriptor App Engine deploys (BOTH environments deploy an `app.yaml` — Flex just also needs a
    Dockerfile beside it). Absent is a hard error, and the message names which fork the operator is on rather
    than saying "file not found": a Dockerfile-only context is Cloud-Run/FLEX-shaped, and Standard needs the
    row-18 reshape (app.yaml + vendored deps + requirements.txt).

    AN EMPTY BUILD CONTEXT IS A DIFFERENT FAULT AND SAYS SO. This refusal used to read `no app.yaml at the
    code-book branch root` for BOTH states, and the live failure that produced cost real diagnosis time: a
    governed deploy of a codebook whose leaves genuinely included `app.yaml` came back with it, so the
    reader went looking for a missing file in a book that had one. The actual state was an EMPTY DIRECTORY
    — the book had no `main` branch, so the checkout had nothing to materialize — and "branch root" named
    a directory level that does not exist on disk to go look in.

    The two states have different fixes and now say so. No files at all is a WRITE-side fault, and no amount
    of looking at descriptors will find it. Files but no descriptor is the ordinary packaging fault, and
    keeps its Dockerfile/flex hints.

    IT HAS TWO WRITE-SIDE CAUSES, AND THE MESSAGE NAMES BOTH. This refusal used to attribute an empty
    context solely to a codebook written without a `main` branch. That was the wrong half of the answer for
    the failure it was written from: the book in question HAD its branch, committed and readable — nothing
    had ever checked it out, because `KilaiLocal.clone` replicates sealed blobs into a store and writes no
    working copy at all (#501). A caller that clones and does not materialize gets an empty directory from a
    perfectly well-formed book, so "your book has no branch" would send that reader to rewrite a book that
    was fine.

    `code_book` (optional) is the codebook uuid, so the empty-context refusal names WHICH book must be
    rewritten. Omitted, the message still states the fault; it just cannot point at the book."""
    path = os.path.join(workdir, filename)
    if os.path.isfile(path):
        return path
    if build_context_is_empty(workdir):
        book = f"code book {code_book!r}" if code_book else "the code book"
        raise AppEngineError(
            f"{book} produced an EMPTY build context at {workdir!r} — not one file reached it, so there is "
            f"no {filename} to find and nothing to deploy. A deploy builds the `{DEPLOY_BRANCH}` BRANCH of "
            f"a codebook (its /worktrees/{DEPLOY_BRANCH}/ projection), so an empty checkout means this book "
            f"HAS NO DEPLOYABLE BRANCH — or nothing CHECKED ONE OUT. This is a WRITE-side fault, not a "
            f"missing {filename}: go look at how the codebook was written (it must commit to "
            f"`{DEPLOY_BRANCH}`) and at whether the caller materialized the branch into this directory "
            f"(`bootstrap.kilai.materialise_worktree` — a kilai CLONE writes no working copy), not at "
            f"whether the book contains a {filename}.")
    has_dockerfile = os.path.isfile(os.path.join(workdir, "Dockerfile"))
    if has_dockerfile and ae_env == "standard":
        extra = (" — this build context has a Dockerfile instead, which is the Cloud Run / App-Engine-FLEX "
                 "shape; App-Engine-STANDARD needs an app.yaml + vendored deps + requirements.txt")
    elif has_dockerfile:
        extra = (" — App-Engine-FLEX builds the Dockerfile that IS here, but it still needs a minimal "
                 "app.yaml declaring `env: flex` and the service name; a Dockerfile alone is the Cloud "
                 "Run shape")
    else:
        extra = ""
    raise AppEngineError(f"no {filename} at the root of the build context {workdir!r} (which does hold "
                         f"files){extra}")


# A top-level `key: value` line, with a TRAILING COMMENT tolerated — the same treatment #435 gave
# `_DISPATCH_KEY_RE`/`_DISPATCH_ENTRY_RE` for dispatch.yaml, applied to app.yaml's scalars rather than
# reinvented, because it is the identical defect: `value.partition(":")` reads `env: flex  # the VM arm` as the
# value `"flex  # the VM arm"`, which equals nothing and so silently reads as App Engine's absent-key DEFAULT.
# A trailing comment on a hand-edited descriptor is ordinary, and every consumer of these readers treats an
# unrecognised value as "not declared" — so the blindness always fails toward the cheap-looking answer.
#
# Anchored at column 0 (`(?![ \t])`) so a NESTED key never matches: `env_variables:\n  env: flex` must stay
# invisible, and an indentation-blind read of app.yaml would find `env: flex` inside an env-var block.
_YAML_SCALAR_RE = re.compile(r"^(?![ \t])(?P<key>[A-Za-z_][\w.-]*)\s*:\s*(?P<value>.*?)\s*(?:#.*)?$")


def app_yaml_scalar(app_yaml_text: str, key: str) -> Optional[str]:
    """The value of a TOP-LEVEL scalar `key:` in an app.yaml, or None when absent/empty. Quote- and
    trailing-comment tolerant; deliberately narrow (`physical` is stdlib-only, and these reads WARN or
    CROSS-CHECK, never rewrite the file). The single reader every app.yaml key below goes through, so a parsing
    defect fixed here is fixed for all of them at once."""
    for line in (app_yaml_text or "").splitlines():
        m = _YAML_SCALAR_RE.match(line)
        if m is None or m.group("key") != key:
            continue
        value = m.group("value").strip().strip("'\"").strip()
        if value:
            return value
    return None


_FLEX_SPELLINGS = ("flex", "flexible")
# YAML 1.1 truthy spellings — `vm: yes` and `vm: on` are `True` to a real YAML loader, and gcloud uses one.
_YAML_TRUE = ("true", "yes", "on", "1")
_YAML_FALSE = ("false", "no", "off", "0")


def app_yaml_env(app_yaml_text: str) -> str:
    """The App Engine environment a descriptor asks for: `flex` when it says `env: flex` (or the older
    `flexible`), or when it uses the LEGACY `vm: true` spelling of flexible; else `standard` — which is App
    Engine's own default when neither is present.

    Read in order to CROSS-CHECK against the requested `ae_env`, and that check matters more than it looks.
    The environments differ in what they cost AT REST (Standard scales to zero; Flex holds >=1 VM
    continuously) and in what the build even consumes (vendored sources + requirements.txt vs a Dockerfile).
    Deploying an `env: flex` descriptor while believing it is Standard means silently beginning to pay for a
    held VM that no janitor is watching.

    `vm: true` IS `env: flex`, and missing that was a real bypass of exactly the check above (#437 review).
    `runtime: custom` + `vm: true` is the original, still-accepted spelling of a Flex container deploy; read as
    `"standard"` it passed the cross-check, deployed as Standard, and filed `runtime_class="cloudrun"`
    (scale-to-zero, no janitor) on a record whose service holds a VM continuously. The cross-check exists to
    prevent precisely that, so the reader must know both spellings — a wall that only knows the modern spelling
    of the thing it guards is not a wall.

    A descriptor that declares BOTH and CONTRADICTS itself (`env: standard` + `vm: true`) RAISES rather than
    picking a winner. Either guess is wrong half the time and both halves cost real money in one direction or
    the other; the descriptor is genuinely ambiguous and the operator has to say which they meant."""
    declared_env = app_yaml_scalar(app_yaml_text, "env")
    env = None
    if declared_env:
        low = declared_env.lower()
        env = "flex" if low in _FLEX_SPELLINGS else low

    vm = app_yaml_scalar(app_yaml_text, "vm")
    vm_flex = None
    if vm is not None:
        low = vm.lower()
        if low in _YAML_TRUE:
            vm_flex = True
        elif low in _YAML_FALSE:
            vm_flex = False

    if vm_flex is not None and env is not None:
        env_is_flex = env == "flex"
        if env_is_flex != vm_flex:
            raise AppEngineError(
                f"app.yaml contradicts itself about its environment: `env: {declared_env}` says "
                f"{'flexible' if env_is_flex else 'standard'} while `vm: {vm}` says "
                f"{'flexible' if vm_flex else 'standard'} (`vm: true` is App Engine's LEGACY spelling of "
                f"flexible). Refusing to guess — the two environments differ in what they cost at rest and in "
                f"what the build consumes, so guessing wrong silently changes the bill. Declare one.")
    if vm_flex:
        return "flex"
    return env or "standard"


def has_dockerfile(workdir: str) -> bool:
    """Whether the build context carries a root Dockerfile — what App-Engine-FLEX builds from."""
    return os.path.isfile(os.path.join(workdir, "Dockerfile"))


def app_yaml_service_account(app_yaml_text: str) -> Optional[str]:
    """The `service_account:` a descriptor declares, or None (⇒ it runs as the default @appspot SA — row 19).
    A deliberately narrow top-level-key read rather than a YAML parse: `physical` is stdlib-only, and this is
    used to WARN, never to rewrite the file."""
    return app_yaml_scalar(app_yaml_text, "service_account")


def app_yaml_service_name(app_yaml_text: str) -> Optional[str]:
    """The `service:` a descriptor declares. Absent means App Engine deploys it as `default` — which is why
    the request contract refuses an unnamed service, and why `deploy_appengine_standard` cross-checks.

    Trailing-comment tolerant via `app_yaml_scalar`, and that matters here as much as for `env:`: read blind,
    `service: mnembyte  # the timeline` returns the whole tail, which never equals the requested service, so the
    cross-check below rejects a perfectly correct descriptor. The `env:` version of the same defect failed the
    other way — toward silently deploying the wrong environment — which is why one reader now serves both."""
    return app_yaml_scalar(app_yaml_text, "service")


_DISPATCH_ENTRY_RE = re.compile(
    r"^(?P<indent>\s*)-\s*url:\s*(?P<q>['\"]?)(?P<url>[^'\"#]+?)(?P=q)\s*(?:#.*)?$")
# Matches a top-level `dispatch:` key allowing a trailing comment (`dispatch:  # rules, first match wins`).
# Without this, such a line is invisible to the "does a dispatch block already exist" check below, and a
# SECOND top-level `dispatch:` key gets appended — a last-key-wins YAML load then silently discards every
# rule that was already there, which is exactly the "take another tenant's routing with it" failure this
# function exists to prevent.
_DISPATCH_KEY_RE = re.compile(r"^dispatch:\s*(?:#.*)?$")
# A top-level `dispatch: []` — an explicitly EMPTY flow-style list. It is a dispatch key too: missing it
# appended a second block-style `dispatch:` key after it (a duplicate key, last-wins on load). It is
# rewritten to the block-style `dispatch:` (keeping any trailing comment) and the new entry goes under it.
_DISPATCH_EMPTY_FLOW_RE = re.compile(r"^dispatch:\s*\[\s*\]\s*(?P<comment>#.*)?$")


def merge_dispatch_rule(existing_text: str, *, url: str, service: str) -> str:
    """Add-or-update ONE `url → service` rule in a `dispatch.yaml`, preserving every other byte.

    This is a TEXTUAL merge, not a parse-and-regenerate, and that is the point. `dispatch.yaml` is shared
    mutable state for the whole App Engine app: `mnem-cloud/services/web/dispatch.yaml` exists so mnem.com
    reaches `mnem-web` while every other host falls through to `default` (propertyBook.AI). Regenerating it
    from a parsed model would drop comments, reorder rules (order is SIGNIFICANT — first match wins), and
    quietly discard any key this code does not know about, taking another tenant's routing with it. So:
    find the entry for `url`, rewrite only its `service:` line, and otherwise append.

    Returns the new text. Idempotent — merging a rule that already reads that way returns it unchanged.
    """
    if not url or not service:
        raise AppEngineError("both url and service are required to merge a dispatch rule")
    lines = (existing_text or "").splitlines()
    for i, ln in enumerate(lines):
        flow = _DISPATCH_EMPTY_FLOW_RE.match(ln)
        if flow:
            lines[i] = "dispatch:" + (f"  {flow.group('comment')}" if flow.group("comment") else "")
    if not any(_DISPATCH_KEY_RE.match(ln.strip()) for ln in lines):
        # No dispatch block at all (or an empty file) — create the minimal valid document.
        body = "" if not lines else "\n".join(lines).rstrip("\n") + "\n"
        return f"{body}dispatch:\n  - url: \"{url}\"\n    service: {service}\n"

    out = list(lines)
    for i, line in enumerate(out):
        m = _DISPATCH_ENTRY_RE.match(line)
        if not m or m.group("url").strip() != url:
            continue
        # Found this url's entry — rewrite the `service:` line that belongs to it, and nothing else.
        for j in range(i + 1, len(out)):
            nxt = out[j]
            if _DISPATCH_ENTRY_RE.match(nxt) or (nxt.strip() and not nxt[:1].isspace()):
                break                                    # next entry / next top-level key: no service line
            key, sep, _ = nxt.strip().partition(":")
            if sep and key.strip() == "service":
                indent = nxt[:len(nxt) - len(nxt.lstrip())]
                out[j] = f"{indent}service: {service}"
                return "\n".join(out) + "\n"
        # entry present but carried no service line — insert one under it
        indent = m.group("indent") + "  "
        out.insert(i + 1, f"{indent}service: {service}")
        return "\n".join(out) + "\n"

    # url not present — append a new entry after the LAST existing one, so first-match-wins order is
    # preserved for every rule that was already there. With NO entry yet (a bare `dispatch:` key), it goes
    # directly under that key — never at the end of the file, where it would land under whatever top-level
    # key follows.
    insert_at = next((i + 1 for i, ln in enumerate(out) if _DISPATCH_KEY_RE.match(ln)), len(out))
    entry_indent = "  "
    for i, line in enumerate(out):
        m = _DISPATCH_ENTRY_RE.match(line)
        if m:
            entry_indent = m.group("indent")
            insert_at = i + 1
            while insert_at < len(out) and out[insert_at][:1].isspace() and out[insert_at].strip():
                insert_at += 1
    out[insert_at:insert_at] = [f"{entry_indent}- url: \"{url}\"",
                                f"{entry_indent}  service: {service}"]
    return "\n".join(out) + "\n"


def gcloud_app_describe_json_argv(*, project: Optional[str] = None) -> list:
    """`gcloud app describe --format=json` (pure) — the read that recovers an app's LIVE DISPATCH RULES when
    no `dispatch.yaml` exists anywhere to read them from.

    It is a SEPARATE builder from `gcloud_app_describe_argv` rather than a format flag on it, because the two
    reads answer different questions and one of them must not change. `gcloud_app_describe_argv` is the
    "does an application exist at all" probe: it is judged by `app_exists` on the RC alone, and
    `custodian_toolbox.tools.deploy.ae_app_describe_argv` asserts it byte-for-byte. This one is judged by
    what it PRINTS — `dispatchRules` only appears under a structured format, and `--format=value(id)` prints
    the app id and nothing else, so a bind reading routing out of that answer would see an app with no rules
    and conclude the project has none.

    Non-zero rc, here, is never "there are no rules" — see `dispatch_rules_from_describe`."""
    argv = ["gcloud", "app", "describe", "--format=json", "--quiet"]
    if project:
        argv += ["--project", project]
    return argv


def dispatch_rules_from_describe(describe_json: str) -> list:
    """The dispatch rules an App Engine application is CURRENTLY serving, parsed out of a `gcloud app
    describe --format=json` payload. Returns `[{"domain", "path", "service"}, …]` in the platform's own
    order; an application with no routing at all answers `[]`.

    RAISES rather than answering `[]` when the payload is not a readable application description. The
    distinction is the whole reason this is a function and not a `.get` at the call site: `[]` means the
    PLATFORM said there are no rules, which is complete information a merge may safely build on, while an
    unparseable payload means nothing was learned — and a caller that treated the two alike would render a
    dispatch file carrying one rule and deploy it over a live routing table, which is exactly the
    whole-rule-set replacement every other guard in this module exists to prevent.

    A rule missing its `domain` or `service` raises for the same reason: it cannot be rendered back, so
    dropping it would silently shorten the very set that has to stay complete. `path` defaults to `/*`,
    which is what App Engine reports for a whole-host rule and the only field with a meaningful default."""
    text = (describe_json or "").strip()
    if not text:
        raise AppEngineError(
            "`gcloud app describe --format=json` printed NOTHING, so the application's current dispatch "
            "rules are unknown. That is not the same as an application with no rules: a dispatch deploy "
            "REPLACES the whole rule set, so a file rendered from an empty read would unroute every host "
            "the app serves.")
    try:
        payload = json.loads(text)
    except ValueError as e:
        raise AppEngineError(
            f"could not read `gcloud app describe --format=json` as JSON ({e}), so the application's "
            f"current dispatch rules are unknown — and an unknown rule set may never be rendered into a "
            f"file that REPLACES the live one.") from e
    if not isinstance(payload, dict):
        raise AppEngineError(
            "`gcloud app describe --format=json` did not describe an application (expected a JSON object), "
            "so the current dispatch rules are unknown rather than empty.")

    rules: list = []
    for raw in payload.get("dispatchRules") or []:
        if not isinstance(raw, dict):
            raise AppEngineError(f"a dispatch rule in the app description is not an object: {raw!r}")
        domain = str(raw.get("domain") or "").strip()
        service = str(raw.get("service") or "").strip()
        path = str(raw.get("path") or "").strip() or "/*"
        if not domain or not service:
            raise AppEngineError(
                f"a dispatch rule in the app description names no {'domain' if not domain else 'service'} "
                f"({raw!r}). It cannot be rendered back into a file, and leaving it out would deploy a "
                f"SHORTER rule set than the app is serving — silently unrouting whatever it matched.")
        rules.append({"domain": domain, "path": path, "service": service})
    return rules


def render_dispatch_yaml(rules: list) -> str:
    """Render `rules` (as `dispatch_rules_from_describe` returns them) into `dispatch.yaml` text, IN THE
    ORDER GIVEN. Order is significant — App Engine dispatch is first-match-wins, so re-sorting the rules
    (even alphabetically, even "for stability") reroutes hosts whose patterns overlap, which is a live
    traffic change made by a formatting decision.

    The output is deliberately the same minimal shape `merge_dispatch_rule` writes, so a rendering can be
    handed straight to it and the merge behaves identically whether the text came from a file or from here.
    An empty rule list renders as an empty string: `merge_dispatch_rule` then builds the minimal valid
    document, and writing a bare `dispatch:` key with no entries is not valid App Engine routing anyway."""
    out = []
    for rule in rules or []:
        domain = str(rule.get("domain") or "").strip()
        service = str(rule.get("service") or "").strip()
        path = str(rule.get("path") or "").strip() or "/*"
        if not domain or not service:
            raise AppEngineError(f"a dispatch rule to render names no domain or service: {rule!r}")
        out.append(f"  - url: \"{domain}{path}\"\n    service: {service}\n")
    if not out:
        return ""
    return "dispatch:\n" + "".join(out)


def default_service_exists(services_output: str) -> bool:
    """Whether `default` is among the services `gcloud app services list` reported.

    App Engine cannot deploy a NAMED service into an app that has no `default` yet — a platform constraint,
    not a mnem one. mnem-cloud already solved this with a checked-in minimal health stub
    (`ops/appengine-default/app.yaml`); the fix is to deploy THAT, not to invent a second artifact."""
    return any(line.strip() == "default" for line in (services_output or "").splitlines())


# ---------------------------------------------------------------------------------------------------------
# The orchestration
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class AppEngineDeployResult:
    """What a successful App Engine deploy shipped. `promoted` is False when the caller asked for a
    verify-only run — the version exists and serves its own URL but holds no traffic. `runtime_class` is the
    janitor consequence (`vm` for Flex), carried here so the caller files it on the record without having to
    re-derive it."""
    service: str
    version: str
    project: str
    root: Optional[str]
    url: str
    promoted: bool
    argv: list
    verify_attempts: int
    preflight: Optional[PreflightReport]
    warnings: list
    output: str
    ae_env: str = "standard"
    runtime_class: str = "cloudrun"
    syntax_floor: Optional[SyntaxFloorReport] = None


def deploy_appengine(*, service: str, project: str,
                     checkout: Callable[[str], str],
                     run: Callable[[list], Tuple[int, str]],
                     fetch: Callable[[str], Tuple[int, str]],
                     ae_env: str = "standard",
                     target_root: Optional[str] = None,
                     workdir: Optional[str] = None,
                     verify_paths: Sequence[str] = ("/healthz", "/", "/openapi.json"),
                     verify_attempts: Optional[int] = None,
                     promote: bool = True,
                     secrets: Sequence[str] = (),
                     extra_provided: Sequence[str] = (),
                     extra_args: Sequence[str] = (),
                     version: Optional[str] = None,
                     code_book: Optional[str] = None,
                     probe: Optional[Callable[[Sequence[str]], Tuple[int, str]]] = None,
                     sleep: Optional[Callable[[float], Any]] = None) -> AppEngineDeployResult:
    """Deploy ONE App Engine service — EITHER environment — with row-18 discipline end to end:

        materialize → [preflight, standard only] → `deploy --no-promote` → verify the version's OWN url
        → set-traffic

    Every seam is injected (`checkout`, `run`, `fetch`), so this is fully exercised without gcloud.

    WHAT DIFFERS BY `ae_env`, and why each difference is real rather than cosmetic:

    - **The import preflight runs for `standard` only.** Row 18 exists because Standard cannot install
      path/workspace deps, so a service vendors sibling SOURCES and hand-maintains `requirements.txt`, which
      drifts. Flex builds a **Dockerfile**, so its dependency closure is whatever the image installs — there
      is no vendored-vs-requirements gap to drift, and running the scan anyway would report the image's deps
      as missing and block every good Flex deploy.
    - **Flex requires a root Dockerfile**; Standard must NOT be handed one as its build input.
    - **Flex verifies more patiently.** A Flex version provisions a VM and boots a container, which takes
      minutes rather than seconds; the Standard default would time out a perfectly healthy Flex deploy.
    - **Flex is the `vm` janitor class** — it holds >=1 instance continuously, so it never scales to zero.
      That is returned as `runtime_class` so the caller files the truth on the record rather than guessing.

    Refuses rather than proceeds when: `service` is `default` (that service already carries live traffic in
    every project App Engine provisions — the request contract gates this too, and this is the second wall);
    the build context has no `app.yaml`; the descriptor's `env:` disagrees with `ae_env`; Flex is asked for
    without a Dockerfile; the source does not PARSE at the floor `runtime:` pins, or that floor cannot be
    checked at all (row 46); the preflight finds an unrequired third-party import; the deploy returns
    non-zero or no parseable version; or every verification attempt fails. On a verify failure the version is left
    UNPROMOTED and the error says so — a broken version parked at 0% traffic is a recoverable state, and
    keeping it that way is the whole reason for the split.

    `warnings` collects the non-fatal row-19 finding: which SA the service will actually run as, and the
    exact grant command per secret. Never executed here — those bindings are the operator's (row 19).

    `code_book` (optional) is purely DIAGNOSTIC: the codebook uuid this build context came from, so that
    `app_yaml_path`'s empty-context refusal can name the book whose write side must be fixed. It selects
    nothing and changes no behaviour — a caller that does not know the uuid simply gets a message that
    cannot point at one."""
    if ae_env not in AE_ENVS:
        raise AppEngineError(f"ae_env={ae_env!r} not in {AE_ENVS}")
    if service == "default":
        raise AppEngineError(
            "refusing to deploy the `default` App Engine service — it already carries live traffic in every "
            "project App Engine has provisioned (the tenant index, propertyBook.AI, …). Name a distinct "
            "service; if you truly mean default, that is an explicit operator act, not a deploy default.")
    if not project:
        raise AppEngineError("a GCP project is required (resolved at call time from the tenant config)")
    if workdir is None:
        if target_root is None:
            raise AppEngineError("either an already-materialized workdir or a target_root to check out")
        # Materialize the trusted tree. The kilai import puts files under `/worktrees/main/`, NOT the book
        # root, so the checkout seam is responsible for landing the BRANCH root at the workdir root — the
        # same convention every checkout seam in the deploy path follows.
        workdir = checkout(target_root)

    descriptor = app_yaml_path(workdir, ae_env=ae_env, code_book=code_book)
    with open(descriptor, encoding="utf-8", errors="replace") as fh:
        descriptor_text = fh.read()

    declared_env = app_yaml_env(descriptor_text)
    if declared_env != ae_env:
        raise AppEngineError(
            f"app.yaml declares env {declared_env!r} but this deploy asked for {ae_env!r}. These are not "
            f"interchangeable: Standard scales to zero while Flex holds >=1 VM continuously, and they build "
            f"from different inputs. Deploying one as the other silently changes what it costs and what "
            f"janitor watches it, so the descriptor and the request must agree.")
    if ae_env == "flex" and not has_dockerfile(workdir):
        raise AppEngineError(
            "App-Engine-FLEX builds a container: no Dockerfile at the root of the build context, so there is "
            "nothing to build. (Standard is the environment that ships an app.yaml with vendored deps and "
            "no Dockerfile.)")

    declared = app_yaml_service_name(descriptor_text)
    if declared and declared != service:
        raise AppEngineError(
            f"app.yaml declares service {declared!r} but this deploy targets {service!r} — App Engine "
            f"deploys what the DESCRIPTOR says, so the deploy would land somewhere the request did not "
            f"authorize. Fix the descriptor or the request, do not let them disagree.")
    if not declared:
        raise AppEngineError(
            "app.yaml declares no `service:` — App Engine would deploy this as `default`, taking whatever "
            "already serves there. Name the service explicitly in the descriptor.")

    # Row 46 · does the source PARSE on the interpreter the version will run? Unlike row 18 this is not a
    # Standard-only hazard, but `runtime:` is only authoritative for Standard — Flex's floor lives in its
    # Dockerfile, which this module does not read, and guessing one would block good Flex deploys.
    floor_report = None
    floor = (runtime_python_version(app_yaml_scalar(descriptor_text, "runtime"))
             if ae_env == "standard" else None)
    if floor:
        try:
            floor_report = preflight_syntax_floor(
                workdir, floor, paths=list(iter_python_files(workdir)), probe=probe)
        except SyntaxFloorError as exc:
            # Recorded as this arm's own refusal so the caller's `except AppEngineError` still records
            # NOTHING — an unverifiable floor must not become a half-deployed service.
            raise AppEngineError(str(exc)) from exc
        if not floor_report.ok and floor_report.stricter:
            # ADVISORY, NOT A REFUSAL, and this is the case the checker itself flags. `stricter` means the
            # parse ran on an interpreter OLDER than `runtime:` — so it rejects grammar the target
            # ACCEPTS, and every finding may be an artefact of the checker rather than a defect in the
            # source. Refusing here blocked a legal deploy from a 3.11 host against a `python312`
            # runtime, before gcloud was ever called: exactly the "guard that blocks good deploys gets
            # switched off" outcome `syntax_floor.py` says it avoided, and its own error text already
            # admitted the finding "may be this interpreter rather than the target's".
            #
            # `preflight_syntax_floor` now prefers the floor's own binary when it is installed, so this
            # arm is only reached when it is genuinely absent — a real gap in the check, worth saying out
            # loud and not worth failing a deploy over.
            print(f"[deploy_appengine] syntax-floor check INCONCLUSIVE: {floor_report.summary()}. The "
                  f"parse ran on an older interpreter than `runtime:` pins, so these may be valid on the "
                  f"target. Install python{floor[0]}.{floor[1]} for an exact answer.", file=sys.stderr)
        elif not floor_report.ok:
            raise AppEngineError(
                f"{floor_report.summary()}. This is mnem-gcp-deploy §7 row 46: the author's interpreter is "
                f"newer than the one `runtime:` pins, so source that is valid where it was written is a hard "
                f"SyntaxError where it runs — the module is unimportable and the version 502s at boot. Fix "
                f"the syntax, or raise `runtime:` if the newer grammar is what you meant.")

    # Row 18 is a STANDARD-only hazard — see the note in this function's docstring on why running it for
    # Flex would block good deploys rather than catch anything.
    report = None
    if ae_env == "standard":
        report = preflight_imports(workdir, extra_provided=extra_provided)
        if not report.ok:
            raise AppEngineError(
                f"{report.summary()}. This is mnem-gcp-deploy §7 row 18: App Engine Standard cannot install "
                f"path deps, so vendored sources ship with a hand-maintained requirements.txt that drifts — "
                f"the service would boot-crash with ModuleNotFoundError. Add the missing distributions.")

    warnings = list(_run_as_sa_warnings(project, descriptor_text, secrets))

    argv = gcloud_app_deploy_argv(app_yaml=descriptor, project=project, version=version,
                                  promote=False, extra=extra_args)
    rc, output = run(argv)
    if rc != 0:
        raise AppEngineError(f"`gcloud app deploy` for {service} failed (rc={rc}): {(output or '')[-800:]}")

    deployed = version or deployed_version(output)
    if not deployed:
        raise AppEngineError(
            f"`gcloud app deploy` for {service} reported success but no version id could be read from its "
            f"output, so the new version cannot be addressed to verify it — refusing to promote blind. "
            f"Output tail: {(output or '')[-400:]}")

    url = version_url(project=project, service=service, version=deployed)
    # The BACKOFF schedule is keyed on `ae_env`, not on the attempt count, so an explicit `verify_attempts`
    # override still gets its environment's spacing — a caller trimming Flex to 3 attempts wants 3 patient
    # rounds, not 3 immediate ones.
    budget = _verify_attempts_for(ae_env, verify_attempts)
    attempts, verified = _verify_version(url, verify_paths, budget, fetch,
                                         delays=verify_backoff_delays(ae_env, budget), sleep=sleep)
    if not verified:
        raise AppEngineError(
            f"version {deployed} of {service} deployed but FAILED verification after {attempts} attempt(s) "
            f"at {url} ({', '.join(verify_paths)}). It is parked at 0% traffic and was NOT promoted — the "
            f"live service is untouched. Inspect the version's logs, then promote with: "
            f"{' '.join(gcloud_set_traffic_argv(service=service, version=deployed, project=project))}")

    promoted = False
    if promote:
        prc, pout = run(gcloud_set_traffic_argv(service=service, version=deployed, project=project))
        if prc != 0:
            raise AppEngineError(
                f"version {deployed} of {service} verified but `set-traffic` failed (rc={prc}): "
                f"{(pout or '')[-400:]}. The version is good and parked at 0% — retry the promotion alone.")
        output = f"{output}\n{pout}"
        promoted = True

    return AppEngineDeployResult(service=service, version=deployed, project=project, root=target_root,
                                 url=url, promoted=promoted, argv=argv, verify_attempts=attempts,
                                 preflight=report, warnings=warnings, output=output, ae_env=ae_env,
                                 runtime_class=runtime_class_for("app_engine", ae_env),
                                 syntax_floor=floor_report)


def deploy_appengine_standard(**kwargs) -> AppEngineDeployResult:
    """`deploy_appengine` pinned to `standard` — the row-18 arm (app.yaml + vendored deps, scales to zero)."""
    kwargs.pop("ae_env", None)
    return deploy_appengine(ae_env="standard", **kwargs)


def deploy_appengine_flex(**kwargs) -> AppEngineDeployResult:
    """`deploy_appengine` pinned to `flex` — the Dockerfile arm.

    Flex reuses the ENTIRE row-18 promotion discipline (deploy --no-promote → verify the version's own URL →
    set-traffic) and the row-19 SA reporting, because neither is Standard-specific: both are about not
    promoting code that cannot boot, and about which identity the running service actually has. What Flex
    does NOT get is the import preflight, which guards a Standard-only packaging hazard.

    Remember what Flex costs: it holds >=1 VM continuously, so it is `runtime_class="vm"` and never scales to
    zero. That is the reason an App-Engine deploy is non-delegable at all (physical.policy)."""
    kwargs.pop("ae_env", None)
    return deploy_appengine(ae_env="flex", **kwargs)


# Flex provisions a VM and boots a container, so first-response latency is minutes, not seconds. Verifying it
# with Standard's patience would time out healthy deploys — the failure mode being avoided is "good version
# rejected", which then tempts an operator to promote without verifying at all.
_VERIFY_ATTEMPTS = {"standard": 5, "flex": 20}

# (first delay, cap) in SECONDS, doubling between rounds. Without these the retry counts above bought nothing:
# 5 vs 20 IMMEDIATE retries both complete in whatever a few HTTP round-trips cost, so Flex's "extra patience
# for a VM boot measured in minutes" covered no more wall-clock than Standard's (#437 review). The retry count
# was never the resource being budgeted — TIME was. Exponential rather than flat so a service that comes up in
# 2s is not made to wait a fixed Flex-sized budget: `verify_backoff_delays` only ever elapses in full when
# every attempt fails, and a success returns immediately.
_VERIFY_BACKOFF = {"standard": (1.0, 8.0), "flex": (5.0, 30.0)}


def verify_backoff_delays(ae_env: str, attempts: int) -> list:
    """The sleep schedule BETWEEN verification rounds — `attempts - 1` delays (nothing is slept after the last
    round, which would only delay the failure). Pure, so the wall-clock budget each environment actually gets is
    assertable without a clock: `sum(verify_backoff_delays("flex", 20))` is minutes and
    `sum(verify_backoff_delays("standard", 5))` is seconds, which is the property the counts alone did not
    deliver."""
    first, cap = _VERIFY_BACKOFF.get(ae_env, _VERIFY_BACKOFF["standard"])
    delays, delay = [], first
    for _ in range(max(0, int(attempts) - 1)):
        delays.append(delay)
        delay = min(delay * 2.0, cap)
    return delays


def _verify_attempts_for(ae_env: str, override: Optional[int]) -> int:
    if override is not None:
        return override
    return _VERIFY_ATTEMPTS.get(ae_env, 5)


def _run_as_sa_warnings(project: str, descriptor_text: str, secrets: Sequence[str]) -> Iterable[str]:
    """Row 19, stated before the deploy rather than diagnosed after a boot 403."""
    declared_sa = app_yaml_service_account(descriptor_text)
    run_as = declared_sa or appspot_default_sa(project)
    if declared_sa:
        yield (f"app.yaml sets service_account: {declared_sa} — the DEPLOYER principal needs "
               f"iam.serviceAccounts.actAs on it, and that SA needs this service's other roles "
               f"(datastore/bigquery/…), not just secret access (mnem-gcp-deploy §7 row 19)")
    else:
        yield (f"app.yaml sets no service_account:, so this service runs as {run_as} — a secret granted to a "
               f"dedicated SA is INVISIBLE to it and the service will 403 at boot (row 19)")
    for secret in secrets:
        cmd = " ".join(secret_accessor_grant_argv(project=project, secret=secret, member_sa=run_as))
        yield f"verify {run_as} can read secret {secret!r}; if not, the operator runs: {cmd}"


def _verify_version(url: str, paths: Sequence[str], attempts: int,
                    fetch: Callable[[str], Tuple[int, str]],
                    delays: Sequence[float] = (), sleep: Optional[Callable[[float], Any]] = None
                    ) -> Tuple[int, bool]:
    """Hit the version's own URL until something answers 2xx/3xx. Retries WITH BACKOFF because a cold start
    legitimately fails the first probe (row 18) — treating that as a broken deploy would reject good versions,
    and retrying with no delay at all only re-asks a question the service has not had time to answer.

    `sleep` is a seam so the schedule is exercised without a clock (default `time.sleep`); `delays[i]` is slept
    after round `i`, and a short schedule simply stops delaying rather than erroring."""
    if sleep is None:                                    # pragma: no cover — the real clock
        import time
        sleep = time.sleep
    tried, waited = 0, 0.0
    rounds = max(1, attempts)
    for i in range(rounds):
        tried += 1
        for path in paths:
            try:
                status, _body = fetch(url.rstrip("/") + path)
            except Exception:                            # a connection error IS a cold start, most often
                continue
            if 200 <= int(status) < 400:
                return tried, True
        # No sleep after the LAST round — it would only postpone the failure the caller already has.
        if i < rounds - 1 and i < len(delays):
            waited += float(delays[i])
            sleep(float(delays[i]))
    return tried, False


# ---------------------------------------------------------------------------------------------------------
# Expose — map a host onto a service. A genuinely DIFFERENT mechanism from Cloud Run's proxied CNAME.
# ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class AppEngineExposeResult:
    """What exposing `host` on an App Engine `service` did.

    `dns_record_id` is the DNS-ONLY Cloudflare CNAME id (host → ghs.googlehosted.com) — never proxied,
    because App Engine routes by Host header and a proxied CNAME 404s. `mapping_created` is False on a
    re-expose where the domain mapping already existed (idempotent). `dispatch_updated` is False when the
    service is `default` (the fall-through needs no rule) or the rule was already present. `warnings` carries
    the operator prerequisites (domain verification, managed-cert propagation) the way the deploy arm carries
    its row-19 grant report — surfaced through the result, never swallowed, because the audit log this
    returns into is the only place the operator sees them."""
    host: str
    service: str
    project: str
    dns_record_id: Optional[str]
    mapping_kind: str
    mapping_created: bool
    dispatch_updated: bool
    argvs: list
    warnings: list
    outputs: list


def expose_appengine(*, host: str, service: str, project: str,
                     run: Callable[[list], Tuple[int, str]],
                     dns_cname: Callable[[str, str], Any],
                     read_dispatch: Optional[Callable[[], str]] = None,
                     write_dispatch: Optional[Callable[[str], Any]] = None,
                     dispatch_deploy_path: str = "dispatch.yaml") -> AppEngineExposeResult:
    """Expose `host` on an App Engine `service` — the App Engine analogue of Cloud Run's proxied-CNAME expose,
    and a genuinely DIFFERENT mechanism (docs/app-engine-deploy-support-design.md §"expose_service on App
    Engine"):

        probe `default` exists → domain-mapping create (idempotent) → DNS-only CNAME to ghs.googlehosted.com
        → [service != default] merge the host→service rule into dispatch.yaml and deploy it

    Every infra seam is injected — `run` (gcloud, `(argv) -> (rc, output)`), `dns_cname` (the DNS act,
    `(name, target) -> record_id`), and `read_dispatch`/`write_dispatch` (the version-controlled routing
    file) — so the whole path runs under a unit test with no gcloud, no network and no code book, exactly
    like the deploy arm above.

    THREE platform facts drive the shape, each recorded in the design and each a real difference from Cloud
    Run rather than a cosmetic one:

    - **The DNS is DNS-ONLY, not proxied.** App Engine routes by Host header; a proxied CNAME 404s (the same
      lesson `skills/mnem-domains/SKILL.md` records for host-routed backends). `dns_cname` must create an
      UNPROXIED CNAME — the toolbox wires `cloudflare.create_cname(host, GHS_HOST, proxied=False,
      replace=True)`. `replace` is the toolbox's to state, not this module's: the seam here is just
      `(name, target) -> record_id`, and whether the incumbent record is deleted first is a fact about the
      client on the other side of it. (`CloudflareZone.create_cname` is a bare POST unless told otherwise;
      it is not an upsert, whatever the comment below used to imply.)
    - **`dispatch.yaml` is shared mutable state for the whole app**, so it is read-MERGE-written textually
      (`merge_dispatch_rule` preserves every other tenant's rule byte-for-byte) and never regenerated.
      Skipped for `default`, which is the fall-through every unmatched host already reaches — it needs no
      rule, and adding one for it would be dead weight at best.
    - **`default` must already exist** before any named service is reachable at all (a platform constraint,
      not a mnem one). If it is absent this RAISES with the checked-in stub to deploy, rather than silently
      standing up a `default` service as a side effect of an expose — `default` carries other tenants'
      traffic, so bringing it into being is its own deliberate act, never a by-product.

    Domain VERIFICATION (proving the project owns the apex) is a one-time operator prerequisite that
    `domain-mappings create` cannot perform itself; when it is missing the create fails, and this raises with
    the exact remedy rather than guessing."""
    if not host:
        raise AppEngineError("a host is required to expose an App Engine service")
    if not service:
        raise AppEngineError("a service name is required to expose an App Engine service")
    if not project:
        raise AppEngineError("a GCP project is required (App Engine domain mappings are per-project)")

    argvs: list = []
    outputs: list = []
    warnings: list = []
    is_default = service.strip().lower() == "default"

    # 1 — `default` must exist first (platform constraint). Refuse rather than auto-provision it: standing up
    # `default` is its own deploy act, and it is the one service most likely to be carrying another tenant.
    probe = gcloud_list_services_argv(project=project)
    argvs.append(probe)
    rc, services_out = run(probe)
    outputs.append(services_out)
    if rc != 0:
        raise AppEngineError(
            f"could not list App Engine services in {project} (rc={rc}): {(services_out or '')[-400:]}")
    if not default_service_exists(services_out):
        raise AppEngineError(
            f"App Engine app in {project} has no `default` service, and App Engine cannot reach a named "
            f"service without one (a platform constraint). Deploy the checked-in health stub FIRST: `gcloud "
            f"app deploy ops/appengine-default/app.yaml --project {project} --quiet`, then re-run this "
            f"expose. This is deliberately NOT automatic — standing up `default` is its own deploy act.")

    # 2 — the domain mapping, idempotent. Verification is an operator prerequisite `create` cannot do itself.
    list_argv = gcloud_domain_mappings_list_argv(project=project)
    argvs.append(list_argv)
    rc, mappings_out = run(list_argv)
    outputs.append(mappings_out)
    if rc != 0:
        raise AppEngineError(
            f"could not list App Engine domain mappings in {project} (rc={rc}): {(mappings_out or '')[-400:]}")
    # 3 — the DNS-only CNAME (never proxied — App Engine routes by Host header) is created TOGETHER with the
    # mapping and only when the mapping is new. A pre-existing mapping — which was set up with its CNAME —
    # leaves DNS untouched and SAYS SO, rather than deleting and recreating a live record on every re-run
    # of an otherwise idempotent expose. (The toolbox's `dns_cname` seam is a REPLACE, so the write that
    # does fire cannot accrete a duplicate; the reason to skip is that a correct record should not be torn
    # down and rebuilt, not that a second one would pile up.)
    mapping_created = False
    dns_record_id: Optional[str] = None
    if domain_mapping_exists(mappings_out, host):
        warnings.append(
            f"domain mapping for {host!r} already existed in {project} — reused, not recreated. This expose "
            f"did NOT re-create the DNS-only CNAME ({host} → {GHS_HOST}) that was set up with it; confirm "
            f"that record is still present if routing does not resolve.")
    else:
        create_argv = gcloud_domain_mapping_create_argv(domain=host, project=project)
        argvs.append(create_argv)
        rc, create_out = run(create_argv)
        outputs.append(create_out)
        if rc != 0:
            raise AppEngineError(
                f"`gcloud app domain-mappings create {host}` failed (rc={rc}): {(create_out or '')[-400:]}. "
                f"The usual cause is that {host!r}'s apex is not VERIFIED in {project} — App Engine refuses a "
                f"mapping to a domain the project has not proven it owns. Verify it once (Search Console / "
                f"`gcloud domains verify <apex>`), then re-run this expose.")
        mapping_created = True
        dns_record_id = dns_cname(host, GHS_HOST)

    # 4 — dispatch.yaml, MERGED not regenerated, and only for a NAMED service (default is the fall-through).
    dispatch_updated = False
    if not is_default:
        if read_dispatch is None or write_dispatch is None:
            raise AppEngineError(
                f"exposing the named service {service!r} needs a dispatch.yaml rule ({host}/* → {service}), "
                f"so read_dispatch/write_dispatch seams are required — `default` is the only service "
                f"reachable without a dispatch rule, and this is not it.")
        existing = read_dispatch() or ""
        merged = merge_dispatch_rule(existing, url=f"{host}/*", service=service)
        if merged != existing:
            write_dispatch(merged)
            deploy_argv = gcloud_dispatch_deploy_argv(dispatch_yaml=dispatch_deploy_path, project=project)
            argvs.append(deploy_argv)
            rc, deploy_out = run(deploy_argv)
            outputs.append(deploy_out)
            if rc != 0:
                raise AppEngineError(
                    f"dispatch.yaml merged for {host}/* → {service} but `gcloud app deploy "
                    f"{dispatch_deploy_path}` failed (rc={rc}): {(deploy_out or '')[-400:]}. The merged rule is "
                    f"written to disk but the routing is NOT live until this deploy succeeds. Re-running this "
                    f"expose will NOT retry it — the rule is already in the file, so the merge is a no-op and "
                    f"the deploy is skipped. Fix the cause and deploy the dispatch file DIRECTLY: `gcloud app "
                    f"deploy {dispatch_deploy_path} --project {project}`.")
            dispatch_updated = True
        else:
            warnings.append(f"dispatch.yaml already routed {host}/* to {service!r} — left unchanged")

    warnings.append(
        f"App Engine serves {host!r} over a MANAGED TLS cert it provisions once DNS resolves to {GHS_HOST}; "
        f"allow a few minutes after the CNAME lands before the certificate is ready.")

    return AppEngineExposeResult(
        host=host, service=service, project=project, dns_record_id=dns_record_id,
        mapping_kind="appengine_domain_mapping", mapping_created=mapping_created,
        dispatch_updated=dispatch_updated, argvs=argvs, warnings=warnings, outputs=outputs)


# ---------------------------------------------------------------------------------------------------------
# Live wiring (attended, against real GCP — never in unit tests, which inject fakes)
# ---------------------------------------------------------------------------------------------------------

def urlopen_fetch(url: str, *, timeout: float = 20.0) -> Tuple[int, str]:  # pragma: no cover — real network
    """The production `fetch` seam: `(status, body)`, with an HTTP error status returned rather than raised
    (a 500 from a booting version is data for the verify loop, not an exception)."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:      # noqa: S310 — https app engine URL
            return resp.status, resp.read(2048).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""

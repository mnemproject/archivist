#!/usr/bin/env python3
"""Make a local checkout use its CODEBOOK as `origin` (B2 of the codebooks-as-origin plan).

    # once per machine and checkout — renames origin→github, adds the codebook as origin, installs the helper
    ops/codebook-remote.py wire ~/Projects/mnem-reading-room --remote mnem::mnembyte/ch32 --book <uuid>

    ops/codebook-remote.py status ~/Projects/mnem-reading-room            # origin vs github, ref by ref
    ops/codebook-remote.py import ~/Projects/mnem-reading-room --dry-run  # what the first push carries
    ops/codebook-remote.py import ~/Projects/mnem-reading-room            # push main + tags (+ named branches)
    ops/codebook-remote.py freeze-github ~/Projects/mnem-reading-room     # the cutover: GitHub fetch-only
    ops/codebook-remote.py unwire ~/Projects/mnem-reading-room            # back to exactly how it was

WIRE changes remotes only, never a branch or the working tree, and records what it changed in
`<git-common-dir>/mnem-wire.json`, so UNWIRE puts it back exactly:
  - `origin` (GitHub) is renamed `github`; git retargets every branch that tracked it, so every session's
    push and pull keep going to GitHub exactly as before. Nothing is refused yet;
  - the codebook becomes `origin` (`mnem::<deployment>/ch<N>`), with `remote.origin.mnembook` and, when given,
    `mnemidentity` / `mnemnorelay`;
  - a `git-remote-mnem` shim goes to `--helper-dir` (default ~/.local/bin), running THIS archivist checkout's
    helper with `--python` (it must import substrateinterface). It refuses to run from a linked worktree,
    which may disappear, and to replace a shim it did not write.

FREEZE-GITHUB is the cutover: GitHub becomes fetch-only (only the nightly mirror pushes there, by URL) and
`main` tracks the codebook.

IMPORT pushes what GITHUB holds (never local refs, which may carry unpushed work or another session's tags):
`main`, every tag, and any `--branch` named. Each push anchors, so it runs only when asked. `--dry-run`
measures the history it would carry, against the plan's 1 GiB line, and writes no ref.

SEVERAL CODEBOOKS, ONE CHECKOUT (kilai build plan K3). `wire --name <remote>` adds a codebook under that name
and leaves GitHub's `origin` alone: no rename, no branch's upstream changed. What it added is recorded under
`remotes.<name>` in the same `mnem-wire.json`, so `unwire --name <remote>` takes exactly that away and every
other remote (codebook or not) stays as it is:

    ops/codebook-remote.py wire <checkout> --name kilai-acme --remote mnem::acme/kilai/widgets/widgets-core
    ops/codebook-remote.py wire <checkout> --name kilai-tenant-a --remote mnem::tenant-a/ch41 --book <uuid>
    ops/codebook-remote.py import <checkout> --remote kilai-acme            # GitHub's main + tags, same SHAs
    ops/codebook-remote.py status <checkout> --remote kilai-acme
    ops/codebook-remote.py unwire <checkout> --name kilai-acme

`import`, `status`, `freeze-github`, `repair-bundles` and `unwire` take `--remote <name>` (default `origin`;
`unwire` also takes it as `--name`). For a named remote, GitHub is `origin` (or `github` when origin itself is
wired to a codebook).

THE NAME FORM, `mnem::<deployment>/<namespace path>/<repo>`, is resolved ONCE, here, to a channel and a book:
  - `--channel N --book <uuid>` are used as given (and checked against the chain's genesis when it can be read);
  - otherwise the namespace tree is walked: a top-level namespace from the trees this checkout applied
    (`ops/namespace-trees/<deployment>.applied.jsonl`), each segment by name in its parent namespace book's
    `/children`, the repo by name in the last one's, and the chain's parent pointers must agree. When that
    cannot be done with what this operator holds, wire refuses and says to pass `--channel/--book`.
The result is kept as `remote.<r>.mnemchannel` + `remote.<r>.mnembook`; the URL keeps the name, and
`remote.<r>.mnemresolved` records it, so the helper refuses once `git remote set-url` points it elsewhere.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile

_OPS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_OPS)
sys.path.insert(0, os.path.join(_ROOT, "services", "content"))

NO_PUSH = "no-push://the-codebook-is-origin"      # git refuses it: "Unable to find remote helper for 'no-push'"
GIB = 1 << 30
STATE = "mnem-wire.json"                           # in the repo's common git dir: what wire changed, for unwire
SHIM_MARK = "# written by codebook-remote.py"


def git(repo: str, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SystemExit(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def remotes(repo: str) -> dict:
    out = {}
    for name in git(repo, "remote").split():
        out[name] = {"fetch": git(repo, "remote", "get-url", name),
                     "push": git(repo, "remote", "get-url", "--push", name)}
    return out


def pushurls(repo: str, remote: str) -> list:
    return git(repo, "config", "--get-all", f"remote.{remote}.pushurl", check=False).splitlines()


def state_path(repo: str) -> str:
    common = git(repo, "rev-parse", "--git-common-dir")
    return os.path.join(common if os.path.isabs(common) else os.path.join(repo, common), STATE)


def load_state(repo: str) -> "dict | None":
    try:
        with open(state_path(repo)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(repo: str, st: dict) -> None:
    path = state_path(repo)
    with open(path + ".tmp", "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def origin_wired(st) -> bool:
    """Is `origin` itself wired to a codebook (origin renamed `github`)? The state may hold named remotes only."""
    return bool(st) and "origin_url" in st


def named(st, name: str) -> "dict | None":
    return ((st or {}).get("remotes") or {}).get(name)


def github_of(st, name: str) -> str:
    """The remote that is GitHub, seen from codebook remote `name`."""
    if name == "origin":
        return "github"
    return "github" if origin_wired(st) else "origin"


def store_state(repo: str, st: dict) -> None:
    """Save the state, or remove the file when nothing is wired any more."""
    if not st.get("remotes"):
        st.pop("remotes", None)
    if st:
        save_state(repo, st)
    elif os.path.exists(state_path(repo)):
        os.remove(state_path(repo))


def is_linked_worktree(path: str) -> bool:
    return os.path.realpath(git(path, "rev-parse", "--path-format=absolute", "--git-dir")) != \
        os.path.realpath(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def install_helper(helper_dir: str, python: str, *, force: bool = False) -> str:
    os.makedirs(helper_dir, exist_ok=True)
    path = os.path.join(helper_dir, "git-remote-mnem")
    if os.path.lexists(path):
        mine = False
        if os.path.isfile(path) and not os.path.islink(path):
            with open(path) as f:
                mine = SHIM_MARK in f.read()
        if not mine and not force:
            raise SystemExit(f"{path} exists and was not written by codebook-remote.py; pass --force-helper "
                             f"to replace it")
    body = (f"#!/bin/sh\n{SHIM_MARK} ({os.path.join(_OPS, 'codebook-remote.py')})\n"
            f"exec {shlex.quote(python)} {shlex.quote(os.path.join(_OPS, 'git-remote-mnem'))} \"$@\"\n")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(body)
    os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    return path


def on_path(d: str) -> bool:
    d = os.path.realpath(os.path.expanduser(d))
    return any(os.path.realpath(os.path.expanduser(p)) == d for p in os.environ.get("PATH", "").split(os.pathsep) if p)


def cmd_wire(a) -> int:
    """Remotes only. With the default `--name origin`: `origin` (GitHub) is renamed `github` — git retargets
    every branch that tracked it, so every session's push/pull keeps going to GitHub exactly as before — and
    the codebook is added as `origin`. Nothing is refused yet: freezing GitHub pushes is `freeze-github`, the
    cutover step. With any other `--name`, the codebook is ADDED under that name and nothing else moves."""
    repo = a.path
    git(repo, "rev-parse", "--git-dir")
    if not a.remote.startswith("mnem::"):
        raise SystemExit(f"--remote must be mnem::<deployment>/ch<N> (or mnem::dir:<path>), not {a.remote!r}")
    name = a.name
    if name == "github":
        raise SystemExit("`github` is the name wire gives GitHub; pick another --name (nothing was changed)")
    addr = None
    if not a.remote.startswith("mnem::dir:"):
        from content.git_remote import RemoteError, parse_address  # noqa: PLC0415
        try:
            addr = parse_address(a.remote)
        except RemoteError as e:
            raise SystemExit(f"{e} (nothing was changed)") from None
    if a.channel is not None and (addr is None or not addr.is_name_form):
        raise SystemExit("--channel is for the name form (mnem::<deployment>/<namespace path>/<repo>); the "
                         "channel form already names its channel (nothing was changed)")
    if not a.no_helper:        # every refusal comes BEFORE anything is changed
        if is_linked_worktree(_ROOT) and not a.allow_worktree_helper:
            raise SystemExit(f"the helper would run from {_ROOT}, a linked worktree that may disappear; run "
                             f"wire from the archivist's main checkout (or pass --allow-worktree-helper)")
        shim = os.path.join(os.path.expanduser(a.helper_dir), "git-remote-mnem")
        if os.path.lexists(shim) and not a.force_helper and not (
                os.path.isfile(shim) and not os.path.islink(shim) and SHIM_MARK in open(shim).read()):
            raise SystemExit(f"{shim} exists and was not written by codebook-remote.py; pass --force-helper "
                             f"to replace it (nothing was changed)")
    try:                       # a bad cache path or cap is refused here, before anything is wired
        from content.git_remote import RemoteError, cache_settings  # noqa: PLC0415
        cache_settings(lambda key: {"mnemcache": getattr(a, "cache", None) or "",
                                    "mnemcachemax": getattr(a, "cache_max", None) or ""}.get(key, ""), {})
    except RemoteError as e:
        raise SystemExit(f"{e} (nothing was changed)") from None
    endpoints = room_endpoints(a.room, a.remote) if a.room else {}
    book, channel = a.book, None
    if addr is not None and addr.is_name_form:      # resolved ONCE, here: the helper reads what this stores
        channel, book = resolve_for_wire(a, addr, endpoints)
    rs = remotes(repo)
    st = load_state(repo) or {}
    if name == "origin":
        _wire_origin_remotes(repo, a, rs, st)
    else:
        _wire_named_remote(repo, a, rs, st, name)
    set_keys = []
    if book:
        git(repo, "config", f"remote.{name}.mnembook", book)
        set_keys.append("mnembook")
    if channel is not None:
        git(repo, "config", f"remote.{name}.mnemchannel", str(channel))
        git(repo, "config", f"remote.{name}.mnemresolved", a.remote)   # the helper refuses once the URL moves
        set_keys += ["mnemchannel", "mnemresolved"]
        print(f"{name}: {a.remote} is ch{channel}, book {book}")
    for key, val in (("mnemidentity", a.identity), ("mnemnorelay", "true" if a.no_relay else None),
                     ("mnemcache", getattr(a, "cache", None)), ("mnemcachemax", getattr(a, "cache_max", None))):
        if val:
            git(repo, "config", f"remote.{name}.{key}", val)
            set_keys.append(key)
    for key, val in endpoints.items():
        git(repo, "config", f"remote.{name}.{key}", val)
        set_keys.append(key)
        print(f"remote.{name}.{key} = {val}")
    if name != "origin":       # what wire set, beside the remote it added (removing the remote removes them)
        st = load_state(repo) or {}
        ent = named(st, name)
        ent["config"] = sorted(set(ent.get("config", [])) | set(set_keys))
        save_state(repo, st)
    if not a.remote.startswith("mnem::dir:") and not git(repo, "config", "--get", f"remote.{name}.mnembook",
                                                          check=False):
        print(f"warning: no --book given; set it: git config remote.{name}.mnembook <book-uuid>", file=sys.stderr)
    if not a.no_helper:
        probe = subprocess.run([a.python, "-c", "import substrateinterface, blake3"], capture_output=True)
        if probe.returncode != 0:
            print(f"warning: {a.python} cannot import substrateinterface/blake3; codebook remotes will fail "
                  f"(mnem::dir: still works). Pass --python <the archivist venv's python>", file=sys.stderr)
        path = install_helper(os.path.expanduser(a.helper_dir), a.python, force=a.force_helper)
        print(f"helper: {path}")
        if not on_path(a.helper_dir):
            print(f"warning: {a.helper_dir} is not on PATH; add it so git can find git-remote-mnem",
                  file=sys.stderr)
    return 0


def _wire_origin_remotes(repo: str, a, rs: dict, st: dict) -> None:
    """The default: GitHub's origin becomes `github`, the codebook becomes `origin` (unchanged since B2)."""
    if rs.get("origin", {}).get("fetch") == a.remote and origin_wired(st):
        print(f"origin is already {a.remote}")
        return
    if origin_wired(st):
        raise SystemExit(f"{state_path(repo)} exists but origin is not {a.remote}: unwire first")
    if any(r.get("frozen") for r in (st.get("remotes") or {}).values()):
        raise SystemExit("a named codebook remote froze GitHub's origin; unwire it first (nothing was changed)")
    if "github" in rs:
        raise SystemExit("a remote named `github` already exists; wire renames origin to github, so remove "
                         "or rename that one by hand first (nothing was changed)")
    if "origin" not in rs:
        raise SystemExit("no `origin` remote to move aside (nothing was changed)")
    if rs["origin"]["fetch"].startswith("mnem::"):
        raise SystemExit("origin is already a codebook remote, with no wire state (nothing was changed)")
    st.update({"origin_url": rs["origin"]["fetch"], "origin_pushurls": pushurls(repo, "origin"),
               "frozen": False})
    save_state(repo, st)                             # first, so a failure below can be unwired
    git(repo, "remote", "rename", "origin", "github")
    git(repo, "remote", "add", "origin", a.remote)
    print(f"github = {st['origin_url']} (was origin; branches that tracked it now track github)")
    print(f"origin = {a.remote}")


def _wire_named_remote(repo: str, a, rs: dict, st: dict, name: str) -> None:
    """Add the codebook as `name`. No rename, no upstream: GitHub's origin and every branch stay as they are."""
    ent = named(st, name)
    if name in rs:
        if ent and rs[name]["fetch"] == a.remote:
            print(f"{name} is already {a.remote}")
            return
        if ent:
            raise SystemExit(f"{name} is wired to {rs[name]['fetch']}, not {a.remote}: unwire --name {name} "
                             f"first (nothing was changed)")
        raise SystemExit(f"a remote named `{name}` already exists and wire did not add it; pick another --name "
                         f"(nothing was changed)")
    if ent:
        raise SystemExit(f"{state_path(repo)} records {name} but git has no such remote: unwire --name {name} "
                         f"first (nothing was changed)")
    st.setdefault("remotes", {})[name] = {"url": a.remote, "added": True, "frozen": False, "config": []}
    save_state(repo, st)                             # first, so a failure below can be unwired
    git(repo, "remote", "add", name, a.remote)
    print(f"{name} = {a.remote} (added; origin and every branch's upstream unchanged)")


# ---- resolving the name form, once, at wire time ----

def applied_namespaces(deployment: str, root: str = _ROOT) -> dict:
    """path -> (channel, book uuid) of every namespace this checkout's applied trees created or adopted
    (`ops/namespace-trees/<deployment>.applied.jsonl`). Public coordinates, no key. Empty when there is none."""
    out: dict = {}
    path = os.path.join(root, "ops", "namespace-trees", f"{deployment}.applied.jsonl")
    try:
        f = open(path)
    except FileNotFoundError:
        return out
    with f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            res = rec.get("result") or {}
            if res.get("tool") in ("create_namespace", "adopt_namespace") and res.get("status") == "done" \
                    and res.get("path") and res.get("channel_id") is not None:
                out[res["path"]] = (int(res["channel_id"]), res.get("book_uuid"))
    return out


def open_chain(deployment: str, identity, cfg: dict):  # pragma: no cover — live wiring (vault + chain)
    """The read surface name resolution needs, as this operator: `.client` (the chain's namespace reads),
    `.genesis()`, and `.children_of(channel, book)` (a namespace book's `/children`, or None when this
    operator cannot read it). Signs nothing."""
    from importlib.machinery import SourceFileLoader
    helper = SourceFileLoader("git_remote_mnem", os.path.join(_OPS, "git-remote-mnem")).load_module()
    out, sys.stdout = sys.stdout, sys.stderr
    try:
        signer = helper.bind_operator(deployment, identity, lambda key: cfg.get(key, ""))
    finally:
        sys.stdout = out
    return _LiveChain(signer)


class _LiveChain:  # pragma: no cover — live wiring (vault + chain)
    def __init__(self, signer):
        rpc = os.environ.get("MNEM_RPC")
        if not rpc:
            raise SystemExit("reading the namespace tree needs a node: the vault gives no MNEM_RPC (the relay does "
                             "not serve namespace reads)")
        from substrateinterface import SubstrateInterface
        from mnem_core.mnembook.client import MnembookClient
        self.client = MnembookClient(SubstrateInterface(url=rpc))
        self._signer = signer
        self._dir = tempfile.mkdtemp(prefix="mnem-wire-")

    def genesis(self):
        return self.client.genesis_hash()

    def children_of(self, channel: int, book: str):
        sys.path[:0] = [os.path.join(_ROOT, "services", s) for s in ("physical", "bootstrap", "mnembook")]  # ship-closure: optional (the three shipped services in the literal tuple on this line)
        out, sys.stdout = sys.stdout, sys.stderr
        try:
            from bootstrap.kilai import build_stacks
            from physical.namespace_book import list_children
            origin, _local, _key, _kp = build_stacks(os.path.join(self._dir, f"ch{channel}"), book, channel,
                                                     signer=self._signer)
            return list_children(origin.open_book(book, channel))
        except Exception as e:  # noqa: BLE001 — cannot read is an answer here; the resolver refuses on it
            print(f"cannot read the namespace book of ch{channel}: {e}", file=sys.stderr)
            return None
        finally:
            sys.stdout = out


BY_HAND = "pass --channel <N> --book <uuid> to wire it by hand"


class _scoped_environ:
    """Binding the operator (`bind_operator`) puts the archive's env in `os.environ` (MNEM_RELAY_TOKEN,
    MNEM_KEYRING_PATH, …) for the stacks that read it. In the wire process that must not outlive the reads:
    every git child and the `--python` probe that follow would inherit it. The environment is put back exactly
    as it was when the reads end, however they end."""

    def __enter__(self):
        self._saved = dict(os.environ)

    def __exit__(self, *exc):
        os.environ.clear()
        os.environ.update(self._saved)
        return False


def resolve_for_wire(a, addr, endpoints: dict) -> tuple:
    """(channel, book uuid) for a name-form remote, or SystemExit with nothing changed in git config. Whatever
    the chain reads put in the environment is gone when this returns."""
    with _scoped_environ():
        return _resolve_for_wire(a, addr, endpoints)


def _resolve_for_wire(a, addr, endpoints: dict) -> tuple:
    from content.git_remote import NameUnresolved, check_book, resolve_name  # noqa: PLC0415
    cfg = dict(endpoints)
    if a.no_relay:
        cfg["mnemnorelay"] = "true"
    where = f"{addr.namespace_path}/{addr.repo}"
    if a.channel is not None or a.book:
        if a.channel is None or not a.book:
            raise SystemExit(f"{where}: pass both --channel and --book, or neither to resolve the name")
        try:
            genesis = open_chain(addr.deployment, a.identity, cfg).genesis()
        except (Exception, SystemExit) as e:  # noqa: BLE001 — an unread genesis leaves the given pair unchecked
            print(f"note: the genesis could not be read ({e}); --book is not checked against ch{a.channel}",
                  file=sys.stderr)
            genesis = None
        try:
            check_book(genesis, a.channel, a.book, where=where)
        except NameUnresolved as e:
            raise SystemExit(f"{e} (refused)") from None
        return int(a.channel), a.book
    try:
        chain = open_chain(addr.deployment, a.identity, cfg)
        return resolve_name(addr, client=chain.client, namespaces=applied_namespaces(addr.deployment),
                            children_of=chain.children_of, genesis=chain.genesis())
    except NameUnresolved as e:
        raise SystemExit(f"cannot resolve {a.remote}: {e}. Nothing was guessed; {BY_HAND}") from None
    except (Exception, SystemExit) as e:  # noqa: BLE001 — what this operator holds could not answer
        raise SystemExit(f"cannot resolve {a.remote} with what this operator holds ({e}); {BY_HAND}") from None


def room_endpoints(room: str, remote: str) -> dict:
    """The archive's PUBLIC addresses (relay, media, index) as the running Reading Room knows them — for a
    vault entry that lacks them. Read from `GET <room>/api/archives`; nothing secret is involved."""
    import urllib.request
    deployment = remote[len("mnem::"):].split("/", 1)[0]
    with urllib.request.urlopen(room.rstrip("/") + "/api/archives", timeout=30) as r:
        archives = json.load(r)
    match = [x for x in archives if x.get("name") == deployment]
    if not match:
        raise SystemExit(f"the room at {room} holds no archive named {deployment!r}")
    eps = match[0].get("endpoints") or {}
    out = {k: eps[src] for k, src in (("mnemrelayurl", "relay_url"), ("mnemmediaurl", "media"),
                                       ("mnemindexurl", "content_index")) if eps.get(src)}
    # the room's chosen chain door: a public RPC it dials instead of the relay (a stale relay token)
    try:
        with urllib.request.urlopen(f"{room.rstrip('/')}/api/archives/{deployment}/settings", timeout=30) as r:
            st = json.load(r)
        if st.get("chain_door") == "rpc" and st.get("rpc") and not st.get("rpc_private"):
            out["mnemrpcurl"] = st["rpc"]
            out["mnemnorelay"] = "true"
    except Exception:  # noqa: BLE001 — the addresses above still stand; the door stays the vault's
        pass
    if not out:
        raise SystemExit(f"the room knows no endpoints for {deployment!r}")
    return out


def cmd_repair_bundles(a) -> int:
    """Re-file any bundle stored whole and larger than one gateway object as parts (one anchored write;
    nothing when there is none). Run in a checkout wired to the codebook."""
    from importlib.machinery import SourceFileLoader
    from content.git_remote import RemoteHelper
    repo, name = a.path, a.remote
    url = git(repo, "remote", "get-url", name)
    if not url.startswith(("mnem::", "mnem://")):
        raise SystemExit(f"{name} is not a codebook — run `wire` first")
    os.chdir(repo)
    git_dir = os.path.abspath(git(repo, "rev-parse", "--git-dir"))
    out, sys.stdout = sys.stdout, sys.stderr
    try:
        helper_mod = SourceFileLoader("git_remote_mnem", os.path.join(_OPS, "git-remote-mnem")).load_module()
        helper = RemoteHelper(helper_mod.port_for(name, url), git_dir, log=sys.stderr)
        status, outcome = helper.push_status([], repair=True)
    finally:
        sys.stdout = out
    print(f"repair: {outcome}")
    return 0 if outcome in ("fast_forward", "up_to_date") else 1


def cmd_freeze(a) -> int:
    """The cutover: GitHub becomes fetch-only (only the nightly mirror pushes there, by URL), and `main`
    tracks the codebook."""
    if a.remote != "origin":
        return _freeze_named(a)
    repo = a.path
    st = load_state(repo)
    if not origin_wired(st):
        raise SystemExit("not wired (no wire state): run wire first")
    git(repo, "config", "--unset-all", "remote.github.pushurl", check=False)
    git(repo, "config", "--add", "remote.github.pushurl", NO_PUSH)
    st["frozen"] = True
    st.setdefault("main_upstream", {
        "remote": git(repo, "config", "--get", "branch.main.remote", check=False) or None,
        "merge": git(repo, "config", "--get", "branch.main.merge", check=False) or None})
    save_state(repo, st)
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    print("github: fetch only (pushes refused); main tracks origin (the codebook)")
    return 0


def _freeze_named(a) -> int:
    """The cutover onto a NAMED codebook: GitHub's `origin` becomes fetch-only and `main` tracks the codebook.
    What it changed (origin's push urls, main's upstream) is recorded on that remote's entry for unwire."""
    repo, name = a.path, a.remote
    st = load_state(repo)
    ent = named(st, name)
    if not ent:
        raise SystemExit(f"{name} is not wired (no wire state): run wire --name {name} first")
    if origin_wired(st):
        raise SystemExit("origin is itself wired to a codebook; freeze through it (freeze-github without "
                         "--remote)")
    other = [n for n, r in st["remotes"].items() if r.get("frozen") and n != name]
    if other:
        raise SystemExit(f"GitHub is already frozen for {other[0]}; unwire that first")
    if not ent.get("frozen"):
        ent["github_pushurls"] = pushurls(repo, "origin")
        ent["main_upstream"] = {
            "remote": git(repo, "config", "--get", "branch.main.remote", check=False) or None,
            "merge": git(repo, "config", "--get", "branch.main.merge", check=False) or None}
        ent["frozen"] = True
        save_state(repo, st)
    git(repo, "config", "--unset-all", "remote.origin.pushurl", check=False)
    git(repo, "config", "--add", "remote.origin.pushurl", NO_PUSH)
    git(repo, "config", "branch.main.remote", name)
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    print(f"origin (GitHub): fetch only (pushes refused); main tracks {name} (the codebook)")
    return 0


def _set(repo: str, key: str, val) -> None:
    if val is None:
        git(repo, "config", "--unset-all", key, check=False)
    else:
        git(repo, "config", key, val)


def cmd_unwire(a) -> int:
    """Put back exactly what wire (and freeze) changed, from the saved state."""
    if a.remote != "origin":
        return _unwire_named(a)
    repo = a.path
    st = load_state(repo)
    if not origin_wired(st):
        raise SystemExit("not wired (no wire state): nothing to undo")
    rs = remotes(repo)
    # branches tracking the codebook would lose their upstream when it is removed: hand them to github first
    for line in git(repo, "config", "--get-regexp", r"^branch\..*\.remote$", check=False).splitlines():
        key, _, val = line.partition(" ")
        if val == "origin":
            git(repo, "config", key, "github")
    up = st.get("main_upstream")      # as it was after wire (tracking github): set it BEFORE the rename,
    if up:                            # which then carries it back to `origin` with every other branch
        _set(repo, "branch.main.remote", up.get("remote"))
        _set(repo, "branch.main.merge", up.get("merge"))
    if "origin" in rs and rs["origin"]["fetch"].startswith("mnem::"):
        git(repo, "remote", "remove", "origin")
    if "github" in remotes(repo):
        git(repo, "remote", "rename", "github", "origin")
    git(repo, "config", "--unset-all", "remote.origin.pushurl", check=False)
    for u in st.get("origin_pushurls", []):
        git(repo, "config", "--add", "remote.origin.pushurl", u)
    rest = {"remotes": st["remotes"]} if st.get("remotes") else {}   # named codebook remotes stay wired
    store_state(repo, rest)
    print(f"origin = {st['origin_url']} (restored)")
    return 0


def _unwire_named(a) -> int:
    """Take away exactly what `wire --name` (and its freeze) added; every other remote stays as it is."""
    repo, name = a.path, a.remote
    st = load_state(repo)
    ent = named(st, name)
    if not ent:
        raise SystemExit(f"{name} is not wired (no wire state): nothing to undo")
    gh = github_of(st, name)
    if ent.get("frozen"):
        git(repo, "config", "--unset-all", f"remote.{gh}.pushurl", check=False)
        for u in ent.get("github_pushurls", []):
            git(repo, "config", "--add", f"remote.{gh}.pushurl", u)
        up = ent.get("main_upstream") or {}
        _set(repo, "branch.main.remote", up.get("remote"))
        _set(repo, "branch.main.merge", up.get("merge"))
    rs = remotes(repo)
    if name in rs and rs[name]["fetch"].startswith("mnem::"):
        git(repo, "remote", "remove", name)            # its remote.<name>.* keys (mnembook, …) go with it
    del st["remotes"][name]
    store_state(repo, st)
    print(f"{name}: removed (origin and the other remotes unchanged)")
    return 0


def ls_remote(repo: str, remote: str) -> dict:
    out = git(repo, "ls-remote", remote)
    refs = {}
    for line in out.splitlines():
        sha, ref = line.split("\t", 1)
        if ref.startswith(("refs/heads/", "refs/tags/")) and not ref.endswith("^{}"):
            refs[ref] = sha
    return refs


def cmd_status(a) -> int:
    repo, cb = a.path, a.remote
    gh = github_of(load_state(repo), cb)
    rs = remotes(repo)
    for name in (cb, gh):
        if name in rs:
            print(f"{name:7} {rs[name]['fetch']}  (push: {rs[name]['push']})")
    if cb not in rs or gh not in rs or (cb != "origin" and not rs[cb]["fetch"].startswith("mnem::")):
        print("not wired: nothing to compare")
        return 2
    o, g = ls_remote(repo, cb), ls_remote(repo, gh)
    differ = 0
    for ref in sorted(set(o) | set(g)):
        if o.get(ref) == g.get(ref):
            continue
        if ref in o or ref.startswith("refs/tags/") or a.all:   # GitHub-only branches only with --all
            differ += 1
            print(f"  {ref}: {cb} {(o.get(ref) or '-')[:12]}  github {(g.get(ref) or '-')[:12]}")
    in_step = o.get("refs/heads/main") == g.get("refs/heads/main")
    print(f"main: {cb} {(o.get('refs/heads/main') or '-')[:12]}  github {(g.get('refs/heads/main') or '-')[:12]}"
          f"  {'IN STEP' if in_step else 'DIFFERENT'}")
    return 0 if differ == 0 else 1


def import_refspecs(repo: str, branches: list, github: str = "github") -> list:
    """What GitHub holds — never local refs, which may carry unpushed work or another session's tags. Fetches
    github first; a local tag that disagrees with GitHub's refuses the import."""
    git(repo, "fetch", "-q", github, f"+refs/heads/*:refs/remotes/{github}/*")
    gh = ls_remote(repo, github)
    if "refs/heads/main" not in gh:
        raise SystemExit("github has no main branch")
    specs = [f"{gh['refs/heads/main']}:refs/heads/main"]
    for b in branches:
        if f"refs/heads/{b}" not in gh:
            raise SystemExit(f"github has no branch {b!r}")
        specs.append(f"{gh[f'refs/heads/{b}']}:refs/heads/{b}")
    tags = sorted(r for r in gh if r.startswith("refs/tags/"))
    if tags:   # objects only: no destination, so no ref is written (FETCH_HEAD aside)
        git(repo, "fetch", "-q", "--no-tags", github, *tags)
    for t in tags:
        local = git(repo, "rev-parse", "--verify", "-q", t, check=False)
        if local and local != gh[t]:
            raise SystemExit(f"{t}: local {local[:12]} differs from github {gh[t][:12]} — refusing to guess")
        specs.append(f"{gh[t]}:{t}")
    return specs


def cmd_import(a) -> int:
    repo, cb = a.path, a.remote
    if not remotes(repo).get(cb, {}).get("fetch", "").startswith("mnem::"):
        raise SystemExit(f"{cb} is not a codebook — run `wire` first")
    specs = import_refspecs(repo, a.branch, github_of(load_state(repo), cb))
    srcs = [s.split(":", 1)[0] for s in specs]
    with tempfile.TemporaryDirectory() as d:     # measure without touching the repo's refs
        path = os.path.join(d, "all.pack")
        size = _bundle_size(repo, srcs, path)
    print(f"refs: {len(specs)} (main, {len(a.branch)} branches, {len(specs) - 1 - len(a.branch)} tags) from github")
    print(f"history to carry: {size / (1 << 20):.1f} MiB")
    if size > GIB:
        print("OVER 1 GiB: the plan says start history at a cutoff commit (decide with the operator); not pushing",
              file=sys.stderr)
        return 3
    if a.dry_run:
        print("dry run: nothing pushed")
        return 0
    return subprocess.run(["git", "-C", repo, "push", cb, *specs]).returncode


def _bundle_size(repo: str, srcs: list, path: str) -> int:
    """The size of ONE pack carrying everything the import pushes (the bundles will be about this), made
    from shas alone, so measuring writes no ref in the repo."""
    revs = subprocess.run(["git", "-C", repo, "rev-list", "--objects", *srcs], capture_output=True, check=True)
    with open(path, "wb") as out:
        subprocess.run(["git", "-C", repo, "pack-objects", "--stdout", "-q"], input=revs.stdout,
                       stdout=out, check=True)
    return os.path.getsize(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("wire", help="make the codebook origin; GitHub becomes `github` (fetch only)")
    w.add_argument("path")
    w.add_argument("--remote", required=True,
                   help="mnem::<deployment>/ch<N>, or the name form mnem::<deployment>/<namespace path>/<repo>")
    w.add_argument("--name", default="origin",
                   help="the git remote to wire (default origin: GitHub's origin is renamed github). Any other "
                        "name is ADDED beside origin, with nothing renamed and no upstream changed")
    w.add_argument("--book", help="the codebook's uuid (remote.<name>.mnembook)")
    w.add_argument("--channel", type=int, help="with --book: the name form's channel, given instead of resolved")
    w.add_argument("--identity", help="a vault identity other than the deployment's active one")
    w.add_argument("--no-relay", action="store_true", help="anchor over MNEM_RPC, not the relay")
    w.add_argument("--cache", help="where the helper keeps its worktree cache (remote.<name>.mnemcache; an "
                   "absolute path; default ~/.cache/mnem-git)")
    w.add_argument("--cache-max", help="cap each codebook's cache store, e.g. 500M or 2G "
                   "(remote.<name>.mnemcachemax; default none)")
    w.add_argument("--room", help="a running Reading Room (http://127.0.0.1:8377) to read the archive's public "
                                  "relay/media/index addresses from, when the vault entry lacks them")
    w.add_argument("--helper-dir", default="~/.local/bin")
    w.add_argument("--python", default=sys.executable, help="interpreter the helper runs with")
    w.add_argument("--no-helper", action="store_true", help="do not write the git-remote-mnem shim")
    w.add_argument("--force-helper", action="store_true", help="replace a git-remote-mnem this did not write")
    w.add_argument("--allow-worktree-helper", action="store_true",
                   help="let the shim point into a linked worktree (tests)")
    rb = sub.add_parser("repair-bundles", help="re-file oversized whole bundles as parts (one write)")
    rb.add_argument("path")
    rb.add_argument("--remote", default="origin", help="the codebook remote (default origin)")
    f = sub.add_parser("freeze-github", help="the cutover: GitHub fetch-only, main tracks the codebook")
    f.add_argument("path")
    f.add_argument("--remote", default="origin", help="the codebook remote main tracks after (default origin)")
    u = sub.add_parser("unwire", help="undo wire (and freeze) exactly, from the saved state")
    u.add_argument("path")
    u.add_argument("--remote", "--name", dest="remote", default="origin",
                   help="the codebook remote to unwire (default origin)")
    s = sub.add_parser("status", help="origin vs github, ref by ref (exit 1 when they differ)")
    s.add_argument("path")
    s.add_argument("--all", action="store_true", help="also list GitHub-only branches")
    s.add_argument("--remote", default="origin", help="the codebook remote to compare with GitHub (default origin)")
    i = sub.add_parser("import", help="first push: main + tags (+ --branch …) into the codebook")
    i.add_argument("path")
    i.add_argument("--branch", action="append", default=[], help="also carry this branch (repeatable)")
    i.add_argument("--dry-run", action="store_true")
    i.add_argument("--remote", default="origin", help="the codebook remote to push to (default origin)")
    a = ap.parse_args(argv)
    a.path = os.path.abspath(os.path.expanduser(a.path))
    return {"wire": cmd_wire, "repair-bundles": cmd_repair_bundles, "freeze-github": cmd_freeze, "unwire": cmd_unwire, "status": cmd_status, "import": cmd_import}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Adopt, diff, and propose a change to a service SPEC — the CUSTODIAN side
(docs/services-from-codebooks-build-plan.md S3, PR V3).

A service's spec is its `service_config` (1.1.0) in the custodian's inventory book; what is running is its
`cloudrun_service` (1.8.0). Run it AS the custodian, which builds the env this script reads the inventory from:

    ops/as-custodian.py --deployment D -- ops/service-spec.py adopt --service concierge-hands \\
        --project <gcp project id> --region asia-southeast1 --service-kind concierge [--dry-run]
    ops/as-custodian.py --deployment D -- ops/service-spec.py diff --service concierge-hands \\
        --project <gcp project id> --region asia-southeast1
    ops/as-custodian.py --deployment D -- ops/service-spec.py set --service concierge-hands \\
        --env LOG_LEVEL=debug --unset-env OLD_FLAG --secret API_TOKEN=hands-api-token:3 --out proposal.json

  adopt  reads the LIVE Cloud Run service (describe, its latest ready revision, its IAM policy) and files its
         spec and its observed record — WITHOUT deploying anything. For FIRST adoption only: a spec with that
         name already present refuses (change it with `set`). `--dry-run` files nothing. Code source: the
         codebook (`--project-uuid --code-book --code-channel --build-context --build-dockerfile`), else the
         live image pinned to the digest its revision runs.
  diff   the TWO-WAY, key-level difference between the spec and the live service. Exit 0 in sync, 1 not.
  file   the custodian's own act, for a spec that must change before its next deploy: the same changes as `set`.
         Without --confirm it shows them with a code and files nothing; with that code it files exactly that,
         on the spec it was shown over. It deploys nothing: the next approved `deploy_service` applies it.
  set    applies --env / --unset-env / --secret / --unset-secret to the current spec, runs the spec walls,
         prints the key-level change and writes the PROPOSED config JSON (--out, default stdout). It files
         NOTHING: a spec change becomes a governed request (services V2), approved in the console.

Every verb reads the inventory at the root the CHAIN anchored: a local root the chain never anchored (a write
whose anchor failed) is set aside, and said so. adopt confirms each of its two writes reached the chain, and
when one did not, rolls the local projection back and says NOT ANCHORED.

The spec manages env, secrets (env and files), the code source, region, service account, VPC, scaling,
resources (cpu, memory, throttling, timeout) and access (verbatim Cloud Run ingress, public invoker); every
other setting is left as it is live. `adopt` warns about the unmanaged ones it finds; they are never a diff.

NOTHING THIS SCRIPT PRINTS CARRIES A VALUE. Env and secrets are listed by NAME; diffs name keys. (A proposal
written by `set` is the whole config, env values included — they are non-secret by the spec's own wall, which
refuses a secret-looking value.) Nothing from Secret Manager is ever read.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Optional

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _s in ("content", "physical", "index", "mnembook", "bootstrap"):
    _p = os.path.join(_REPO, "services", _s)
    if _p not in sys.path:
        sys.path.insert(0, _p)

Runner = Callable[[list], str]
Out = Callable[[str], None]

NOT_FILED = ("NOTHING FILED: a spec change is a governed request (services V2) — file it, and the console's "
             "approval files the new spec and runs the deploy.")


class SpecError(Exception):
    """A refusal: `run` prints it and exits 2. Messages name keys, never values."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gcloud(argv: list) -> str:
    """The real runner: `gcloud <argv>`, stdout returned. Tests inject a fake."""
    return subprocess.run(["gcloud", *argv], check=True, capture_output=True, text=True).stdout


def read_live(runner: Runner, service: str, project: str, region: str) -> tuple:
    """(service JSON, SERVING revision JSON or None, IAM policy JSON) for a live Cloud Run service. The
    revision described is the one carrying 100% of traffic (`cloudrun_live.serving_revision`) — never simply
    the latest ready one, which need not be serving. Split traffic has no single serving revision: None."""
    from physical.cloudrun_live import serving_revision
    where = ["--project", project, "--region", region, "--format=json"]
    svc = json.loads(runner(["run", "services", "describe", service, *where]))
    rev_name = serving_revision(svc)
    revision = json.loads(runner(["run", "revisions", "describe", rev_name, *where])) if rev_name else None
    iam = json.loads(runner(["run", "services", "get-iam-policy", service, *where]))
    return svc, revision, iam


# ---- the anchored base ----------------------------------------------------------------------------------
#
# Every verb here DECIDES from the inventory — adopt's "already exists", diff's "in sync", set's base spec — so
# it reads the root the CHAIN anchored, never a local projection the chain never took. A tenant, 2026-11-14:
# the hands' adopt failed at the anchor (1014) after the custodian's local index had projected the new root;
# the retry refused "already exists", diff said in sync, and the chain and the shared index had no
# /service_config folder at all (`content.databook.Databook.base_on_anchored`).

def _chain_root(inventory: Any) -> Optional[str]:
    return inventory.archiver.mnembook.channel_custodian_metadata(inventory.channel_id) or None


MIRROR_NOTE = ("the shared index may still hold the unanchored root until this book's next anchor — reconcile it "
               "now with ops/sync-index-projection.py push")


def anchored_base(inventory: Any, say: Out) -> Optional[str]:
    """Base `inventory` on its chain-anchored root and return that root. A local root the chain never anchored
    is SET ASIDE (and this process's local projection reset), and said so."""
    from content.databook import UnanchoredRoot
    try:
        base = inventory.base_on_anchored()
    except UnanchoredRoot as exc:
        raise SpecError(f"refused: {exc}") from None
    if base["set_aside"]:
        say(f"NOTE: the local projection of the inventory held root {base['set_aside']}, which the chain never "
            f"anchored — set aside; reading the chain's anchored root {base['anchored'] or '(none: empty book)'}; "
            f"{MIRROR_NOTE}")
    return base["anchored"]


def _not_anchored(inventory: Any, what: str, exc: BaseException) -> SpecError:
    """The refusal for a write the chain did not take — after rolling this process and its local projection
    back to the anchored root, so nothing here goes on claiming it."""
    from mnembook.client import _pool_collision
    try:
        rolled = inventory.roll_back_to_anchored()["anchored"]
        where = f"the local projection is rolled back to the anchored root {rolled}"
    except Exception as err:  # noqa: BLE001 — say so; the next run sets the unanchored root aside anyway
        where = (f"rolling the local projection back failed too ({type(err).__name__}: {err}) — the next run "
                 f"sets the unanchored root aside")
    # A pool refusal means never imported. Anything else may have come AFTER the extrinsic was sent: it can
    # still land, so a re-run must look first.
    maybe = ("" if _pool_collision(exc) else
             "; the error may have come after the write was sent, so it can still land — run `diff` (after a "
             "block) before adopting again")
    return SpecError(f"NOT ANCHORED: the {what} did not reach the chain ({type(exc).__name__}: {exc}); {where}; "
                     f"{MIRROR_NOTE}{maybe}")


def _file_anchored(inventory: Any, what: str, write: Callable[[], tuple], out: Out) -> Optional[tuple]:
    """Run one filing write and return what it returned: a write that returns has anchored (its anchor's
    compare-and-swap landed, or it would have raised).

    A write that RAISED landed only on positive evidence, all three of: the book's root MOVED during the write,
    a RECORD leaf (not a book-local type doc) changed with it, and the chain's root IS the root just filed —
    the anchor landed and only the answer was lost (a socket dropped after inclusion). Then it says so, clears
    the session's pending changelog, and returns None. Anything less is `_not_anchored`: a write that raised
    BEFORE touching the tree (a read fault, a store failure, a refusing check) leaves the root where the chain
    has it, and a type upgrade that anchored ALONE before the record write raised moves the root with no record
    in it — neither is the record landing. (A record re-filed byte-identically changes no leaf, so it reads as
    not anchored: conservative — the rollback then reloads the chain's root, which holds it.)"""
    from content.book_local_types import LOCAL_TYPES_PREFIX
    before_root, before = inventory.root_kuri, inventory.leaf_map()
    try:
        return write()
    except SpecError:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed anchor (ChainError, a pool refusal, a dropped socket)
        filed, after = inventory.root_kuri, inventory.leaf_map()
        changed = {p for p in set(before) | set(after) if before.get(p) != after.get(p)}
        record_moved = any(not p.startswith(LOCAL_TYPES_PREFIX) for p in changed)
        try:
            landed = (filed is not None and filed != before_root and record_moved
                      and _chain_root(inventory) == filed)
        except Exception:  # noqa: BLE001 — cannot tell: treat as not anchored (the rollback re-reads)
            landed = False
        if not landed:
            raise _not_anchored(inventory, what, exc) from exc
        inventory.roll_back_to_anchored()    # the chain holds `filed`: clears the pending changelog, keeps it
        out(f"  the {what} IS anchored at root {filed} — the chain took it, though the submit reported "
            f"{type(exc).__name__}: {exc}")
        return None


def find_spec(inventory: Any, name: str) -> Optional[dict]:
    """The one `service_config` named `name`, or None. More than one refuses (the V2 lookup rule)."""
    hits = [r for r in inventory.list_service_configs() if r.get("name") == name]
    if len(hits) > 1:
        raise SpecError(f"{len(hits)} service_config records are named {name!r} — resolve the duplicate first")
    return hits[0] if hits else None


def _names_summary(config: dict) -> list:
    env, secrets = sorted(config.get("env") or {}), sorted(config.get("secrets") or {})
    files = sorted(config.get("secret_files") or {})
    return [f"  env ({len(env)}): {', '.join(env) or '-'}",
            f"  secrets ({len(secrets)}): {', '.join(secrets) or '-'}",
            f"  secret files ({len(files)}): {', '.join(files) or '-'}"]


# ---- adopt ---------------------------------------------------------------------------------------------

def _public_hex(inventory: Any) -> tuple:
    """The inventory's own public 64-hex values (its chain genesis, from its `deployment_config`) — the
    deploy-spec wall does not count them as keys. Read from the book, never taken from a flag."""
    from physical.service_config import public_hex_from_deployment_config
    return public_hex_from_deployment_config(inventory.read_deployment_config())


def adopt(inventory: Any, *, signer: Any, runner: Runner, service: str, project: str, region: str,
          service_kind: str, project_uuid: Optional[str] = None, code_book: Optional[str] = None,
          code_channel: Optional[int] = None, build_context: Optional[str] = None,
          build_dockerfile: Optional[str] = None, dry_run: bool = False, out: Out = print,
          committed_at: Optional[str] = None) -> dict:
    """Read the live service, build its spec + observed record, and (unless `dry_run`) file both. Returns
    `{"spec": <service_config>, "observed": <cloudrun_service>, "filed": {...} | None}`. Deploys nothing."""
    from physical.cloudrun import build_cloudrun_service
    from physical.cloudrun_live import LiveServiceError, ingress_tier, observed_from_live, \
        spec_config_from_live, unmanaged_live
    from physical.service_config import build_service_config

    anchored_base(inventory, out)
    if find_spec(inventory, service) is not None:
        raise SpecError(f"a spec named {service!r} already exists — adopt is for FIRST adoption only; propose a "
                        f"change with `set` (or compare with `diff`)")
    codebook = build = None
    if code_book is not None:
        missing = [f for f, v in (("--project-uuid", project_uuid), ("--code-channel", code_channel),
                                  ("--build-context", build_context), ("--build-dockerfile", build_dockerfile))
                   if v is None]
        if missing:
            raise SpecError(f"a codebook-sourced spec needs {', '.join(missing)} beside --code-book")
        codebook = {"project_uuid": project_uuid, "uuid": code_book, "channel": int(code_channel)}
        build = {"context": build_context, "dockerfile": build_dockerfile}
    elif any(v is not None for v in (code_channel, build_context, build_dockerfile)):
        raise SpecError("--code-channel/--build-context/--build-dockerfile need --code-book")

    svc, revision, iam = read_live(runner, service, project, region)
    public_hex = _public_hex(inventory)
    try:
        config = spec_config_from_live(svc, project=project, iam_policy=iam, revision=revision,
                                       codebook=codebook, build=build, public_hex=public_hex)
        observed_kw = observed_from_live(svc, revision=revision)
        if observed_kw.get("service") != service:
            raise SpecError(f"gcloud described {observed_kw.get('service')!r}, not {service!r}")
        spec = build_service_config(service_kind, name=service, config=config, public_hex=public_hex)
        observed = build_cloudrun_service(
            # the observed TIER is derived from the spec's verbatim Cloud Run ingress (cloudrun_live)
            service_kind, service, ingress=ingress_tier(config["access"]["ingress"]), project=project,
            region=region,
            service_account=config["cloud"].get("service_account"), project_uuid=project_uuid,
            code_book=code_book, code_channel=int(code_channel) if code_book is not None else None,
            **observed_kw)
    except (LiveServiceError, ValueError) as exc:
        raise SpecError(f"cannot adopt {service!r}: {exc}") from None

    unmanaged = unmanaged_live(svc)
    source = (f"codebook {code_book} (channel {code_channel})" if code_book is not None
              else f"image pinned to {observed_kw.get('image_digest')}")
    out(f"{'DRY-RUN — would adopt' if dry_run else 'adopted'} {service} ({service_kind}) from {project}/{region}; "
        f"nothing deployed")
    out(f"  spec uuid: {spec['uuid']}")
    out(f"  code source: {source}")
    for line in _names_summary(config):
        out(line)
    out(f"  revision: {observed_kw.get('revision')}  traffic: {observed_kw.get('traffic')}  "
        f"ingress: {config['access']['ingress']} (observed tier {observed['ingress']})  "
        f"public invoker: {config['access'].get('public_invoker')}")
    for line in unmanaged:
        out(f"  WARNING unmanaged by the spec: {line}")
    if dry_run:
        out("  DRY-RUN: nothing filed")
        return {"spec": spec, "observed": observed, "filed": None}
    now = committed_at or _now()
    filed_spec = _file_anchored(inventory, "spec", lambda: inventory.file_service_config(
        spec, signer=signer, committed_at=now), out)
    spec_kuri, spec_path = filed_spec or (inventory.service_config_kuri(spec["uuid"]), "(service_config)")
    out(f"  filed spec:     {spec_path} ({spec_kuri}) — anchored")
    try:
        filed_obs = _file_anchored(inventory, "observed record", lambda: inventory.file_cloudrun_service(
            observed, signer=signer, committed_at=now), out)
    except SpecError as exc:
        raise SpecError(f"{exc.message}. The spec IS anchored ({spec_path})") from None
    obs_kuri, obs_path = filed_obs or (None, "(cloudrun_service)")
    out(f"  filed observed: {obs_path} ({obs_kuri}) — anchored at root {inventory.root_kuri}")
    out("  (written as TWO anchors — the spec, then the observed record; a failure between them leaves the spec "
        "filed and the observed record not)")
    return {"spec": spec, "observed": observed,
            "filed": {"spec": (spec_kuri, spec_path), "observed": (obs_kuri, obs_path)}}


# ---- diff ----------------------------------------------------------------------------------------------

def diff(inventory: Any, *, runner: Runner, service: str, project: str, region: str, out: Out = print) -> int:
    """Print the key-level, two-way spec-vs-live difference. 0 when in sync, 1 when not."""
    from physical.cloudrun_live import LiveServiceError, diff_spec_live
    root = anchored_base(inventory, out)
    spec = find_spec(inventory, service)
    if spec is None:
        raise SpecError(f"no spec named {service!r} at the chain's anchored root {root} — adopt it first")
    spec_project = (spec["config"].get("cloud") or {}).get("project")
    if spec_project and spec_project != project:
        raise SpecError(f"the spec for {service!r} names a different project than --project")
    svc, revision, iam = read_live(runner, service, project, region)
    try:
        lines = diff_spec_live(spec["config"], svc, iam_policy=iam, revision=revision)
    except LiveServiceError as exc:
        raise SpecError(f"cannot read live {service!r}: {exc}") from None
    if not lines:
        out(f"{service}: spec and live are in sync (spec read at the chain's anchored root {root})")
        return 0
    out(f"{service}: {len(lines)} difference(s) between spec and live (spec read at the chain's anchored root "
        f"{root})")
    for line in lines:
        out(f"  {line}")
    return 1


# ---- set -----------------------------------------------------------------------------------------------

def _pairs(items: list, flag: str) -> list:
    out = []
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep:
            # never echo it: an entry with no '=' may be a value pasted where NAME=… belongs
            raise SpecError(f"a {flag} entry needs NAME=… (an entry has no '=')")
        if not key:
            raise SpecError(f"a {flag} entry needs NAME=… (an entry has no name before '=')")
        out.append((key, value))
    return out


def propose(current: dict, *, env: Optional[list] = None, unset_env: Optional[list] = None,
            secret: Optional[list] = None, unset_secret: Optional[list] = None, public_hex: Any = ()) -> dict:
    """The current spec `config` with the changes applied, checked by `deploy_spec_refusal` (with the
    deployment's `public_hex` — its genesis — not counted as a key). Pure."""
    from physical.service_config import deploy_spec_refusal
    config = json.loads(json.dumps(current))
    env_map = dict(config.get("env") or {})
    secrets = dict(config.get("secrets") or {})
    for key in unset_env or []:
        if key not in env_map:
            raise SpecError(f"--unset-env {key}: not in the spec's env")
        del env_map[key]
    for key in unset_secret or []:
        if key not in secrets:
            raise SpecError(f"--unset-secret {key}: not in the spec's secrets")
        del secrets[key]
    for key, value in _pairs(env, "--env"):
        env_map[key] = value
    for key, ref in _pairs(secret, "--secret"):
        name, _, version = ref.partition(":")
        secrets[key] = {"secret": name, "version": version or "latest"}
    for section, value in (("env", env_map), ("secrets", secrets)):
        if value:
            config[section] = value
        else:
            config.pop(section, None)
    refusal = deploy_spec_refusal(config, public_hex=public_hex)
    if refusal is not None:
        raise SpecError(f"refused: {refusal}")
    return config


def set_spec(inventory: Any, *, service: str, env: Optional[list] = None, unset_env: Optional[list] = None,
             secret: Optional[list] = None, unset_secret: Optional[list] = None, out_file: Optional[str] = None,
             out: Out = print) -> dict:
    """Propose a spec change: print the key-level change, write the proposed config JSON. Files NOTHING."""
    from physical.cloudrun_live import diff_spec_configs
    # Status goes to stderr when the proposal itself goes to stdout, so the JSON stays clean to pipe.
    say = out if out_file else (lambda line: print(line, file=sys.stderr))
    anchored_base(inventory, say)
    spec = find_spec(inventory, service)
    if spec is None:
        raise SpecError(f"no spec named {service!r} — adopt it first")
    proposed = propose(spec["config"], env=env, unset_env=unset_env, secret=secret, unset_secret=unset_secret,
                       public_hex=_public_hex(inventory))
    changes = diff_spec_configs(spec["config"], proposed)
    say(f"{service}: proposed spec change ({len(changes)} key(s)) against spec {spec['uuid']}")
    for line in changes or ["(no change)"]:
        say(f"  {line}")
    say(f"  {NOT_FILED}")
    body = json.dumps({"service": service, "spec_uuid": spec["uuid"], "config": proposed}, indent=2,
                      sort_keys=True)
    if out_file:
        with open(out_file, "w", encoding="utf-8") as fh:
            fh.write(body + "\n")
        say(f"  proposal written to {out_file}")
    else:
        out(body)
    return proposed


# ---- file ----------------------------------------------------------------------------------------------

def file_spec(inventory: Any, *, signer: Any, service: str, env: Optional[list] = None,
              unset_env: Optional[list] = None, secret: Optional[list] = None, unset_secret: Optional[list] = None,
              confirm: Optional[str] = None, committed_at: Optional[str] = None, out: Out = print) -> dict:
    """Show a spec change and its code, or, given that code, file exactly it. The code covers the spec's anchored
    version and the whole proposed config, so a spec that moved since, or another change, is refused."""
    import hashlib
    from physical.cloudrun_live import diff_spec_configs
    anchored_base(inventory, out)
    spec = find_spec(inventory, service)
    if spec is None:
        raise SpecError(f"no spec named {service!r} — adopt it first")
    proposed = propose(spec["config"], env=env, unset_env=unset_env, secret=secret, unset_secret=unset_secret,
                       public_hex=_public_hex(inventory))
    changes = diff_spec_configs(spec["config"], proposed)
    if not changes:
        raise SpecError(f"nothing to change: the spec for {service!r} already says this")
    over = inventory.service_config_kuri(spec["uuid"])
    code = hashlib.sha256(json.dumps([over, proposed], sort_keys=True).encode()).hexdigest()[:16]
    if confirm is not None and confirm != code:
        raise SpecError("the spec or the change is not the one that code was shown for: look at it again")
    out(f"{service}: {'filing' if confirm else 'would file'} {len(changes)} change(s) on spec {spec['uuid']} ({over})")
    for line in changes:
        out(f"  {line}")
    if confirm is None:
        out(f"  NOTHING FILED. To file exactly this: --confirm {code}")
        return {"code": code, "filed": None}
    filed = _file_anchored(inventory, "spec", lambda: inventory.file_service_config(
        {**spec, "config": proposed}, signer=signer, committed_at=committed_at or _now()), out)
    kuri = (filed or (inventory.service_config_kuri(spec["uuid"]),))[0]
    out(f"  filed spec: {kuri} — anchored at root {inventory.root_kuri}; nothing deployed")
    return {"code": code, "filed": kuri}


# ---- CLI -----------------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    from content.service import SERVICE_KINDS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("adopt", help="file the spec + observed record of a LIVE service (first adoption; no deploy)")
    a.add_argument("--service", required=True, help="the Cloud Run service name (the spec's name)")
    a.add_argument("--project", required=True, help="the GCP project ID")
    a.add_argument("--region", required=True)
    a.add_argument("--service-kind", required=True, choices=SERVICE_KINDS)
    a.add_argument("--project-uuid", default=None, help="the mnem project the service belongs to")
    a.add_argument("--code-book", default=None, help="the codebook uuid the service is built from")
    a.add_argument("--code-channel", type=int, default=None)
    a.add_argument("--build-context", default=None)
    a.add_argument("--build-dockerfile", default=None)
    a.add_argument("--dry-run", action="store_true", help="print what would be filed; file nothing")

    d = sub.add_parser("diff", help="two-way, key-level spec vs live (exit 0 in sync, 1 not)")
    d.add_argument("--service", required=True)
    d.add_argument("--project", required=True)
    d.add_argument("--region", required=True)

    s = sub.add_parser("set", help="PROPOSE a spec change (files nothing: a spec change is a governed request, V2)",
                       description="Apply changes to the current spec and write the PROPOSED config. Files "
                                   "NOTHING — a spec change becomes a governed request (services V2).")
    f = sub.add_parser("file", help="show a spec change with a code; with --confirm CODE, file it (deploys nothing)")
    f.add_argument("--confirm", default=None, metavar="CODE", help="the code the same command showed")
    for s_ in (s, f):
        s_.add_argument("--service", required=True)
        s_.add_argument("--env", action="append", default=[], metavar="K=V", help="set a plain (non-secret) env var")
        s_.add_argument("--unset-env", action="append", default=[], metavar="K")
        s_.add_argument("--secret", action="append", default=[], metavar="K=SECRETNAME[:VERSION]",
                       help="bind env K to a Secret Manager secret by NAME")
        s_.add_argument("--unset-secret", action="append", default=[], metavar="K")
    s.add_argument("--out", default=None, metavar="FILE", help="write the proposal here (default stdout)")
    return ap


def run(args: argparse.Namespace, *, inventory: Any, signer: Any, runner: Runner = gcloud,
        out: Out = print) -> int:
    """Dispatch a parsed command against an open inventory. A refusal prints and returns 2."""
    try:
        if args.cmd == "adopt":
            adopt(inventory, signer=signer, runner=runner, service=args.service, project=args.project,
                  region=args.region, service_kind=args.service_kind, project_uuid=args.project_uuid,
                  code_book=args.code_book, code_channel=args.code_channel, build_context=args.build_context,
                  build_dockerfile=args.build_dockerfile, dry_run=args.dry_run, out=out)
            return 0
        if args.cmd == "diff":
            return diff(inventory, runner=runner, service=args.service, project=args.project,
                        region=args.region, out=out)
        if args.cmd == "file":
            file_spec(inventory, signer=signer, service=args.service, env=args.env, unset_env=args.unset_env,
                      secret=args.secret, unset_secret=args.unset_secret, confirm=args.confirm, out=out)
            return 0
        set_spec(inventory, service=args.service, env=args.env, unset_env=args.unset_env, secret=args.secret,
                 unset_secret=args.unset_secret, out_file=args.out, out=out)
        return 0
    except SpecError as exc:
        print(f"service-spec: {exc.message}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        # gcloud's own stderr names the failure; its stdout (the JSON) is never echoed.
        print(f"service-spec: gcloud {' '.join(exc.cmd[1:4])} failed (exit {exc.returncode}): "
              f"{(exc.stderr or '').strip()[:500]}", file=sys.stderr)
        return 2


def _load_seed_whoami():
    """`ops/seed-whoami.py` as a module, for `build_stack_from_env` (the custodian stack from the env
    `ops/as-custodian.py` builds) — the importlib pattern its other siblings use."""
    spec = importlib.util.spec_from_file_location("ops_seed_whoami", os.path.join(_REPO, "ops", "seed-whoami.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    from substrateinterface import Keypair
    signer = Keypair.create_from_mnemonic(os.environ["MNEM_OPERATOR_MNEMONIC"], ss58_format=42)
    stack = _load_seed_whoami().build_stack_from_env(signer)
    return run(args, inventory=stack.inventory, signer=signer)


if __name__ == "__main__":
    raise SystemExit(main())

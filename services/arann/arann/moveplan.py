"""The move plan: every step of a move, in order, and the preflight — changing nothing
(A8, docs/arann-move-build-plan.md §3, §3.8).

`plan_move(...)` returns the plan the person reads before anything happens: which side is old and which is
new, every step with what it checks, which steps sign on chain and which ask for the recovery words, and the
preflight checks. It writes nothing anywhere: not the deployment folder, not the vault, not a journal.
A test holds it to that by hashing `$ARANN_HOME` before and after.

The plan's `steps` and sides are what a journal is created from, and its fingerprint is how a resumed
move knows it is still running the plan the person agreed to.

THE DIRECTIONS. The orchestrator is the person's own machine, where they type their words (§3.1):
  --from <side.yaml>   the archive comes HERE: from GCP (gcp-to-local) or from another machine on the
                       local network (network-to-local, the new laptop's view)
  --to <side.yaml>     the archive goes from here to GCP (local-to-gcp). Making and driving a GCP side is
                       A7; until it is built, the plan is shown and `move` refuses it.
A move to another laptop is run ON that laptop with --from; `--to` a local-network side is refused with
that advice.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import doctor, keyscan
from .chain import finality
from .doctor import Check
from .manifest import Manifest, host_platform
from .side import Side

FORMAT = "arann-move-plan/1"
DIRECTIONS = ("gcp-to-local", "network-to-local", "local-to-gcp")


class PlanError(ValueError):
    """The move cannot be planned as asked; the message says what to do instead."""


@dataclass(frozen=True)
class Step:
    name: str
    title: str
    runs_on: str                                   # new | old | both
    checks: str                                    # what the step proves before it is done
    signs: tuple[str, ...] = ()                    # chain writes, each signed only on the person's word
    asks_word: bool = False                        # stops for the person's yes before it acts
    asks_phrase: bool = False                      # asks for the recovery words at a hidden prompt

    def as_dict(self) -> dict:
        return {"name": self.name, "title": self.title, "runs_on": self.runs_on, "checks": self.checks,
                "signs": list(self.signs), "asks_word": self.asks_word, "asks_phrase": self.asks_phrase}


def steps_for(direction: str, *, ranges: bool, prepare: bool) -> list[Step]:
    if direction not in DIRECTIONS:
        raise PlanError(f"unknown direction {direction!r}")
    s: list[Step] = []
    if prepare:
        s.append(Step("prepare", "make the new side's folder, manifest and toolchain", "new",
                      "the toolchain is fetched and the node binary is installed"))
    s.append(Step("link", "reach the old side through the tunnel you open", "both",
                  "the old node answers on RPC and p2p; its genesis is the raw chainspec's"))
    if ranges:
        s.append(Step("import-ranges", "import the old side's finalized block ranges into the new node", "new",
                      "each range's sha256 and genesis; the ranges run from block 1 with no gap"))
    s.append(Step("sync", "start the new node from the raw chainspec, verbatim, and sync from the old one",
                  "new", "same genesis; same block hash at a common finalized height"))
    s.append(Step("content", "copy the content to the new side's store", "new",
                  "every object's bytes match its name"))
    s.append(Step("rekey", "type your recovery words; rebuild the new node's validator keys, the vault seat and "
                  "the book keyring", "new",
                  "the words are this archive's; every channel's key opens from its escrow (in the content copied here)",
                  asks_phrase=True))
    s.append(Step("add-validator", "make the new node a validator", "new",
                  "the new node authors blocks and finality keeps advancing",
                  signs=("fund the new validator account (sudo)", "session.setKeys (the new validator)",
                         "validatorSet.addValidator (sudo)"), asks_word=True))
    s.append(Step("mirror", "start the new side's index, media server and watcher; re-project the index",
                  "new", "the index's root for each book is the chain's"))
    s.append(Step("delta", "copy what changed while the archive kept working", "new",
                  "a pass that finds almost nothing new"))
    s.append(Step("switch-over", "pause the old side's writers, final copy, check every book, start the "
                  "new processor, re-join the Reading Room, stop the old services", "both",
                  "every book's root_kuri at the final block holds on the new store; the index matches",
                  asks_word=True))
    s.append(Step("remove-validators", "remove the old validators from the set, one at a time", "both",
                  "the authority set no longer holds them and finality advances without them",
                  signs=("validatorSet.removeValidator (sudo), for each old validator",), asks_word=True))
    return s


@dataclass
class MovePlan:
    deployment: str
    direction: str
    old: Side
    new: Side
    steps: list[Step]
    checks: list[Check] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    runnable: bool = True                          # False: shown, but `move` refuses it (and says why)

    def agreement(self) -> dict:
        """What the person agrees to: the deployment, the direction and the two sides (`Side.identity`).
        Its fingerprint is how a resumed move knows it is the agreed one. It leaves out the step list and
        anything a step changes, so running `prepare` does not make the move a different one."""
        return {"format": FORMAT, "deployment": self.deployment, "direction": self.direction,
                "old": self.old.identity(), "new": self.new.identity()}

    def plan(self) -> dict:
        """The steps, fixed in the journal when the move is created; a resumed move runs these."""
        return {"steps": [st.as_dict() for st in self.steps]}

    @property
    def ready(self) -> bool:
        return self.runnable and doctor.ok(self.checks)

    def as_json(self) -> dict:
        from .journal import fingerprint
        agreement = self.agreement()
        return {**agreement, **self.plan(), "fingerprint": fingerprint(agreement),
                "sides": {"old": self.old.describe(), "new": self.new.describe()}, "ready": self.ready,
                "runnable": self.runnable, "notes": list(self.notes),
                "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail, "required": c.required}
                           for c in self.checks]}

    def render(self) -> str:
        lines = [f"Move plan for {self.deployment}: {self.direction}",
                 f"  old side  {self.old.name} ({self.old.where}) — chain {self.old.chain.rpc}, "
                 f"store {self.old.store.endpoint}/{self.old.store.bucket}",
                 f"  new side  {self.new.name} ({self.new.where}) — chain {self.new.chain.rpc}, "
                 f"store {self.new.store.endpoint}/{self.new.store.bucket}", "", "Preflight:"]
        for c in self.checks:
            mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
            lines.append(f"  {mark}  {c.name:<26} {c.detail}")
        lines += ["", "Steps:"]
        for i, st in enumerate(self.steps, 1):
            lines.append(f"  {i:>2}. {st.name:<18} {st.title}")
            lines.append(f"      checks: {st.checks}")
            if st.asks_phrase:
                lines.append("      asks for your recovery words at a hidden prompt (never stored, never carried)")
            for w in st.signs:
                lines.append(f"      signs on chain, on your word: {w}")
            if st.asks_word and not st.signs:
                lines.append("      waits for your word before it acts")
        lines += ["", "While it runs:",
                  "  - the archive keeps working; only the switch-over pauses new filings, briefly; reads go on",
                  f"  - from add-validator to remove-validators, {finality(2)['line']}",
                  "  - an interrupted move continues with the same `arann move` command",
                  "  - nothing on the old side is deleted; `arann retire` does that later, on your word"]
        for n in self.notes:
            lines.append(f"  note: {n}")
        lines.append("")
        if not self.runnable:
            lines.append("This plan cannot run yet (see the notes).")
        elif self.ready:
            lines.append("Ready. Nothing has changed. To start it: arann move with the same arguments.")
        else:
            lines.append("Not ready — fix the FAIL lines above. Nothing has changed.")
        return "\n".join(lines)


# ---- preflight (read-only) ---------------------------------------------------------------------------

Rpc = Callable[[str, str, Optional[list]], object]


def _default_rpc(url: str, method: str, params: Optional[list] = None) -> object:
    from .chain import rpc
    return rpc(url, method, params)


def spec_facts(path: Optional[Path]) -> tuple[Optional[dict], str]:
    """(facts, problem) about a raw chainspec file: its name and id, and that it is raw."""
    from .side import SideError, read_spec
    if path is None:
        return None, "the side names no raw chainspec (spec.chain.spec)"
    try:
        spec = json.loads(read_spec(path))
    except SideError as e:
        return None, str(e)
    except ValueError:
        return None, f"{path} is not JSON"
    if not isinstance(spec, dict) or not isinstance((spec.get("genesis") or {}).get("raw"), dict):
        return None, f"{path} is not a RAW chainspec (it has no genesis.raw)"
    return {"name": spec.get("name"), "id": spec.get("id")}, ""


def check_old_chain(side: Side, rpc: Rpc) -> list[Check]:
    """The old side's chain answers, and is the chain its raw spec describes."""
    out: list[Check] = []
    facts, problem = spec_facts(side.chain.spec)
    out.append(Check("old side's chainspec", facts is not None,
                     problem or f"{side.chain.spec} ({facts['name']})"))
    try:
        name = rpc(side.chain.rpc_http, "system_chain", None)
        genesis = rpc(side.chain.rpc_http, "chain_getBlockHash", [0])
    except Exception as e:  # noqa: BLE001 — unreachable is a preflight result, not a crash
        out.append(Check("old side's chain", False, f"no answer on {side.chain.rpc} ({e}) — is the tunnel open?"))
        return out
    same = facts is None or facts.get("name") == name
    out.append(Check("old side's chain", same, f"{name}, genesis {str(genesis)[:18]}…" if same else
                     f"the chain answering is {name!r} but the chainspec is {facts.get('name')!r}"))
    if side.chain.p2p is None:
        out.append(Check("old side's p2p address", False,
                         "the side names no p2p address (spec.chain.p2p) for the new node to sync from"))
    return out


def check_archive(deployment: str, old: Side, *, rpc=None) -> list[Check]:
    """The archive's founding record travels with the side (public facts), and the archive keeps its own
    name here: MNEM_CHAIN_NAME is `{deployment}`, the host of every permalink (`<name>.local`)."""
    from .side import SideError, read_founding
    out = []
    try:
        rec = read_founding(old.founding)
    except SideError as e:
        out.append(Check("old side's founding record", False, str(e)))
        rec = None
    else:
        genesis = None
        if rpc is not None:
            try:
                genesis = rpc(old.chain.rpc_http, "chain_getBlockHash", [0])
            except Exception:  # noqa: BLE001 — unreachable is reported by the chain check
                genesis = None
        if genesis and rec.get("genesis") != genesis:
            out.append(Check("old side's founding record", False,
                             f"it is the record of chain {rec.get('genesis')}, not of the chain answering ({genesis})"))
        else:
            out.append(Check("old side's founding record", True,
                             f"custodian {rec['custodian_addr']}, principal book channel "
                             f"{rec['books']['custodian']['inv_cid']}"))
    facts, _ = spec_facts(old.chain.spec)
    name = (rec or {}).get("deployment") or (facts or {}).get("name")
    if name:
        out.append(Check("archive name", name == deployment,
                         f"{deployment}" if name == deployment else
                         f"this archive is called {name!r}; move it into a deployment of that name, so its "
                         f"permalinks ({name}.local) and its vault seat stay the same"))
    return out


def check_new_local(m: Manifest, *, exists: bool, in_use=None, free_bytes=None) -> list[Check]:
    """The new side is this machine: free for a new archive, and able to run it."""
    out: list[Check] = []
    held = [p for p in (m.data / "chain" / "spec.raw.json", m.data / "founding.json") if p.exists()]
    out.append(Check("new side is empty", not held,
                     "no archive here yet" if not held else
                     f"{m.deployment} already holds an archive ({', '.join(p.name for p in held)}) — "
                     f"a move needs a new, empty deployment name"))
    kw = {}
    if in_use is not None:
        kw["in_use"] = in_use
    if free_bytes is not None:
        kw["free_bytes"] = free_bytes
    for c in doctor.run(m, **kw):
        if c.name == "tool metarium-node":
            c = Check(c.name, c.ok, c.detail if c.ok else
                      f"{c.detail}; the new node needs it (until releases exist: arann adopt)", required=True)
        out.append(c)
    if not exists:
        out.append(Check("new side's manifest", True,
                         f"none yet; the prepare step writes {m.data / 'arann.yaml'} from the template",
                         required=False))
    return out


def check_vault_location() -> list[Check]:
    """Both homes the new side writes keys into: the operator vault and the key vault ($MNEM_VAULT)."""
    import os

    from content.operator_vault import is_synced_location
    from content.vault import vault_root
    out = []
    for label, root in (("operator vault", os.environ.get("MNEM_OPERATOR_VAULT") or str(Path.home() / ".mnem-vault")),
                        ("key vault", vault_root())):
        synced = is_synced_location(root)
        out.append(Check(f"{label} location", not synced, f"{root}" if not synced else
                         f"{root} is under a cloud-synced folder; the new side's keys must not be written there"))
    return out


def check_side_file(side: Side) -> Check:
    if side.kind != "remote":
        return Check("side file", True, "this machine's manifest")
    found = keyscan.scan_tree(Path(side.origin))
    return Check("side file", not found, f"{side.origin}: names places only" if not found else
                 "; ".join(str(f) for f in found))


def plan_move(*, deployment: str, local: Side, remote: Side, from_remote: bool, manifest: Manifest,
              manifest_exists: bool, rpc: Rpc = _default_rpc, in_use=None, free_bytes=None) -> MovePlan:
    """Build the plan and its preflight. Reads only; writes nothing."""
    if from_remote:
        direction = "gcp-to-local" if remote.where == "gcp" else "network-to-local"
        old, new = remote, local
    else:
        if remote.where == "local-network":
            raise PlanError("to move this archive to another machine, run the move ON that machine: "
                            "`arann plan-move <deployment> --from <a side file for this machine>` (see the "
                            "mnem-arann skill, 'I got a new laptop')")
        direction = "local-to-gcp"
        old, new = local, remote
    # prepare whenever the archive comes here: a manifest alone (`arann init`, or kept by an abandoned move)
    # is no joined node, and the steps are fixed when the move is agreed (each part of prepare is idempotent)
    steps = steps_for(direction, ranges=bool(old.chain.ranges), prepare=from_remote)
    plan = MovePlan(deployment=deployment, direction=direction, old=old, new=new, steps=steps)
    plan.checks.append(check_side_file(remote))
    plan.checks.extend(check_old_chain(old, rpc) if from_remote else _check_local_old(manifest, rpc))
    if from_remote:
        plan.checks.extend(check_new_local(manifest, exists=manifest_exists, in_use=in_use,
                                           free_bytes=free_bytes))
        plan.checks.extend(check_archive(deployment, old, rpc=rpc))
        plan.checks.extend(check_vault_location())
    else:
        plan.runnable = False
        plan.notes.append("making and driving a GCP side is plan step A7, which is not built yet. This plan "
                          "shows the steps a move to GCP will take; `arann move` refuses it until A7 lands.")
    if old.chain.ranges:
        plan.notes.append(f"the new node is seeded from the finalized block ranges at {old.chain.ranges}, "
                          f"then syncs the rest from the old node")
    plan.notes.append("checked when the move runs, not here: the p2p peer through the tunnel (link step) and "
                      "reading the old store (content step)")
    plan.notes.append(f"this machine: {host_platform()}, {shutil.disk_usage(Path.home()).free / 1e9:.0f} GB free; "
                      f"the content's size is measured when the copy starts")
    return plan


def _check_local_old(m: Manifest, rpc: Rpc) -> list[Check]:
    from . import chain as ch
    from .found import Places
    out = [Check("this archive is founded", bool(Places(m.data).record()),
                 "founded" if Places(m.data).record() else f"{m.deployment} is not founded; nothing to move")]
    paths = ch.Paths(m.data / "chain")
    url = (m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944").replace("ws://", "http://", 1)
           .replace("wss://", "https://", 1))
    try:
        genesis = rpc(url, "chain_getBlockHash", [0])
    except Exception as e:  # noqa: BLE001
        out.append(Check("this archive's chain", False, f"not answering ({e}) — arann up {m.deployment}"))
        return out
    known = ch.recorded_genesis(paths)
    out.append(Check("this archive's chain", known == genesis,
                     f"genesis {str(genesis)[:18]}…" if known == genesis else
                     f"the chain answering has genesis {genesis}, not the recorded {known}"))
    return out

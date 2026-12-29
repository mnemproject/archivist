"""A chain upgrade from beginning to end, in the two steps the checklist's page shows.

  prepare   build the node and runtime from the Metarium commit the release pins (nodebuild), try the runtime on a copy
            of the chain (chainrehearsal), and file the source, the runtime and the record in the chain's own two books.
            The chain keeps running and is not changed. It may start by itself, as every other check does.
  upgrade   ONE click of the person, held to exactly what was prepared: the node's program first (chainnode, which can
            go back), then the rules (chainenact, the one signature, which cannot), then the end of the record.

Where it is: `$data/chain/upgrade.json`, written after each step that holds. Every step is safe to do again, so a run
that was cut off anywhere is finished by running it again. Only an archive with ONE key (custodian and sudo, on Google
Cloud) and the chain's own books is upgraded from here; any other signs with its own words in a terminal.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import chainenact as ce, chainnode as cn, chainrehearsal as cr, journal as jr, nodebuild as nb
from .chainfile import ChainFileError, NotAsFiled
from .keys import SINGLE

FORMAT = "arann-chain-upgrade/1"
STATE, TRIAL = "upgrade.json", "trial.json"
PREPARE, UPGRADE = "prepare", "upgrade"
PREPARED, MOVED, ENACTED, DONE = "prepared", "node moved", "enacted", "done"
Say = Callable[[str], None]

_MAKES = {
    PREPARE: ["a temporary computer in your Google project that builds the new version, deleted afterwards",
              "a trial of the new version on a copy of your chain",
              "the source, the new version and their record, in your archive's own books"],
    UPGRADE: ["the node's new program, after a snapshot of its disk", "new rules on your chain, for good"],
}
_INTERRUPTS = {PREPARE: "Your chain keeps running and is not changed.",
               UPGRADE: "Your chain pauses for a few minutes while its program is replaced. Nothing is lost."}


class ChainUpgradeError(RuntimeError):
    """In plain words, with what is true of the chain now."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def begun(root: Path) -> Optional[dict]:
    """The upgrade of the chain that has begun and not ended, or None: cut off in the middle of the move (moving.json), or
    between the move and its note here, too."""
    st = read(root)
    if st and (st["step"] in (MOVED, ENACTED) or st["step"] == PREPARED and (
            _moving(root) or (cn.running(root) or {}).get("commit") == st["to"])):
        return st
    return None


def read(root: Path) -> Optional[dict]:
    """The upgrade under way or last done. None: there never was one."""
    path = Path(root) / STATE
    try:
        body = json.loads(path.read_text())
        if not isinstance(body, dict) or body.get("format") != FORMAT or body.get("step") not in (PREPARED, MOVED, ENACTED, DONE):
            raise ValueError("another format")
        return body
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise ChainUpgradeError(f"cannot read {path} ({e}); nothing was changed") from None


def _write(root: Path, st: dict, **new) -> dict:
    st = {**st, **new, "at": _now()}
    jr._write_atomic(Path(root) / STATE, st)
    return st


def _moving(root: Path) -> bool:
    """Was a move of the node's program cut off, or did going back fail? Then only `chainnode.move` knows what to do."""
    return (Path(root) / cn.MOVING).exists()


def commit_now(root: Path, said: str) -> str:
    """The Metarium commit the chain runs: what the last move left, else what the release check read."""
    return (cn.running(root) or {}).get("commit") or said


def can(a: Any) -> bool:
    """Is this archive's key here to sign it, and has it books to file it in?"""
    f = a.founding or {}
    return f.get("authority") == SINGLE and set(f.get("chain_books") or {}) >= {"code", "data"}


@dataclasses.dataclass
class Tools:
    """What touches Google, the chain and the books, for one archive. Tests give doubles."""
    m: Any
    look: Callable[[], cn.Live]
    code: Callable[[], str]
    state: Callable[[], "tuple[dict, str]"]
    build: Callable[[str, str, Say], nb.Job]                    # (commit, chain name)
    attempt: Callable[[nb.Job, str, Say], dict]                 # (build, the copy's raw spec) -> the rehearsal's report
    node: cn.Node
    run: Callable
    filing: Any                                                 # `Filing`
    signers: Callable
    sleep: Callable[[float], None]
    clock: Callable[[], float]


class Upgrade:
    """`Seams.chain`: the mover behind the chain-upgrade row."""

    def __init__(self, tools: Optional[Callable[[Any], Tools]] = None):
        self.tools = tools or live_tools

    can = staticmethod(can)

    # -- what the page shows: quick, no network ------------------------------------------------------------------------
    def offer(self, a: Any, cu: Optional[dict]) -> Optional[dict]:
        """{stage, version, latest, plan, makes, reversible, interrupts}, or None when there is nothing to do here.
        `cu`: what the last release check said ({from, to, known_older})."""
        if not can(a):
            return None
        root = Path(a.data) / "chain"
        st = begun(root)
        if st:                                                   # it is finished before any newer one is looked at
            return self._offer(UPGRADE, st, a)
        st = read(root)
        if not isinstance(cu, dict) or not (nb._COMMIT.fullmatch(str(cu.get("to"))) and cu.get("from")):
            return None
        have = commit_now(root, str(cu["from"]))
        if have == cu["to"] or cu.get("known_older") is not True:   # never to a version that may be older than the chain's
            return None
        if st and st["step"] == PREPARED and st["to"] == cu["to"]:
            return self._offer(UPGRADE, st, a)
        return self._offer(PREPARE, {"from": have, "to": cu["to"]}, a)

    def _offer(self, stage: str, st: dict, a: Any) -> dict:
        r = st.get("runtime") or {}
        words = ([f"version {r['was']}", f"version {r['spec_version']}"] if r and r["spec_version"] != r["was"]
                 else [str(st["from"])[:12], str(st["to"])[:12]])
        agreed = [stage, a.settings.project, st["to"]] + ([st["build"], st["node_sha256"], r] if stage == UPGRADE else [])
        makes = _MAKES[stage] if stage == PREPARE or r["spec_version"] != r["was"] else _MAKES[stage][:1]
        return {"stage": stage, "version": words[0], "latest": words[1], "plan": jr.fingerprint(agreed)[:16],
                "makes": list(makes), "reversible": stage == PREPARE, "interrupts": _INTERRUPTS[stage], "to": st["to"]}

    def update(self, a: Any, row: Any, say: Say, *, offer: dict) -> str:
        """Do the step that was offered. Returns what is true now, for Recent activity."""
        t, root = self.tools(a), Path(a.data) / "chain"
        try:
            return (self._prepare if offer["stage"] == PREPARE else self._upgrade)(t, a, root, offer["to"], say)
        except (cn.ChainNodeError, ChainUpgradeError, ce.EnactError, ChainFileError, cr.RehearsalError, nb.BuildFailed) as e:
            said = str(e).rstrip(". ")
            raise ChainUpgradeError(f"{said}. {self._stands(root, offer['stage'], e)}") from None

    @staticmethod
    def _stands(root: Path, stage: str, e: Exception) -> str:
        """What the chain runs now, from what is written down, never from what was meant to happen."""
        if _moving(root):
            return "The node was being given its new program: choose Try again, which finishes that first."
        st = read(root) or {}
        if stage == PREPARE or st.get("step") in (None, PREPARED, DONE):
            return "Your chain runs as it did before."
        if st["step"] == ENACTED:
            return "The new version is on your chain; only the end of its record is still to be written."
        if getattr(e, "landed", False) is False:
            return "Your chain runs its old rules, on the new program."
        return "Choose Try again: it looks at your chain before it does anything."

    def rollback(self, a: Any, row: Any, back: dict, say: Say) -> None:
        raise ChainUpgradeError("a chain upgrade cannot be taken back")

    # -- prepare ---------------------------------------------------------------------------------------------------------
    def _prepare(self, t: Tools, a: Any, root: Path, commit: str, say: Say) -> str:
        now = self._look(t, a)
        say("building the new version on a temporary computer; this takes about an hour")
        job = t.build(commit, now.spec_name, say)
        at, rec = nb.folder(t.m.data, job.id), nb.record(t.m.data, job)
        kind = cn.direction(rec, now)
        has = t.code()
        # the same rules' number: only the program moves, so the copy keeps the rules the chain has
        new = (at / nb.WASM).read_bytes() if kind == "runtime" else None
        trial = self._trial(t, root, [job.id, has, kind], new, say)
        say("trying the new version on the copy")
        try:
            proof = cr.judge(t.attempt(job, trial["spec"], say), trial["counts"], spec_name=now.spec_name,
                             spec_version=rec["spec_version"])
        except (cr.RehearsalError, nb.BuildFailed):
            (root / TRIAL).unlink(missing_ok=True)               # it ended, badly: the next one copies the chain again
            raise
        blake2 = has if new is None else "0x" + hashlib.blake2b(new, digest_size=32).hexdigest()
        runtime = {"blake2": blake2, "spec_name": now.spec_name,
                   "spec_version": rec["spec_version"], "genesis": now.genesis, "was": now.spec_version}
        st = {"format": FORMAT, "from": commit_now(root, (nb.chain_build(root) or {}).get("commit") or "unknown"),
              "to": commit, "build": job.id, "node": f"{job.prefix}/node", "node_sha256": rec["files"]["node"]["sha256"],
              "runtime": runtime, "rehearsal": proof}
        say("filing the source, the new version and the record in your archive's own books")
        st["filed"] = t.filing.prepare(st, at, rec, signer=self._signer(t), say=say)
        _write(root, st, step=PREPARED)
        (root / TRIAL).unlink(missing_ok=True)
        return "Chain upgrade ready: built, tried on a copy of your chain, and filed"

    @staticmethod
    def _trial(t: Tools, root: Path, of: list, wasm: Optional[bytes], say: Say) -> dict:
        """{of, spec, counts}: the copy to try, kept until the trial ends. A trial that was cut off goes on with ITS copy:
        its VM job is known by it, and an active chain is never the same twice."""
        path = root / TRIAL
        try:
            kept = json.loads(path.read_text())
            if kept["of"] == of and isinstance(kept["spec"], str) and isinstance(kept["counts"], dict):
                return kept
        except (OSError, ValueError, KeyError, TypeError):
            pass
        say("reading your chain, to try the new version on a copy of it")
        live, _ = t.state()
        wasm = bytes.fromhex(live[cr.CODE][2:]) if wasm is None else wasm
        spec = json.dumps(cr.make_copy(live, json.loads((root / "spec.raw.json").read_text()), wasm))
        body = {"of": of, "spec": spec, "counts": cr.counts(live)}
        jr._write_atomic(path, body)
        return body

    # -- upgrade ---------------------------------------------------------------------------------------------------------
    def _upgrade(self, t: Tools, a: Any, root: Path, commit: str, say: Say) -> str:
        st = read(root)
        if not st or st["to"] != commit or st["step"] == DONE:
            raise ChainUpgradeError("there is no prepared upgrade here. Nothing was changed")
        job = next((j for j in nb.jobs(t.m.data) if j.id == st["build"]), None)
        if job is None:
            raise ChainUpgradeError("the build this upgrade was prepared from is not on this computer. Nothing was changed")
        r = ce.Runtime(wasm=nb.folder(t.m.data, job.id) / nb.WASM, **st["runtime"])
        rules = r.spec_version != r.was
        if st["step"] == PREPARED:
            # cut off in the move, the chain may be down: end that first. Cut off right after it, the node runs the new
            # program already: only `move` (which then just looks) and the step after it, which asks the books itself
            if not begun(root):
                self._still(t, a, root, r)
                nb.ensure(t.m.data, job, nb.FILES["build"], run=t.run)
                try:
                    t.filing.check(st, signer=self._signer(t))   # filed BEFORE anything of the chain is touched
                except NotAsFiled as e:
                    (root / STATE).unlink()                      # another source was filed since: prepared again, it is right
                    raise ChainUpgradeError(f"{e}. It has to be prepared again") from None
            cn.move(root, t.node, cn.Program(st["node"], st["node_sha256"]), build=job.id, commit=commit, look=t.look,
                    run=t.run, say=say, sleep=t.sleep, clock=t.clock)
            st = _write(root, st, step=MOVED)
        if st["step"] == MOVED:
            did: dict = {}
            if rules:
                if t.code() != r.blake2:
                    self._still(t, a, root, r)
                    st = self._filed_again(t, root, st, job, say)
                nb.ensure(t.m.data, job, nb.FILES["build"], run=t.run)
                say("putting the new rules on your chain")
                did = ce.enact(t.m, r, filed=lambda: t.filing.check(st, signer=self._signer(t)), look=t.look, code=t.code, say=say,
                               signers=t.signers, sleep=t.sleep, clock=t.clock)
            st = _write(root, st, step=ENACTED, enacted=did)
        say("finishing the record in your archive's own book")
        live = self._look(t, a)
        t.filing.done(st, height=live.finalized, signer=self._signer(t), say=say)
        _write(root, st, step=DONE)
        return (f"Your chain moved from version {r.was} to {r.spec_version}" if rules
                else "Your chain's node runs its new program")

    def _filed_again(self, t: Tools, root: Path, st: dict, job: nb.Job, say: Say) -> dict:
        """The node has moved, so preparing from the start is no way out any more. When the books hold something else since
        (another source was filed), the very same source and runtime are filed again; the signature then asks once more."""
        try:
            t.filing.check(st, signer=self._signer(t))
            return st
        except NotAsFiled:
            say("filing this version in your archive's own books again: something else was filed since")
        got = t.filing.prepare(st, nb.folder(t.m.data, job.id), nb.record(t.m.data, job), signer=self._signer(t), say=say)
        return _write(root, st, filed=got)

    # -- small things ----------------------------------------------------------------------------------------------------
    @staticmethod
    def _look(t: Tools, a: Any) -> cn.Live:
        try:
            now = t.look()
        except Exception as e:  # noqa: BLE001 — every way of not answering is the same here
            raise ChainUpgradeError(f"your chain does not answer from this computer ({type(e).__name__}). Start the "
                                    f"connection with: arann up {t.m.deployment}") from None
        if now.genesis != a.founding.get("genesis"):
            raise ChainUpgradeError(f"what answers on this computer is another chain, not {t.m.deployment}'s. Start its "
                                    f"connection with: arann up {t.m.deployment}")
        return now

    def _still(self, t: Tools, a: Any, root: Path, r: ce.Runtime) -> None:
        """The chain is the one this was prepared for, as it was then. Else it is prepared again, for the chain as it is."""
        now = self._look(t, a)
        if (now.genesis, now.spec_name, now.spec_version) != (r.genesis, r.spec_name, r.was):
            (root / STATE).unlink()
            raise ChainUpgradeError(f"this upgrade was prepared for your chain at version {r.was}, and it runs "
                                    f"{now.spec_version} now, so it has to be prepared again")

    @staticmethod
    def _signer(t: Tools) -> Any:
        (_role, kp), = t.signers(t.m, "").values()
        return kp


def live_tools(a: Any) -> Tools:
    """The real ones: this person's gcloud, their chain through this machine's tunnel, their archive's books."""
    import time

    from . import chain, cli, gcpapply, gcprender as gr
    m, s = a.manifest, a.settings
    url, n = cli.chain_rpc(m), gr.names(a.name, s)

    def apply(say: Say) -> Callable:
        return lambda p, builder=None: gcpapply.Apply(p, data=m.data, chain_root=m.data / "chain", ask=lambda _t: True, say=say,
                                                      run=gcpapply.gcloud, builder=builder, chain_where="gcp")

    def build(commit: str, name: str, say: Say) -> nb.Job:
        job = nb.build_job(m.data, s, deployment=m.deployment, commit=commit, spec_name=name)
        return nb.run_job(m, job, apply=apply(say), say=say)

    def attempt(job: nb.Job, spec: str, say: Say) -> dict:
        trial = nb.run_job(m, nb.raw_job(m.data, job, spec, "try"), apply=apply(say), spec=spec, say=say)
        return json.loads((nb.folder(m.data, trial.id) / "rehearsal.json").read_text())
    return Tools(m=m, look=lambda: cn.live(url), code=lambda: ce.code_hash(url), state=lambda: cr.read_state(url),
                 build=build, attempt=attempt, run=gcpapply.gcloud, filing=Filing(a), signers=ce.vault_signers,
                 node=cn.Node(vm=n["node"], disk=n["chain_disk"], zone=s.node_zone, project=s.project),
                 sleep=time.sleep, clock=time.monotonic)


class Filing:
    """The chain's own two books, as the two steps use them (arann/chainfile.py). Every write looks first."""

    def __init__(self, a: Any):
        self.a, self.data = a, Path(a.data)

    def _books(self, signer: Any) -> Any:
        from .chainfile import Books
        from .gcprender import names
        return Books(self.a.founding, signer=signer, rpc=self.a.manifest.exports.get("MNEM_RPC", "ws://127.0.0.1:9944"),
                     store=f"gs://{names(self.a.name, self.a.settings)['content']}")

    def prepare(self, st: dict, at: Path, rec: dict, *, signer: Any, say: Say) -> dict:
        """The source first (after the source the chain began with, in an empty book), then the runtime and its record.
        Returns {source, stem}: the source's commit in the book, and the record's name (None: no new rules to file)."""
        from . import chainfile as cf
        r = st["runtime"]
        with self._books(signer) as books:
            code = books.open("code", shallow=False)
            cf.file_first(code, get=cf.genesis_build(self.data), signer=signer, now=_now(), say=say)
            src = cf.file_source(code, at / cf.TARBALL, commit=st["to"], record=rec, signer=signer, now=_now(), say=say)
            if r["spec_version"] == r["was"]:
                return {"source": src["commit_kuri"], "stem": None}
            got = cf.file_runtime(books.open("data"), build_dir=at, build_record=rec, rehearsal=st["rehearsal"],
                                  chain=r["spec_name"], genesis=r["genesis"], was=r["was"], code_book=books.uuid("code"),
                                  source_commit_kuri=src["commit_kuri"], signer=signer, now=_now(), say=say)
        return {"source": src["commit_kuri"], "stem": got["stem"]}

    def check(self, st: dict, *, signer: Any) -> None:
        """Raises unless exactly this is filed, read again from the chain now."""
        from . import chainfile as cf
        r = st["runtime"]
        with self._books(signer) as books:
            code = books.open("code", shallow=True)
            if r["spec_version"] != r["was"]:
                cf.require_filed(books.open("data"), code, spec=r["spec_version"], blake2=r["blake2"],
                                 chain=r["spec_name"], genesis=r["genesis"], commit=st["to"])
            elif (cf.source_head(code) or {}).get("commit") != st["to"]:
                raise cf.NotAsFiled("the source of this program is not the head of your chain's code book")

    def done(self, st: dict, *, height: int, signer: Any, say: Say) -> None:
        from . import chainfile as cf
        if st["filed"]["stem"] is None:
            return
        with self._books(signer) as books:
            cf.file_done(books.open("data"), stem=st["filed"]["stem"], act=st["enacted"], signer=signer, now=_now(), say=say,
                         enacted={"finalized": height, "node": st["node"], "node_sha256": st["node_sha256"]})

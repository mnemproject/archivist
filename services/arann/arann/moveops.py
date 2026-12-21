"""The steps of a move whose NEW side is this machine (A8.6b, docs/arann-move-build-plan.md §3): from GCP
(gcp-to-local) or from another machine on the local network (network-to-local, run on the new laptop).
Each step is `move.MoveOps`'s method of the same name, idempotent, over the pieces A8.1–A8.5 built:

  prepare            the deployment's manifest (its own port block, as `arann init`), the archive's founding
                     record adopted FIRST (so the console never takes the node for someone else's), then the
                     joined node's folder (`joinnode.prepare`, the raw spec verbatim) and its bootnode
  link               the old node answers, on the raw spec's chain, and its p2p address resolves; the old
                     store answers
  import-ranges      the old side's finalized block ranges (a folder here) into the node's database
  sync               the object store, Datastore and the node up (everything else paused), and the node in
                     the old one's chain, caught up (`joinnode.sync_check`)
  content            the whole bucket copied and checked (`contentsync.live_sync`)
  rekey              the words (asked here, once), checked; keystore for the next free validator node,
                     keyring from escrow, vault seat (`newside.rekey`); the node restarted as a validator
  add-validator      fund, setKeys, addValidator, each batch on the person's word; then it authors
  mirror             index and media up (the processor, and the watcher behind it, stay paused); the index
                     re-projected from the chain's roots and checked
  delta              another copy until settled
  switch-over        `switchover.switch_over` with this side's parts; the OLD side's pause and stop are the
                     person's steps there (the exact commands shown; arann waits for their word)
  remove-validators  the old validators out, one at a time, each waited for until it has left

`arann move --abandon` (before the switch-over): the new validator out, this side's half-made state
discarded (its node, store, Datastore and media folders, the founding record and the index database; the
move's journal, the vault and the keyring are kept). `arann retire`: the old side is not on this machine,
so it shows what is left there and what to run; it removes nothing here.

The words live only in this process: they sign the chain writes and the index's re-projection (the
custodian, derived from them) and are never written.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable, Optional

from . import chain as ch
from . import contentsync as cs
from . import handover as ho
from . import joinnode, keys, promote
from . import move as mv
from . import newside
from . import switchover as so
from .manifest import Manifest
from .side import Side

#: what runs while the new side syncs and copies: its store, Datastore and node
SYNC_SERVICES = ("object-store", "datastore", "chain")
#: held back until the switch-over: one processor per archive (the watcher depends on it)
#: (the intake too: a join answered on one side must not be answered again on the other)
WRITERS = ("processor", "intake", "toolbox")
#: the folders a move makes on this side (discarded by --abandon); never `arann/` (the journal)
MADE = ("chain", "object-store", "datastore", "media-store")
SYNC_TIMEOUT = 6 * 3600.0
CHAIN_TIMEOUT = 1800.0


class HereOps:
    """The new side on this machine. Everything outside it (the RPC, the service backend, the stores, the
    chain client, the index pusher) is passed in or built from the manifest, so tests stand in for each."""

    def __init__(self, m: Manifest, old: Side, *, journal_dir: Path, backend: Any, say=print,
                 rpc: Callable = ch.rpc, up: Optional[Callable] = None, stores: Optional[Callable] = None,
                 chain_ops: Optional[Callable] = None, mnembook: Optional[Callable] = None,
                 pusher: Optional[Callable] = None, drill: Optional[Callable] = None,
                 wait: Callable = ho.wait_for, node_bin: Optional[Path] = None,
                 init: Optional[Callable[[], Manifest]] = None):
        self.m, self.old, self.dir, self.backend, self.say = m, old, Path(journal_dir), backend, say
        self.rpc = rpc
        self._up = up
        self._stores = stores
        self._chain_ops = chain_ops or (lambda url: ho.SubstrateChain(url))
        self._mnembook = mnembook
        self._pusher = pusher
        self._drill = drill
        self.wait = wait
        self._node_bin = node_bin
        self._init = init
        self._checked: Optional[str] = None

    # ---- places ------------------------------------------------------------------------------------

    @property
    def root(self) -> Path:
        return self.m.data / "chain"

    @property
    def rpc_ws(self) -> str:
        return self.m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")

    @property
    def rpc_http(self) -> str:
        return self.rpc_ws.replace("ws://", "http://", 1).replace("wss://", "https://", 1)

    def url(self, service: str) -> str:
        return f"http://127.0.0.1:{self.m.service(service).ports[0]}"

    def node_bin(self) -> Path:
        if self._node_bin:
            return self._node_bin
        from .manifest import host_platform
        from .toolchain import is_installed, tool_bin
        tool = self.m.toolchain["metarium-node"]
        if not is_installed(self.m.tools_dir, tool, host_platform()):
            raise mv.MoveError(f"the Metarium node is not installed here yet: arann fetch {self.m.deployment} "
                               f"(or arann adopt {self.m.deployment} metarium-node <a built node>)")
        return tool_bin(self.m.tools_dir, tool, host_platform())

    def stores(self) -> tuple[Any, Any]:
        """(old store, new store) clients."""
        if self._stores:
            return self._stores()
        new_end = Side(kind="local", name=self.m.deployment, where="this-machine", chain=self.old.chain,
                       store=cs_store_end(self.m), origin="")
        return cs.side_store(self.old), cs.side_store(new_end)

    def copy_log(self) -> cs.CopyLog:
        from .found import bucket_for
        return cs.CopyLog(self.dir / "copied.log",
                          target=f"{self.m.exports.get('STORAGE_EMULATOR_HOST', '')}/{bucket_for(self.m.deployment)}")

    def gated(self):
        """The backup gate held shared (as `arann up` holds it) around a step that stops the chain and writes
        chain/: a data backup neither copies it half-written nor runs under it. Refused during a data copy."""
        import contextlib

        from . import backup as bk

        @contextlib.contextmanager
        def held():
            try:
                gate = bk.enter_gate(self.m.data)
            except bk.BackupError as e:
                raise mv.MoveError(f"{e}; the move goes on when you run it again after the backup") from None
            try:
                yield
            finally:
                gate.release()
        return held()

    def start(self, *, hold: tuple[str, ...], why: str) -> dict:
        """Bring this side up with `hold` paused (and everything not in `hold` free to start). Like `arann up`,
        it holds the backup gate for its whole run, so it never starts a service under a backup's data copy."""
        from . import backup as bk
        try:
            gate = bk.enter_gate(self.m.data)
        except bk.BackupError as e:
            raise mv.MoveError(f"{e}; the move goes on when you run it again after the backup") from None
        try:
            for svc in self.m.local_services():
                if svc.name in hold:
                    so.pause(self.m.data, svc.name, why=why,
                             stop=lambda n=svc.name: self.backend.stop(_label(self.m, n)))
                else:
                    so.resume(self.m.data, svc.name)
            if self._up:
                return self._up(self.m, self.backend) or {}
            from . import controller
            r = controller.up(self.m, self.backend, say=self.say)
            return {"started": sorted(r.started) if hasattr(r, "started") else [], "waiting": sorted(r.waiting)}
        finally:
            gate.release()

    def words(self, ctx: mv.Ctx) -> str:
        """The words, checked against this archive (its founding record and the chain's sudo) the first time a step needs them in this run. Another archive's words never sign, never
        pick a validator node and never re-project the index."""
        phrase = ctx.phrase()
        if self._checked != phrase:
            from . import found as fnd
            record = fnd.Places(self.m.data).record()
            if not record:
                # only an abandon killed after its discard gets here: the chain's sudo is all there is
                if keys.derive(phrase).sudo_address != self.chain(fallback=True).sudo_key():
                    raise mv.MoveError("those words are not this chain's: their sudo is not the chain's sudo")
                self._checked = phrase
                return phrase
            try:
                # the chain's sudo through the new node (the old one may be stopped after the switch-over),
                # or through the old node while the new one is down
                newside.check_words(record, phrase, chain_sudo=self.chain(fallback=True).sudo_key())
            except newside.NewSideError as e:
                raise mv.MoveError(str(e)) from None
            self._checked = phrase
        return phrase

    def chain(self, *, fallback: bool = False):
        """The chain through the new node; with `fallback`, through the old one when the new node is down
        (abandon must be able to take the new validator out even then)."""
        try:
            return self._chain_ops(self.rpc_ws)
        except Exception:  # noqa: BLE001
            if not fallback:
                raise
            return self._chain_ops(self.old.chain.rpc)

    def started(self, out: dict, need: tuple[str, ...]) -> dict:
        waiting = [n for n in need if n in (out.get("waiting") or [])]
        if waiting:
            raise mv.MoveError(f"{', '.join(waiting)} did not start on this side (see `arann status "
                               f"{self.m.deployment}` and its logs); run `arann move` again once it can")
        return out

    # ---- the steps ---------------------------------------------------------------------------------

    def prepare(self, ctx: mv.Ctx) -> dict:
        from .side import read_founding, read_spec
        if self._init is not None:
            self.m = self._init()                # the manifest, with its own port block (as `arann init`)
        spec_bytes = read_spec(self.old.chain.spec)
        got = _info(self.rpc, self.old.chain.rpc_http)
        with self.gated():                                           # chain/ and the record are written
            newside.adopt_record(data=self.m.data, deployment=self.m.deployment,
                                 old=read_founding(self.old.founding), genesis=got.genesis, rpc_ws=self.rpc_ws,
                                 moved_from=self.old.name)
            rec = joinnode.prepare(node_bin=self.node_bin(), root=self.root, spec_bytes=spec_bytes,
                                   genesis=got.genesis, sudo=got.sudo)
        return {"genesis": got.genesis, "chain": rec.get("name")}

    def link(self, ctx: mv.Ctx) -> dict:
        import json as _json

        from .side import read_spec
        spec = _json.loads(read_spec(self.old.chain.spec))
        url = self.old.chain.rpc_http
        name, genesis = self.rpc(url, "system_chain"), self.rpc(url, "chain_getBlockHash", [0])
        if name != spec.get("name"):
            raise mv.MoveError(f"the old node at {url} runs {name!r}, not the chainspec's {spec.get('name')!r}")
        recorded = joinnode.record(self.root).get("genesis") if joinnode.is_joined(self.root) else None
        if recorded and recorded != genesis:
            raise mv.MoveError(f"the old node's genesis {genesis} is not the one this node was prepared for")
        if not self.old.chain.p2p:
            raise mv.MoveError("the side names no p2p address for the old node; open the tunnel and add it")
        addr = joinnode.peer_address(self.old.chain.p2p, url, self.rpc)
        with self.gated():                                           # written into chain/
            joinnode.set_bootnodes(self.root, [addr])
        old_store, _ = self.stores()
        old_store.object_exists("arann-move-probe")                  # the old store answers (one small read)
        return {"genesis": genesis, "peer": addr}

    def import_ranges(self, ctx: mv.Ctx) -> dict:
        folder = self.old.chain.ranges or ""
        if folder.startswith("gs://"):
            raise mv.MoveError(f"the ranges are at {folder}; copy them to a folder here (gcloud storage cp -r "
                               f"{folder} <folder>) and name that folder in the side file")
        with self.gated():                                           # no data backup copies chain/ mid-import
            self.backend.stop(_label(self.m, "chain"))               # its database is single-process
            return joinnode.import_ranges(node_bin=self.node_bin(), root=self.root, folder=Path(folder),
                                          genesis=joinnode.record(self.root)["genesis"])

    def sync(self, ctx: mv.Ctx) -> dict:
        others = tuple(s.name for s in self.m.local_services() if s.name not in SYNC_SERVICES)
        self.start(hold=others, why="the move is syncing this side; the switch-over starts it")
        from . import found as fnd
        with fnd.exported(self.m.exports):
            if not self._stores:
                fnd._ensure_bucket(fnd.bucket_for(self.m.deployment))

        def check() -> dict:
            try:
                return joinnode.sync_check(self.rpc_http, self.old.chain.rpc_http, self.rpc)
            except joinnode.NotSynced as e:
                raise ho.NotYet(str(e)) from None
        return self.wait(check, timeout=SYNC_TIMEOUT)

    def content(self, ctx: mv.Ctx) -> dict:
        old, new = self.stores()
        out = cs.live_sync(old, new, self.copy_log(), say=self.say)
        if not out["settled"]:
            raise mv.MoveError("the copy did not settle (the archive kept changing faster than it copied); "
                               "run `arann move` again")
        return {"passes": len(out["passes"]), "settled": True}

    def _validators(self) -> list[str]:
        return self._chain_ops(self.rpc_ws).validators()

    def node_number(self, ctx: mv.Ctx, phrase: str) -> int:
        """The next validator node of these words not in the set yet (saved, so a resume keeps it)."""
        saved = ctx.saved.get("node")
        if saved and ctx.saved.get("validator") == keys.derive(phrase, int(saved)).validator_address:
            return int(saved)
        current = set(self._validators())
        for n in range(2, 64):
            addr = keys.derive(phrase, n).validator_address
            if addr not in current:
                ctx.progress({"node": n, "validator": addr})
                return n
        raise mv.MoveError("no free validator node number below 64")

    def rekey(self, ctx: mv.Ctx) -> dict:
        from .cli import tick_url_for
        hold = tuple(s.name for s in self.m.local_services() if s.name not in SYNC_SERVICES)
        self.started(self.start(hold=hold, why="the move is syncing this side; the switch-over starts it"),
                     ("chain",))                                     # the node up before anything reads it
        phrase = self.words(ctx)
        node = self.node_number(ctx, phrase)
        chain = self.chain()
        rec = joinnode.record(self.root)
        if rec.get("validator_node") not in (None, node):
            raise mv.MoveError(f"this node already holds validator node {rec.get('validator_node')}'s keys")
        # every time, not only the first: each part is skipped or refreshed when done, so a rekey killed
        # after the keystore still writes the keyring, the vault seat and the watchlist on the re-run
        kw = {"drill": self._drill} if self._drill else {}
        with self.gated():                       # the keystore written, the chain stopped and started again
            out = newside.rekey(data=self.m.data, exports=self.m.exports, phrase=phrase, node=node,
                                validators=chain.validators(), chain_sudo=chain.sudo_key(),
                                tick_url=tick_url_for(self.m), say=self.say, **kw)
            self.backend.stop(_label(self.m, "chain"))               # back up with --validator (node_args)
            self.started(self.start(hold=hold, why="the move is syncing this side; the switch-over starts it"),
                         ("chain",))
        return {"node": node, "validator": out.get("validator")}

    def add_validator(self, ctx: mv.Ctx) -> dict:
        node = int(ctx.evidence_of("rekey")["node"])
        phrase = self.words(ctx)
        chain = self.chain()
        check = ho.new_node_ready(rpc_url=self.rpc_http, rpc=self.rpc, chain_root=self.root, node=node)

        def ready() -> dict:
            """Waited for: right after its restart the node is still finding its peers and catching up."""
            def once() -> dict:
                try:
                    return check()
                except ho.ChainError as e:
                    if "keystore" in str(e):              # rekey did not write it: waiting will not help
                        raise
                    raise ho.NotYet(str(e)) from None     # syncing, finding peers, not an authority yet
            return self.wait(once, timeout=CHAIN_TIMEOUT)
        out = promote.add(chain, phrase=phrase, node=node, ask=ctx.ask, ready=ready, say=self.say)
        since = ctx.saved.get("since") or chain.best()
        ctx.progress({"since": since})
        authored = self.wait(lambda: ho.authoring(chain, out, since_block=since - 1), timeout=CHAIN_TIMEOUT)
        return {"node": node, "account": out["account"], "authored": authored,
                "already_on_chain": out["already_on_chain"]}

    # ---- the index ---------------------------------------------------------------------------------

    def _switch(self, ctx: mv.Ctx) -> "Switch":
        return Switch(self, ctx)

    def mirror(self, ctx: mv.Ctx) -> dict:
        self.started(self.start(hold=WRITERS, why="one processor per archive: the old side's runs until the "
                                                   "switch-over"), ("chain", "index", "media"))
        out = so.settle_index(self._switch(ctx), say=self.say)
        return {k: v for k, v in out.items() if k != "roots"}

    def delta(self, ctx: mv.Ctx) -> dict:
        return self.content(ctx)

    def switch_over(self, ctx: mv.Ctx) -> dict:
        st = so.SwitchState(done=dict(ctx.saved.get("parts") or {}))
        st.on_done = lambda _n, _o: ctx.progress({"parts": dict(st.done)})
        so.switch_over(self._switch(ctx), st, say=self.say)
        return {"parts": [p for p in so.ORDER if p in st.done]}

    def remove_validators(self, ctx: mv.Ctx) -> dict:
        phrase = self.words(ctx)
        chain = self.chain()
        keep = [ctx.evidence_of("add-validator")["account"]]
        leaving = {a: k for a, k in ctx.saved.get("leaving") or []}
        leaving.update({v: chain.next_keys(v) for v in chain.validators() if v not in keep and v not in leaving})
        ctx.progress({"leaving": sorted([a, k] for a, k in leaving.items())})

        def wait(v: str) -> None:
            seen: dict = {}
            self.wait(lambda: ho.removed(chain, v, leaving.get(v) or {}, seen=seen), timeout=CHAIN_TIMEOUT)
        out = promote.remove(chain, phrase=phrase, keep=keep, ask=ctx.ask, wait=wait,
                             leaving=sorted(leaving), say=self.say)
        self.say("  the old validators have left. The old node may stop now: on the old side, `arann down "
                 f"{self.m.deployment}` (a laptop) or stop its node (GCP); its data stays until `arann retire`")
        return {"removed": sorted(out["removed"]), "waited": out["waited"], "kept": keep}

    # ---- abandon / retire --------------------------------------------------------------------------

    def remove_new_validator(self, ctx: mv.Ctx) -> dict:
        """Take the new validator out, and do not return until it is gone for good: out of the set, its keys
        gone from both authority sets at the finalized head, and finality moved on without it. Its keys come
        from the words and its node number (never from the chain alone), so a re-run after the removal
        landed, or an add still on its way to finality, is waited for rather than read as "nothing to do"."""
        node = ctx.evidence_of("rekey").get("node") or ctx.evidence_of("add-validator").get("node")
        if not node:
            return {"removed": []}
        phrase = self.words(ctx)
        d = keys.derive(phrase, int(node))
        new = d.validator_address
        mine = {"aura": d.aura_public, "grandpa": d.grandpa_public}
        try:
            chain, new_up = self._chain_ops(self.rpc_ws), True
        except Exception:  # noqa: BLE001 — the new node is down: read and sign through the old one
            chain, new_up = self._chain_ops(self.old.chain.rpc), False
        if not new_up and ho._norm(mine["grandpa"]) in {ho._norm(g) for g in chain.grandpa_authorities()}:
            raise mv.MoveError(f"the new validator already votes for finality, so its removal needs its own vote: "
                               f"start the new node (arann up {self.m.deployment}) and run `arann move --abandon` "
                               f"again")
        best = chain.best()

        def settled() -> dict:                      # an add included but not final yet resolves first
            if chain.finalized() <= best:
                raise ho.NotYet("waiting for finality to pass the newest block (an add may still be landing)")
            return {}
        self.wait(settled, timeout=CHAIN_TIMEOUT)

        def wait(v: str) -> None:
            seen: dict = {}
            self.wait(lambda: ho.removed(chain, v, mine, seen=seen), timeout=CHAIN_TIMEOUT)
        if new in chain.validators():
            keep = [v for v in chain.validators() if v != new]
            out = promote.remove(chain, phrase=phrase, keep=keep, ask=ctx.ask, wait=wait, leaving=[new],
                                 say=self.say)
            return {"removed": sorted(out["removed"])}
        wait(new)                                   # removed earlier (or never added): gone for good first
        return {"removed": [], "gone": new}

    def discard_new_side(self, ctx: mv.Ctx) -> dict:
        """Under the backup gate: not while a data copy runs, and no data copy of a half-removed chain/."""
        with self.gated():
            return self._discard_new_side()

    def _discard_new_side(self) -> dict:
        from . import controller
        from . import found as fnd
        controller.down(self.m, self.backend, say=self.say)
        gone = []
        for name in MADE:
            p = self.m.data / name
            if p.exists():
                shutil.rmtree(p)
                gone.append(name)
        for name in ("paused", "processor", "watcher"):
            p = self.m.data / name
            if p.is_dir():
                shutil.rmtree(p)
                gone.append(name)
        for p in (fnd.Places(self.m.data).index_db, self.m.data / "watchlist.json", fnd.Places(self.m.data).founding):
            if p.exists():
                p.unlink()
                gone.append(p.name)
        return {"discarded": gone, "kept": ["the move's journal", "the vault", "the keyring"]}

    def retire_plan(self) -> list[dict]:
        return OldSideElsewhere(self.old.where, self.m.deployment).retire_plan()

    def retire(self, items: list[dict]) -> dict:
        return OldSideElsewhere(self.old.where, self.m.deployment).retire(items)


class OldSideElsewhere:
    """`retire` for a move whose old side is not this machine (GCP, or the old laptop). Nothing of it is
    here to remove: it says what is left there and what to run, removes nothing and records nothing.
    `name` is the DEPLOYMENT's name, which the old side has too (a move keeps it)."""

    def __init__(self, where: str, name: str):
        self.where, self.name = where, name

    def retire_plan(self) -> list[dict]:
        if self.where == "gcp":
            return [{"what": "the GCE node, the bucket and the Cloud Run services", "where": "gcp", "bytes": None,
                     "elsewhere": True,
                     "guide": "tearing down a GCP side is plan step A7, not built yet; remove them in the "
                              "console once you are sure"}]
        return [{"what": f"{self.name}'s node, services and data", "where": "the old machine", "bytes": None,
                 "elsewhere": True,
                 "guide": f"on the old machine, run `arann down {self.name}`, then remove its folder "
                          f"($ARANN_HOME/{self.name}) once you are sure"}]

    def retire(self, items: list[dict]) -> dict:
        raise mv.MoveError("the old side is not on this machine; nothing here to remove")


class Switch:
    """`switchover.SwitchOps` for this side. The old side's pause and stop are the person's steps there."""

    def __init__(self, ops: HereOps, ctx: mv.Ctx):
        self.o, self.ctx = ops, ctx

    def _old_step(self, what: str, commands: str) -> dict:
        text = (f"On the OLD side ({self.o.old.where}), {what}:\n{commands}\n"
                f"Say yes once it is done (arann waits; nothing here goes on before).")
        if not self.ctx.ask(text):
            raise ho.Declined("the person did not say it was done")
        return {"done_by": "the person", "what": what}

    def pause_old(self) -> dict:
        dep = self.o.m.deployment
        if self.o.old.where == "gcp":
            out = self._old_step(
                "stop its writers on Cloud Run: the request processor and the watcher, so that nothing there "
                "files or signs any more",
                "  in the Cloud console (or gcloud): pause the Cloud Scheduler jobs and the Pub/Sub push\n"
                "  subscriptions (and any Cloud Tasks queue) that wake them, or delete the two services; their\n"
                "  data stays in the bucket. Leave the chain node running.\n"
                "  arann then checks the books stop changing (the index settles against the chain).")
        else:
            out = self._old_step("pause its writers (the processor; the watcher waits behind it)",
                                 f"  arann pause {dep} processor watcher intake --why 'moving to a new machine'\n"
                                 f"  (with an arann that has `pause`; else: arann down {dep}, then arann up {dep} "
                                 f"would restart them, so stop only those two units)")
        self.ctx.touching_old_side()              # said done: the old side may be paused from here on
        return out

    def delta(self) -> dict:
        return self.o.content(self.ctx)

    def books(self) -> list[dict]:
        mb = self.o._mnembook(self.o.rpc_ws) if self.o._mnembook else _mnembook(self.o.rpc_ws)
        return so.chain_books(mb)

    def check_books(self, books: list[dict]) -> dict:
        _, new = self.o.stores()
        return cs.check_books(new, books)

    def reproject(self, books: list[dict]) -> dict:
        _, new = self.o.stores()
        phrase = self.o.words(self.ctx)
        pusher = self.o._pusher(phrase) if self.o._pusher else _pusher(self.o.url("index"), phrase)
        out = so.reproject(new, books, pusher, say=self.o.say)
        if books and len(out.get("refused") or []) == len(books):
            raise mv.MoveError("the new index refused every book: the custodian these words make is not an "
                               "actant of any of them. Are these this archive's words?")
        return out

    def check_index(self, books: list[dict]) -> dict:
        return so.check_index(self.o.url("index"), books)

    def refresh_keyring(self) -> dict:
        from . import found as fnd
        record = fnd.Places(self.o.m.data).record()
        phrase = keys._normal(self.o.words(self.ctx))
        cust = fnd.child_phrase(phrase, "custodian")
        # the escrow opens with the PQ words for a post-quantum native custodian (as `newside.rekey` does), else the
        # account words; only the FIRST PQ seed comes from the root, and a seat holding a rotated one is refused
        pq = (fnd.first_pq_seed(record, phrase, vault_root=record.get("operator_vault"))
              if record.get("pq_native_since") else None)
        kw = {"drill": self.o._drill} if self.o._drill else {}
        out = newside.rebuild_keyring(record, pq or cust, exports=self.o.m.exports, **kw)
        # and its copies in the vaults (the Reading Room reads those): a book made during the move too
        if record.get("vault_identity"):
            newside._sync_vault_keyrings(record, record["vault_identity"],
                                         fnd.preflight_vault(record.get("operator_vault")))
        return {"channels": out.get("channels")}

    def start_new_side(self) -> dict:
        return self.o.started(self.o.start(hold=(), why=""), ("chain", "index", "media", "processor", "watcher"))

    def room_join(self) -> dict:
        from . import found as fnd
        out = fnd.write_room_join(data=self.o.m.data, content_index=self.o.url("index"), media=self.o.url("media"))
        return {"identity": out.get("identity")}

    def stop_old(self) -> dict:
        """Its index and media server. NOT its chain node: it is still a validator until remove-validators,
        and with two voters GRANDPA needs both (stopping it now would stall finality). It, and the tunnel to
        it, stay up until that step says it has left; `arann retire` says when to stop it."""
        keep = ("Keep its chain node running, and the tunnel to it open, until `arann move` has removed the "
                "old validators; it says when.")
        if self.o.old.where == "gcp":
            return self._old_step("stop its index and media services (their data stays until `arann retire`)",
                                  "  delete or scale to zero the index and media Cloud Run services.\n  " + keep)
        return self._old_step("stop its index and media server (their data stays until `arann retire`)",
                              f"  arann pause {self.o.m.deployment} index media --why 'moved to a new machine'\n  "
                              + keep)


# ---- helpers ---------------------------------------------------------------------------------------

def _label(m: Manifest, service: str) -> str:
    from .backends import label_for
    return label_for(m.deployment, service)


def cs_store_end(m: Manifest):
    from .found import bucket_for
    from .side import StoreEnd
    return StoreEnd(endpoint=m.exports.get("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443"),
                    bucket=bucket_for(m.deployment))


def _info(rpc: Callable, url: str) -> ch.Info:
    from substrateinterface.utils.ss58 import ss58_encode
    raw = rpc(url, "state_getStorage", [ch._storage_key("Sudo", "Key")])
    return ch.Info(name=rpc(url, "system_chain"), genesis=rpc(url, "chain_getBlockHash", [0]), best=0,
                   finalized=0, sudo=ss58_encode(bytes.fromhex(raw[2:])[:32], ss58_format=42) if raw else None,
                   peers=0)


def _mnembook(rpc_ws: str):                                          # pragma: no cover — a live node
    from mnembook.client import MnembookClient, dial_substrate
    return MnembookClient(dial_substrate(rpc_ws))


def _pusher(index_url: str, phrase: str):                            # pragma: no cover — a live index
    from substrateinterface import Keypair

    from content.index_sync import RemoteIndexRepository

    from .found import child_phrase
    kp = Keypair.create_from_mnemonic(child_phrase(keys._normal(phrase), "custodian"), ss58_format=42)
    return RemoteIndexRepository(base_url=index_url, address=kp.ss58_address, chain_sign=lambda m: kp.sign(m).hex())



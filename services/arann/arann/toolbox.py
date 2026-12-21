"""The archive's own custodian toolbox, on this machine (docs/local-custodian-plan.md L2).

mnem.com runs the custodian toolbox (`services/custodian-toolbox`) behind its custodian console. Here arann runs
it as a service of the archive, on loopback, so the archivist console can offer the same acts for the archives
that run on this machine. It holds what the tools need that the console must never hold: the book keyring (to
seal and open book keys) and the custodian's stored seat (only to derive the K2 escrow's recovery key).

EVERY SIGNATURE IS MADE IN THE PERSON'S BROWSER WALLET (D1). The tools are handed a `WalletSigner` for the
custodian in place of a `Keypair`. SUDO IS PARKED (decision 11): the sudo signer is a `ParkingSigner`; a sudo step
writes an act to `<data>/sudo/acts` and the run ends `parked` ({act, message}); the person signs it on the Archivist
(`arann sudo sign`, or its Sudo tab) and runs the tool again. Its `sign(bytes)` (a message: a commit, a delegation) and
`sign_payload(bytes, payload)` (an extrinsic: what the chain client builds for a wallet's `signPayload`, the
same seam the Reading Room's browser signer uses) put a SIGNING JOB on this service's queue and wait. The
console takes the job (`arann tool <dep> take`), its open sheet page asks the wallet, and the answer comes back
(`arann tool <dep> answer`). Every signature is CHECKED here against the address and the exact bytes before a
tool sees it. With no console page polling, a job fails at once with a sentence; a wallet that says no stops
the tool there (each tool is re-runnable).

THE ROUTES (bearer `TOOLBOX_TOKEN`, arann's built-in `toolbox-token`; loopback only):
    POST /runs                 {tool, params}          start a run on a worker thread → {id}
    GET  /runs/{id}                                    {state, result | error, tool}
    POST /signing/take                                 the oldest waiting signing job (long-poll), or 204
    POST /signing/{id}         {signature | refused}   the wallet's answer
    GET  /healthz
    GET  /version     what build this toolbox runs (auto-update plan S1); no token

Only the tools in `LOCAL_TOOLS` run here: chain and content work. Anything that needs a cloud (deploy, domains,
mail) is not offered.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

#: chain-and-content tools the local toolbox runs (docs/local-custodian-plan.md §1); grows step by step
LOCAL_TOOLS = frozenset({
    "chain_status", "list_books", "list_projects", "list_book_access", "list_namespaces", "list_operator_seats",
    "describe_principal",
    "create_book", "create_project", "grant_book", "connect_book", "join_project",
    "create_namespace",       # NS2b: the custodian's own namespaces (non-delegable; never an EXECUTED_KIND)
    "prepare_namespace",      # N1: FILES a create_namespace request for the person's console click; makes nothing
    "namespace_request",      # N3: reads whether that request (the setup's own uuid) has been carried out
    "system_services_state", "populate_system_service",   # PR I: /system/services/<service> and its code book
    "file_system_release",                                 # PR I2: arann upgrade files a release into it
    "checkout_system_head",                                # PR I2: ... and clones that head to build from
    "file_service_installs", "list_service_installs",      # auto-update S3: what build each service runs
    # seat expiry (mnem-reading-room docs/seat-expiry-design.md §2, §4, X3): the custodian's Set / Extend / Clear of a
    # seat's end time, and the Retry of an overdue seat by hand. The processor's seat-terms lane runs `expire_seat`
    # itself; both sides take the archive's one-writer lock (`custodian_toolbox.one_writer`)
    "set_seat_term", "expire_seat",
    "list_seat_terms",        # ... and the read of every term (the console's list; mnem cloud's sweep, X4)
})
#: reads: they sign nothing, so they never wait behind a write that waits for the wallet
READ_TOOLS = frozenset({"chain_status", "list_books", "list_projects", "list_book_access", "list_namespaces",
                        "list_operator_seats", "describe_principal", "joining", "invites", "directory_status",
                        "preview", "requests", "projects", "book_access", "revoke_preview", "access_check",
                        "people", "person", "person_preview", "discover_choices", "door_status", "namespace_request", "top_up_unsettled",
                        "system_services_state", "checkout_system_head", "list_service_installs", "seat_terms",
                        "list_seat_terms"})
#: arann's own acts that need no chain context (they speak to the archive's intake only) and no write lock
NO_CONTEXT = frozenset({"joining", "decline", "directory_status", "door_status", "top_up_unsettled",
                        "clear_top_up_payment", "confirm_top_up_payment",
                        "seat_terms", "pause_seat_terms", "resume_seat_terms"})   # the processor's lane switch
#: how long a toolbox write waits for the archive's one-writer lock (the processor's seat-terms lane holds it for one
#: `expire_seat` at a time)
WRITER_WAIT = 600.0
KEEP_RUNS = 100           # finished runs kept for their status

# The signing queue and the wallet signer live in the shared tool library, so mnem cloud's hand on a self-host machine
# uses the same implementation (docs/local-console-and-move-up-plan.md §2.4). Re-exported here unchanged.
from custodian_toolbox import signing as _signing
from custodian_toolbox.signing import (DEADLINE, LEASE, PAGE_SEEN, POLL_WAIT, Job, SigningError,  # noqa: F401
                                       WalletSigner, signature_bytes, verify_payload, verify_raw)

_NOBODY_HERE = ("this act needs a signature and nothing is there to give it: open the archivist "
                "console (archivist.local) in the browser that holds your wallet, or run "
                "`arann sign <archive>` in a terminal (your recovery words), and run it again")


class SigningQueue(_signing.SigningQueue):
    """The shared queue, telling a tool with nobody polling to open the archivist console or run `arann sign`."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, nobody: str = _NOBODY_HERE):
        super().__init__(clock=clock, nobody=nobody)


@dataclass
class Run:
    id: str
    tool: str
    state: str = "running"        # running | done | failed | parked (a sudo act waits on the Archivist)
    result: Any = None
    error: str = ""


class Toolbox:
    """Runs local tools, one at a time (the chain's nonces and the book keyring are one person's), each with a
    fresh context whose signers ask the wallet."""

    def __init__(self, *, make_ctx: Callable[[str, SigningQueue], Any], dispatch: Optional[Callable] = None,
                 queue: Optional[SigningQueue] = None, local: Optional[dict] = None,
                 writer_lock: Optional[str] = None, writer_wait: float = WRITER_WAIT):
        self.make_ctx = make_ctx
        # the archive's ONE-WRITER lock across processes (`MNEM_ONE_WRITER_LOCK`): every write here holds it, so the
        # processor's seat-terms lane never runs an `expire_seat` while a `set_seat_term` (or any other write) runs
        self.writer_lock, self.writer_wait = writer_lock or None, float(writer_wait)
        self.local = dict(local or {})               # name → fn(ctx, params): arann's own acts (admissions)
        self.queue = queue or SigningQueue()
        if dispatch is None:
            from custodian_toolbox.registry import dispatch as _dispatch
            dispatch = _dispatch
        self.dispatch = dispatch
        self.runs: dict[str, Run] = {}
        self._one = threading.Lock()                 # writes, one at a time
        self._runs_lock = threading.Lock()

    def start(self, tool: str, params: dict) -> Run:
        import json as _json
        if tool not in LOCAL_TOOLS and tool not in self.local:
            raise ValueError(f"{tool!r} is not a tool this archive runs here")
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        key = (tool, _json.dumps(params, sort_keys=True, default=str))
        with self._runs_lock:
            if tool in READ_TOOLS:                    # the same read already running: share it
                for r in self.runs.values():
                    if r.state == "running" and getattr(r, "_key", None) == key:
                        return r
            done = [r for r in self.runs.values() if r.state != "running"]
            for r in done[: max(0, len(done) - KEEP_RUNS)]:
                self.runs.pop(r.id, None)
            run = Run(id=secrets.token_hex(8), tool=tool)
            run._key = key
            self.runs[run.id] = run

        def go() -> None:
            ctx = None
            try:
                ctx = None if tool in NO_CONTEXT and tool in self.local else self.make_ctx(run.id, self.queue)
                _name_the_origin(ctx, tool, params)
                fn = self.local.get(tool) or (lambda c, p: self.dispatch(tool, c, p))
                if tool in READ_TOOLS or tool in NO_CONTEXT:
                    out = fn(ctx, params)
                else:
                    with self._one, self._writer():
                        out = fn(ctx, params)
                run.result, run.state = _plain(out), "done"
            except Exception as e:  # noqa: BLE001 — reported to the console, never a crashed service
                parked = _parked_in(e)
                if parked is not None:           # decision 11: not a failure; it waits for sudo on the Archivist
                    run.result = {"act": _plain(parked.record), "message": str(parked)}
                    run.error, run.state = str(parked)[:2000], "parked"
                else:
                    run.error, run.state = f"{type(e).__name__}: {e}"[:2000], "failed"
            finally:
                _close(ctx)
        threading.Thread(target=go, name=f"tool {tool}", daemon=True).start()
        return run


    def _writer(self) -> Any:
        """The archive's one-writer lock (a file lock shared with the processor), or nothing when none is set."""
        import contextlib
        if not self.writer_lock:
            return contextlib.nullcontext()
        from custodian_toolbox.one_writer import one_writer
        return one_writer(self.writer_lock, wait=self.writer_wait)


def _parked_in(e: BaseException) -> Any:
    """The `SudoParked` that stopped a run, also when a tool wrapped it in another error; else None."""
    seen = 0
    while e is not None and seen < 8:
        if type(e).__name__ == "SudoParked" and isinstance(getattr(e, "record", None), dict):
            return e
        e, seen = (e.__cause__ or e.__context__), seen + 1
    return None


def _name_the_origin(ctx: Any, tool: str, params: dict) -> None:
    """A parking sudo signer records which tool parked the act, and for which request when the tool has one."""
    hand = ctx.get("sudo_signer") if isinstance(ctx, dict) else getattr(ctx, "sudo_signer", None)
    origin = getattr(hand, "origin", None)
    if callable(getattr(hand, "park", None)) and isinstance(origin, dict):
        origin["tool"] = tool
        req = params.get("uuid") or params.get("request") if isinstance(params, dict) else None
        if req:
            origin["request"] = str(req)[:128]


def _close(ctx: Any) -> None:
    """The run's chain connections (the chain client's and the stack's), closed now rather than at collection."""
    for holder in (getattr(ctx, "chain", None), getattr(getattr(ctx, "stack", None), "raw", None)):
        for obj in (holder, getattr(holder, "client", None), getattr(holder, "mb", None)):
            close = getattr(obj, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass


# ---- admissions (L3): the archive's own intake, and mnem.com's join_accept ---------------------------------

class Admissions:
    """Who asked to join through this archive's intake, and the two answers. `admit` runs the toolbox's
    `join_accept` (the seat mnem.com's custodian console runs: scribe, fund, the joiner's principal book, the
    sealed keys, the whoami), every chain write signed in the person's wallet, then posts the join_response back
    to the intake, where the joiner's Reading Room collects it. A principal book `join_accept` provisioned is
    saved (`state_dir`) before anything later can fail, so a re-run adopts it rather than making a second one."""

    def __init__(self, *, intake: Any, deployment: str, dep: dict, custodian: str, state_dir: str,
                 verify: Optional[Callable] = None, join_accept: Optional[Callable] = None,
                 now: Callable[[], str] = None, dispatch: Optional[Callable] = None,
                 apply_invite: Optional[Callable] = None, door: Optional[Callable[[], Optional[dict]]] = None):
        self.intake, self.deployment, self.custodian = intake, deployment, custodian
        self._door = door                           # () -> the network door's endpoints while it is open, else None
        self._dep = dict(dep)
        self._dispatch = dispatch
        self._apply_invite = apply_invite
        self.state_dir = state_dir
        self.verify = verify
        self._join_accept = join_accept
        self.now = now or (lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    def _verify(self):
        if self.verify is not None:
            return self.verify
        from substrateinterface import Keypair

        def v(address: str, msg: bytes, sig: str) -> bool:
            try:
                return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
            except Exception:  # noqa: BLE001
                return False
        return v

    # ---- the people directory (L4): made once, then every seat and invite uses it ------------------------

    def _dir_path(self) -> str:
        import os as _os
        _os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        return _os.path.join(self.state_dir, "directory.json")

    def directory(self) -> Optional[dict]:
        import json as _json
        import os as _os
        p = self._dir_path()
        if not _os.path.exists(p):
            return None
        with open(p) as f:
            d = _json.loads(f.read() or "{}")
        return d if d.get("uuid") and d.get("channel") else None

    @property
    def dep(self) -> dict:
        """This archive as join_accept and the invite tools take it: with its directory once it has one (the
        identity model, as on mnem.com), and explicitly without before."""
        d = dict(self._dep)
        coords = self.directory()
        if coords:
            d["directory_databook"] = {"uuid": coords["uuid"], "channel": int(coords["channel"])}
            d["directory_model"] = "identity"
        else:
            d["directory_model"] = "none"
        return d

    def _dep_for(self, via: Any) -> dict:
        """The archive as a joiner is told it: on this computer (loopback addresses), or, admitted "on the network",
        the network door's addresses (it must be open: a closed door would hand out addresses that answer nothing)."""
        d = self.dep
        if via in (None, "", "local"):
            return d
        if via != "network":
            raise ValueError("a joiner is on this computer or on the network")
        door = self._door() if self._door else None
        if not door:
            raise ValueError(f"the door to the network is closed: open it first (arann door {self.deployment} open)")
        return {**d, "rpc": door["rpc"], "media": door["media"], "index_url": door["content_index"]}

    def door_status(self, ctx: Any, params: dict) -> dict:
        door = self._door() if self._door else None
        return {"open": bool(door), **({"endpoints": door} if door else {})}

    def directory_status(self, ctx: Any, params: dict) -> dict:
        return {"directory": self.directory()}

    def _run_tool(self, name: str, ctx: Any, params: dict) -> Any:
        if self._dispatch is None:
            from custodian_toolbox.registry import dispatch
            self._dispatch = dispatch
        return self._dispatch(name, ctx, params)

    def activate_namespace(self, ctx: Any, params: dict) -> dict:
        """An ARCHIVED namespace back to active (O17 R3), the custodian's own act, for setup's organization plan: only its
        lifecycle changes (no seat does). The tool's refusals (not archived, not found, nobody to sign) come back as its
        own `routed` / `failed` answer, never raised."""
        d = self._dep
        out = self._run_tool("activate", ctx, {
            "requester": self.custodian, "configurator": self.custodian, "scope": "namespace",
            "path": str(params.get("path") or ""), "reason": str(params.get("reason") or "activated at setup")[:500],
            "deployment": self.dep, "inventory_book_uuid": d["custodian_principal_book"],
            "inventory_channel": d["custodian_principal_channel"]})
        return out or {"status": "failed", "reason": "the toolbox gave no answer"}

    def setup_directory(self, ctx: Any, params: dict) -> dict:
        """Make the archive's people directory book (`directory_create`), once. Its coordinates are kept the
        moment it exists. A make that began and never told us where it landed is NOT made again blindly (a
        second directory would split the archive's people): it says so, and `again` makes a new one."""
        import json as _json
        import os as _os
        have = self.directory()
        begun = self._dir_path() + ".begun"
        if have is None and _os.path.exists(begun) and not params.get("again"):
            raise ValueError("an earlier attempt to make the directory began and did not finish; if no directory "
                             "book was made, make it again (the console offers it)")
        if have is None:
            with open(begun, "w") as f:
                f.write(self.now())
        out = self._run_tool("directory_create", ctx, {"deployment": self.dep, "custodian": self.custodian,
                                                      "existing": have})
        d = (out or {}).get("directory") or {}
        if (out or {}).get("status") not in ("done", "exists") or not d.get("uuid"):
            raise RuntimeError(f"directory_create: {(out or {}).get('reason') or (out or {}).get('status')}")
        tmp = self._dir_path() + ".tmp"
        fd = _os.open(tmp, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
        with _os.fdopen(fd, "w") as f:
            f.write(_json.dumps({"uuid": d["uuid"], "channel": int(d["channel"])}))
        _os.replace(tmp, self._dir_path())
        if _os.path.exists(begun):
            _os.unlink(begun)
        return {"directory": {"uuid": d["uuid"], "channel": int(d["channel"])}, "status": out.get("status")}

    # ---- invites with grants (L4) ------------------------------------------------------------------------

    def _need_directory(self) -> None:
        if self.directory() is None:
            raise ValueError("invites with grants are kept in the archive's people directory: set it up first")

    def invite(self, ctx: Any, params: dict) -> dict:
        """A link from the archive's intake, and its invite filed in the directory with the grants the seat
        will give: books (`[{book_uuid, channel, access}]`), projects (`[{project_id, role}]`) and namespaces
        (`[{path, seat: actant|listener}]`), and the directory person it binds (`attach_handle`), if any."""
        import json as _json
        self._need_directory()
        first = str(params.get("first_name") or "").strip()
        if not first:
            raise ValueError("an invite names who it is for (a first name)")
        if params.get("attach_handle") and params.get("hours") is not None and float(params["hours"]) > 168.0:
            # an invite that binds a person lives at most 7 days (invite 1.3.0, Q5): refused, never shortened
            raise ValueError("an invite that binds a person (attach_handle) lives at most 168 hours (7 days); "
                             f"{params['hours']} hours were asked")
        hours = max(1.0, min(float(params.get("hours") or 168), 720.0))
        status, raw = self.intake._http("POST", f"{self.intake._base}/invites/{self.deployment}",
                                        self.intake._headers(),
                                        _json.dumps({"ttl_seconds": int(hours * 3600)}).encode())
        if status != 200:
            raise RuntimeError(f"the intake did not mint a link ({status})")
        minted = _json.loads(raw)
        out = self._run_tool("create_invite", ctx, {
            "deployment": self.dep, "invite_id": minted["invite_id"], "first_name": first,
            "last_name": params.get("last_name") or None, "email": params.get("email") or None,
            "invited_by": self.custodian, "expires_at": minted["expires_at"],
            "books": params.get("books") or [], "projects": params.get("projects") or [],
            "namespaces": params.get("namespaces") or [], "attach_handle": params.get("attach_handle") or None,
            "inventory_book_uuid": self._dep["custodian_principal_book"],
            "inventory_channel": self._dep["custodian_principal_channel"]})
        if (out or {}).get("status") != "done":
            raise ValueError(f"not filed: {(out or {}).get('reason') or out} (the link minted for it is unused)")
        token = minted["invite_url"].split("?invite=", 1)[1]
        preview = self._publish_preview(out.get("joiner_preview"))
        if preview == "published":
            # a revoke that landed between the filing and the publish withdrew nothing: read the invite again,
            # and withdraw what was just published if it brings nothing now
            again = self._run_tool("invite_preview", ctx, {"deployment": self.dep, "invite_id": minted["invite_id"]})
            if (again or {}).get("status") == "done" and not again.get("preview"):
                self._withdraw_preview(minted["invite_id"])
                preview = "withdrawn"
        return {"invite": out.get("invite"), "path": f"/join/{self.deployment}?invite={token}",
                "expires_at": minted["expires_at"], "preview": preview}

    def _publish_preview(self, preview: Any) -> str:
        """Publish what the invite brings to the intake, where the joiner's room shows it before the deposit
        (A1). `published`, `none` (nothing to show) or `not_published` — never fatal: the invite stands either
        way, and the joiner still sees the grants in Packet 2."""
        if not preview:
            return "none"
        publish = getattr(self.intake, "publish_invite_preview", None)
        if publish is None:
            return "not_published"
        try:
            publish(self.deployment, preview)
            return "published"
        except Exception as exc:  # noqa: BLE001
            print(f"[arann] invite preview not published: {type(exc).__name__}", file=sys.stderr, flush=True)
            return "not_published"

    def invites(self, ctx: Any, params: dict) -> dict:
        self._retry_withdrawals()
        if self.directory() is None:
            return {"invites": [], "directory": None}
        out = self._run_tool("list_invites", ctx, {"deployment": self.dep})
        return {"invites": (out or {}).get("invites") or [], "directory": self.directory(),
                "status": (out or {}).get("status"), "reason": (out or {}).get("reason")}

    def revoke(self, ctx: Any, params: dict) -> dict:
        self._need_directory()
        out = self._run_tool("revoke_invite", ctx, {"deployment": self.dep, "invite_id": str(params.get("invite_id") or ""),
                                                    "revoked_by": self.custodian})
        if (out or {}).get("status") != "done":
            raise ValueError(str((out or {}).get("reason") or out))
        return {"invite": out.get("invite"), "preview": self._withdraw_preview(str(params.get("invite_id") or ""))}

    def _withdrawals_path(self) -> str:
        return os.path.join(self.state_dir, "preview-withdrawals.json")

    def _pending_withdrawals(self) -> list:
        import json as _json
        try:
            with open(self._withdrawals_path()) as f:
                ids = _json.load(f)
            return [str(i) for i in ids] if isinstance(ids, list) else []
        except (OSError, ValueError):
            return []

    def _save_withdrawals(self, ids: list) -> None:
        import json as _json
        path = self._withdrawals_path()
        if not ids:
            if os.path.exists(path):
                os.unlink(path)
            return
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(_json.dumps(sorted(set(ids))))
        os.replace(tmp, path)

    def _withdraw_preview(self, invite_id: str) -> str:
        """Withdraw the revoked invite's preview from the intake. `withdrawn`, or `not_withdrawn` — then it is kept
        in `preview-withdrawals.json` and tried again on the next listing of invites, so a preview never outlives
        its revoke for long. Never fatal: the revoke stands, and the seat brings no grants from a revoked invite
        whatever the preview said."""
        withdraw = getattr(self.intake, "withdraw_invite_preview", None)
        ok = False
        if withdraw is not None:
            try:
                withdraw(self.deployment, invite_id)
                ok = True
            except Exception as exc:  # noqa: BLE001
                print(f"[arann] invite preview not withdrawn: {type(exc).__name__}", file=sys.stderr, flush=True)
        pending = [i for i in self._pending_withdrawals() if i != invite_id]
        self._save_withdrawals(pending if ok else pending + [invite_id])
        return "withdrawn" if ok else "not_withdrawn"

    def _retry_withdrawals(self) -> None:
        for invite_id in self._pending_withdrawals():
            self._withdraw_preview(invite_id)

    def _pending(self) -> list:
        return list(self.intake.list_pending(self.deployment) or [])

    def preview(self, ctx: Any, params: dict) -> dict:
        """What admitting this request would do, for the custodian's sheet: the invite it came through (who it
        was for, what it grants, whether this was the link's first use) and seat_preview's `digest`, which the
        admission then carries (a revoke or edit in between refuses the seat)."""
        uuid = str(params.get("uuid") or "")
        pending, via = self._pending_and_invites()
        req = next((r for r in pending if r.get("uuid") == uuid), None)
        if req is None:
            raise ValueError(f"no pending request {uuid!r} at {self.deployment}'s intake")
        p = {"packet": req, "custodian": self.custodian, "deployment": self._dep_for(params.get("via")),
             "tier": params.get("tier") or "reader"}
        came = via.get(uuid) or {}
        invite = None
        if came.get("invite_id"):
            p["invite_id"], p["invite_first_use"] = came["invite_id"], came.get("first_use")
            listed = (self.invites(ctx, {}) or {}).get("invites") or []
            invite = next((i for i in listed if i.get("invite_id") == came["invite_id"]), None)
        out = self._run_tool("seat_preview", ctx, p) or {}
        if out.get("status") != "done":
            raise ValueError(f"cannot work out this seat: {out.get('reason') or out.get('status')}")
        return {"digest": out.get("digest"), "invite_id": came.get("invite_id"), "first_use": came.get("first_use"),
                "invite": invite and {"first_name": invite.get("first_name"), "status": invite.get("status"),
                                      "grants": invite.get("grants") or []}}

    def _pending_and_invites(self) -> tuple:
        get = getattr(self.intake, "pending_with_invites", None)
        if get is None:
            return self._pending(), {}
        pending, invites = get(self.deployment)
        return list(pending or []), dict(invites or {})

    def _find(self, uuid: str) -> dict:
        for req in self._pending():
            if req.get("uuid") == uuid:
                return req
        raise ValueError(f"no pending request {uuid!r} at {self.deployment}'s intake (answered already?)")

    def joining(self, ctx: Any, params: dict) -> dict:
        from content.joinpackets import verify_join_request
        out = []
        for req in self._pending():
            prof = req.get("profile") if isinstance(req.get("profile"), dict) else {}
            out.append({"uuid": req.get("uuid"), "address": req.get("address"), "created_at": req.get("created_at"),
                        "name": prof.get("full_name") or prof.get("display_name") or prof.get("name") or "",
                        "verified": bool(verify_join_request(req, verify=self._verify()))})
        return {"joining": out}

    def _state(self, uuid: str) -> str:
        import os as _os
        if not uuid or any(c not in "0123456789abcdefABCDEF-" for c in uuid):
            raise ValueError("not a request id")
        _os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        return _os.path.join(self.state_dir, f"admit-{uuid}.json")

    def admit(self, ctx: Any, params: dict) -> dict:
        import json as _json
        import os as _os
        uuid = str(params.get("uuid") or "")
        tier = params.get("tier") or "reader"
        if tier not in ("reader", "writer"):
            raise ValueError("tier is reader or writer")
        state = self._state(uuid)
        pending, via = self._pending_and_invites()
        req = next((r for r in pending if r.get("uuid") == uuid), None)
        if req is None:
            raise ValueError(f"no pending request {uuid!r} at {self.deployment}'s intake (answered already?)")
        mark = {}
        if _os.path.exists(state):
            with open(state) as f:
                mark = _json.loads(f.read() or "{}")
        existing = mark.get("existing")

        def write(body: dict) -> None:
            tmp = state + ".tmp"
            fd = _os.open(tmp, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
            with _os.fdopen(fd, "w") as f:
                f.write(_json.dumps(body))
            _os.replace(tmp, state)

        # BEGUN, before any chain write: a decline is refused from here (this request holds chain access soon)
        write({**mark, "begun": self.now()})

        def saved(coords: dict) -> None:            # the moment the principal book exists: keep its coords
            write({**mark, "begun": mark.get("begun") or self.now(), "existing": coords})
        p = {"packet": req, "custodian": self.custodian, "deployment": self._dep_for(params.get("via")), "tier": tier}
        if params.get("preview_digest"):            # what the custodian saw on the sheet; changed since → refused
            p["preview_digest"] = str(params["preview_digest"])
        if existing:
            p["existing"] = existing
        came = via.get(uuid) or {}
        if came.get("invite_id"):                   # came through an invite: its grants are applied in the seat
            p["invite_id"] = came["invite_id"]
            p["invite_first_use"] = came.get("first_use")
        run = self._join_accept or _join_accept_live
        out = run(ctx, p, on_provisioned=saved, verify=self._verify(), apply_invite=self._invite_applier(ctx))
        # a best-effort step join_accept deferred (a signature refused in the wallet at the seat record, say) is
        # a failure HERE: the answer is not sent, so admitting again finishes it (it adopts the book)
        # not finished: a step of the SEAT deferred. An invite's grant that did not land is not one of them (the
        # invite is marked used either way, so re-running could never finish it): Packet 2 already tells the joiner,
        # and the custodian sees it in the result, as on mnem.com
        followups = [f for f in (out.get("followups") or []) if not (isinstance(f, dict) and f.get("step") in
                                                                   ("directory", "invite_grants", "invite_used"))]
        if followups:
            said = "; ".join(f"{f.get('step')}: {f.get('reason')}" if isinstance(f, dict) else str(f) for f in followups)
            raise RuntimeError(f"not finished ({said[:1500]}): their answer was not sent; admit again to finish")
        self.intake.respond(self.deployment, out["join_response"])
        return {"admitted": req.get("address"), "tier": tier, "book": out.get("book"), "status": out.get("status"),
                "followups": out.get("followups") or [], "audit": out.get("audit")}

    def decline(self, ctx: Any, params: dict) -> dict:
        import os as _os

        from intake.onboarding import rejection_response
        uuid = str(params.get("uuid") or "")
        if _os.path.exists(self._state(uuid)):
            raise ValueError("this request's admission already began, so it may hold chain access (scribe, funds, "
                             "its own book): admit it to finish, or revoke its access; it is not declined")
        req = self._find(uuid)
        reason = str(params.get("reason") or "declined by the custodian")[:500]
        self.intake.respond(self.deployment, rejection_response(req, reason, now=self.now()))
        return {"declined": req.get("address")}

    def _invite_applier(self, ctx: Any) -> Callable:
        if self._apply_invite is not None:
            return self._apply_invite

        def apply(**kw: Any) -> dict:                # the tool adapter's own wiring, with this archive's ledger
            from custodian_toolbox.tools.invites import apply_invite_grants
            return apply_invite_grants(ctx, deployment=self.dep, inventory_book_uuid=self._dep["custodian_principal_book"],
                                       inventory_channel=self._dep["custodian_principal_channel"], **kw)
        return apply

    def tools(self) -> dict:
        return {"door_status": self.door_status, "joining": self.joining, "preview": self.preview,
                "admit": self.admit, "decline": self.decline,
                "directory_status": self.directory_status, "setup_directory": self.setup_directory,
                "invite": self.invite, "invites": self.invites, "revoke": self.revoke,
                "activate_namespace": self.activate_namespace}


# ---- the request inbox (L5) ----------------------------------------------------------------------------------

#: kinds the request processor carries out itself that the custodian can approve here: approving one runs the
#: processor's own Executor, signed by the custodian in the wallet (or `arann sign`), as an auto-fulfilment would.
#: (stream_capability is left to the processor, which holds the capability key; the toolbox never does.)
def _fund_to(params: dict) -> Optional[int]:
    """The level a custodian approves a top_up to, in plancks (`fund_to`); None when it is not a positive whole number,
    and the Executor then refuses: a by-hand approval names its figure rather than taking the requester's."""
    raw = params.get("fund_to")
    if isinstance(raw, bool):
        return None
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _top_up_ledger() -> Any:
    """The custodian's top-up payment ledger (`TOP_UP_LEDGER_PATH`), shared with the request processor. None when
    unset: a top_up is then not approved here, since its payment could not be counted against the lane's limits."""
    import os as _os  # noqa: PLC0415

    from autoapprover.top_up_ledger import open_ledger  # noqa: PLC0415
    return open_ledger(_os.environ.get("TOP_UP_LEDGER_PATH"))


EXECUTED_KINDS = frozenset({"grant_balance", "create_book", "grant_read", "grant_write", "top_up"})
#: kinds approved through the custodian toolbox's own tool for them, as mnem.com's console does (L6b). Each is
#: safe to run again: join_project files the same role, connect_book adopts a seat it made, create_namespace (NS1c)
#: adopts the namespace its request made (`origin_request`).
TOOL_KINDS = frozenset({"join_project", "connect_book", "create_namespace", "deliver_message"})
#: organization plan D3: a message the post office HELD for a person. Approving RELEASES it (the post office drain's
#: `release_held`, which re-checks the held bytes, the sender and the recipient's current policy before it files);
#: rejecting DROPS it. Only a deliver_message the post office itself filed is acted on.
#: NS1c: requests that are the custodian's BY HAND only, so this inbox carries them out with the toolbox's own tool
#: and never through the processor's Executor (which routes them: the Q-A3 wall, and D13's `own_namespace_only`, are
#: a standing rule's limits, not a human's). A `create_namespace` (non-delegable), and a `create_book` that names a
#: namespace: with no project it is Q-A3's projectless book; with one, the custodian's approval places it without
#: D13's own-namespace limit, as mnem.com's console does. Both tools adopt on a re-run (keyed on the request uuid).
BY_HAND_KINDS = frozenset({"create_namespace"})


#: a request still waiting for the person (so filing it again would only make a second one)
OPEN_REQUEST_STATUSES = ("pending", "in_progress", "routed")


def by_hand(req: dict) -> bool:
    """Whether this inbox approves `req` with the toolbox's own tool, by hand (NS1c): a `create_namespace`, or a
    `create_book` that names a namespace (`params.namespace`)."""
    kind = req.get("kind")
    if kind in BY_HAND_KINDS:
        return True
    return kind == "create_book" and (req.get("params") or {}).get("namespace") is not None


_PROJECT_REFS = ("project_id", "app_id", "project_uuid", "app_uuid")


def request_home(req: dict) -> dict:
    """Where a request asks for something to live, for the inbox to SHOW (NS1c): `namespace` (a create_book's or a
    new_project's params.namespace; a create_namespace's target), and `project` — the project a create_book names,
    or None when it names none (`no_project`: the book belongs to no project; only the custodian approves it)."""
    kind, p = req.get("kind"), req.get("params") or {}
    if kind == "create_namespace":
        return {"namespace": req.get("target")}
    if kind not in ("create_book", "new_project"):
        return {}
    out: dict = {}
    if p.get("namespace") is not None:
        out["namespace"] = p.get("namespace")
    if kind == "create_book":
        project = next((p.get(k) for k in _PROJECT_REFS if p.get(k)), None)
        out["project"] = project
        out["no_project"] = project is None
    return out
#: discovery scopes this machine can answer (a domain is mnem.com's)
SHARE_SCOPES = ("projects", "books")
_STATUS = {"done": "done", "delivered": "done", "in_progress": "in_progress", "refused": "rejected"}


def ask_digest(req: dict) -> str:
    """What the custodian saw: every field of the request leaf as it is now. An act carries it; a request that
    changed since (answered by the processor meanwhile, re-filed) is refused rather than acted on."""
    import hashlib
    import json as _json
    return hashlib.sha256(_json.dumps(req, sort_keys=True, default=str).encode()).hexdigest()[:24]


class Requests:
    """The custodian's request book: the open requests members filed, and the custodian's answers (L5).

    The request processor sees every request first: what a `decision_policy` covers it carries out itself; the
    rest it ROUTES (no model judges them here, D2), and only a routed request is answered here, so the two never
    race over one request. `approve` runs the processor's own Executor for the kinds it knows. It is recorded
    as BEGUN before it runs and EXECUTED right after, so a status that failed to record is recorded on the next
    approval without carrying the request out again, and an approval that began and never reported back is not
    repeated blindly (a funds transfer twice). `reject` declines a pending request or closes one with a note,
    filed on the request's own leaf and delivered into the requester's own book."""

    def __init__(self, *, request_book: str, request_channel: int, custodian: str, inventory_book: str,
                 inventory_channel: int, keyring_path: str, state_dir: str, index_url: str = "",
                 now: Callable[[], str] = None, build: Optional[Callable] = None,
                 routed: Optional[Callable[[], dict]] = None, dispatch: Optional[Callable] = None,
                 seams: Optional[Callable] = None, releaser: Optional[Callable] = None,
                 postoffice: Optional[str] = None):
        self.rb, self.rc, self.custodian = request_book, int(request_channel), custodian
        self._dispatch = dispatch                   # tests: dispatch(name, ctx, params)
        self._seams = seams                         # tests: seams(ctx, book) -> {bind, key, response, discovery}
        self.inv, self.inv_ch, self.keyring_path, self.state_dir = inventory_book, int(inventory_channel), keyring_path, state_dir
        self.index_url = index_url
        self.now = now or (lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self._build = build                         # tests: build(ctx) -> (request_book, executor)
        self._routed = routed                       # {uuid: reason} the processor routed to the custodian
        self._releaser = releaser                   # D3: releaser(ctx) -> the post office drain (release/drop held)
        self.postoffice = postoffice or custodian   # D3: the post office's address (the drain runs as the custodian)

    def _verify(self) -> Callable:
        return _sr25519_verify()

    def _book(self, ctx: Any) -> Any:
        if self._build is not None:
            return self._build(ctx)[0]
        from content.archiver import Archiver
        from physical.inventory import PrincipalBook
        stack = ctx.stack.raw
        return PrincipalBook(Archiver(stack.book_store(self.rb), stack.mnembook), channel_id=self.rc,
                             book_uuid=self.rb, key=stack.key_for(self.rb))

    def _executor(self, ctx: Any, book: Any) -> Any:  # pragma: no cover — the processor's live wiring
        """The processor's Executor (autoapprover.api.live_app's assembly), with the custodian's WalletSigner."""
        import os as _os

        from autoapprover.api import keyring_label_resolvers
        from autoapprover.execute import Executor
        from autoapprover.live import KeyDeliverer, StackBookGranter, SubstrateChainSubmitter
        from autoapprover.requester_binding import BookRequesterBinding
        from autoapprover.state import JsonlStateBook
        from custodian_toolbox import ToolContext
        stack, signer, verify = ctx.stack.raw, ctx.signer, self._verify()
        custody = stack.conversation_book(self.inv, self.inv_ch)
        role_of, project_of = keyring_label_resolvers(stack, custody)
        if self.index_url:
            from content.index_sync import IndexReadClient
            reader = IndexReadClient(self.index_url)
            row = lambda path: reader.row(book.book_uuid, path)  # noqa: E731
        else:
            row = lambda path: stack.repository.leaf_row(book.book_uuid, path)  # noqa: E731
        _os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        return Executor(
            submitter=SubstrateChainSubmitter(stack, signer),
            granter=StackBookGranter(stack, signer, self.custodian, keyring_path=self.keyring_path,
                                     custody_inventory=custody),     # it finds the books in that ledger
            state=JsonlStateBook(_os.path.join(self.state_dir, "requests-state")), configurator_addr=self.custodian,
            deliverer=KeyDeliverer(stack, signer, verify=verify,
                                   seat_registry={"custodian_principal_book": self.inv,
                                                  "custodian_principal_channel": self.inv_ch},
                                   role_of=role_of, project_uuid_of=project_of,
                                   after_delivered=_catch_up_after_key(ctx)),
            toolbox_ctx=ToolContext(chain=None, signer=signer, stack=stack), keyring_path=self.keyring_path,
            custody_book_uuid=self.inv, custody_channel=self.inv_ch,
            bind_requester=BookRequesterBinding(book, index_row=row, verify=verify, trusted_filers={self.custodian}),
            # a top_up approved here still sends only the shortfall, read from the chain now, and is reserved in
            # the custodian's payment ledger (the one the processor counts the lane's limits from)
            balance_of=lambda address: int(stack.mnembook.free_balance(address)),
            top_up_ledger=_top_up_ledger())

    # ---- the per-request record of an approval -----------------------------------------------------------

    def _state_path(self, uuid: str) -> str:
        import os as _os
        if not uuid or any(c not in "0123456789abcdefABCDEF-" for c in uuid):
            raise ValueError("not a request id")
        _os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
        return _os.path.join(self.state_dir, f"request-{uuid}.json")

    def _state(self, uuid: str) -> dict:
        import json as _json
        import os as _os
        p = self._state_path(uuid)
        if not _os.path.exists(p):
            return {}
        with open(p) as f:
            return _json.loads(f.read() or "{}")

    def _save(self, uuid: str, body: dict) -> None:
        import json as _json
        import os as _os
        p = self._state_path(uuid)
        fd = _os.open(p + ".tmp", _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
        with _os.fdopen(fd, "w") as f:
            f.write(_json.dumps(body, default=str))
        _os.replace(p + ".tmp", p)

    def _decided(self) -> dict:
        if self._routed is None:
            return {}
        try:
            return dict(self._routed() or {})
        except Exception:  # noqa: BLE001
            raise ValueError("the request processor is not answering, so it cannot say which requests wait for you "
                             "(arann up)") from None

    # ---- the inbox ---------------------------------------------------------------------------------------

    def requests(self, ctx: Any, params: dict) -> dict:
        book = self._book(ctx)
        routed = self._decided()
        out = []
        for status in ("pending", "in_progress"):
            for r in book.list_requests(status=status) or []:
                st = self._state(str(r.get("uuid") or "")) if r.get("uuid") else {}
                out.append({"uuid": r.get("uuid"), "kind": r.get("kind"), "status": r.get("status"),
                            "requester": r.get("requester"), "target": r.get("target"), "amount": r.get("amount"),
                            "created_at": r.get("created_at"), "params": r.get("params") or {},
                            "waits_for_you": r.get("uuid") in routed, "why": routed.get(r.get("uuid")),
                            "approvable": r.get("kind") in EXECUTED_KINDS | TOOL_KINDS,
                            "by_hand": by_hand(r), **request_home(r),
                            "shareable": (r.get("kind") == "discover"
                                          and (r.get("params") or {}).get("scope") in SHARE_SCOPES),
                            "approval": ("executed" if st.get("executed") else "begun" if st.get("begun") else None),
                            "digest": ask_digest(r)})
        return {"requests": out}

    def _current(self, book: Any, uuid: str, digest: str) -> dict:
        req = None
        for status in ("pending", "in_progress"):
            for r in book.list_requests(status=status) or []:
                if r.get("uuid") == uuid:
                    req = r
        if req is None:
            raise ValueError(f"no open request {uuid!r} in the request book (answered already?)")
        if digest and digest != ask_digest(req):
            raise ValueError("this request changed since you looked (the processor or another answer re-filed it): "
                             "look at it again")
        if uuid not in self._decided():
            raise ValueError("the request processor has not routed this request to you (a policy may cover it, or it "
                             "has not looked at it yet): wait for it, then answer")
        return req

    def approve_request(self, ctx: Any, params: dict) -> dict:
        uuid = str(params.get("uuid") or "")
        if self._build is not None:
            book, executor = self._build(ctx)
        else:
            book, executor = self._book(ctx), None
        req = self._current(book, uuid, str(params.get("digest") or ""))
        if by_hand(req):                            # NS1c: never through the Executor, which routes these
            return self._approve_by_hand(ctx, book, req, again=bool(params.get("again")))
        if req.get("kind") in TOOL_KINDS:
            return self._approve_by_tool(ctx, book, req)
        if req.get("kind") not in EXECUTED_KINDS:
            raise ValueError(f"approving a {req.get('kind')!r} request here is not built yet: answer it with a note")
        st = self._state(uuid)
        at = self.now()[:10]                        # the day, as the processor records it
        if st.get("executed"):                      # carried out before; only its status did not get recorded
            done = st["executed"]
        else:
            if st.get("begun") and not params.get("again"):
                raise ValueError("an approval of this request began and did not report back: it may have been "
                                 "carried out (a transfer, a book). Check, then approve again only if it was not")
            self._save(uuid, {"begun": self.now()})
            if executor is None:
                executor = self._executor(ctx, book)
            # a top_up the processor routed (over a limit, an agent's): the custodian's approval is the authority, up
            # to the level THEY name (`fund_to`, plancks; never more than asked), still sending only the shortfall
            # (`Executor._top_up`, by_hand)
            res = executor.execute(req, at=at, top_up={"by_hand": True, "fund_to": _fund_to(params)}) \
                if req.get("kind") == "top_up" else executor.execute(req, at=at)
            status = _STATUS.get(getattr(res.status, "value", str(res.status)))
            if status is None:                      # ROUTE / FAILED: not carried out; the request stays open
                self._save(uuid, {})
                raise RuntimeError(f"not carried out: {res.reason or res.status}")
            done = {"status": status, "result": getattr(res, "result", None)}
            self._save(uuid, {"begun": st.get("begun") or self.now(), "executed": done})
        book.update_request_status(req["uuid"], done["status"], created_at=req["created_at"], signer=ctx.signer,
                                   committed_at=at, result=done.get("result"))
        self._save(uuid, {"executed": done, "recorded": self.now()})
        return {"request": uuid, "kind": req.get("kind"), **done}

    def reject_request(self, ctx: Any, params: dict) -> dict:
        """Decline a PENDING request (status rejected), or close a pending or in-progress one with a note (status
        closed): filed on the request's own leaf and delivered into the requester's own book."""
        uuid = str(params.get("uuid") or "")
        book = self._book(ctx)
        req = self._current(book, uuid, str(params.get("digest") or ""))
        text = str(params.get("response") or "").strip()
        if not text:
            raise ValueError("an answer says why (the requester reads it)")
        status = "closed" if params.get("status") == "closed" else "rejected"
        if status == "rejected" and req.get("status") != "pending":
            raise ValueError("it is in progress (its grant is on the chain already): close it with a note instead")
        st = self._state(uuid)
        if st.get("begun") and not st.get("recorded"):
            raise ValueError("an approval of this request began: finish it (approve again) before answering otherwise")
        dropped = None
        if req.get("kind") == "deliver_message":     # D3: a rejected (or closed) held message is DROPPED, first —
            dropped = self._drop_held(ctx, book, req, text)   # only for a request the post office provably filed
        if self._build is not None:
            return {"request": uuid, "status": status, "response": text,
                    **({"message": dropped} if dropped is not None else {})}
        from bootstrap.correspondence_delivery import ResponseDeliverer
        from custodian_toolbox.registry import dispatch
        deliver = ResponseDeliverer(ctx.stack.raw, ctx.signer, verify=self._verify())
        out = dispatch("respond_to_request", ctx, {"request": req, "response": text, "request_book": self.rb,
                                                   "request_channel": self.rc, "status": status,
                                                   "deliver_response": deliver.try_deliver})
        return {"request": uuid, "status": status, "delivered": (out or {}).get("delivered")}

    # ---- join_project, connect_book and discover (L6b) -------------------------------------------------

    def _tool(self, name: str, ctx: Any, params: dict) -> dict:
        if self._dispatch is None:
            from custodian_toolbox.registry import dispatch
            self._dispatch = dispatch
        return self._dispatch(name, ctx, params) or {}

    def _seams_of(self, ctx: Any, book: Any) -> dict:
        if self._seams is not None:
            return self._seams(ctx, book)
        return _request_seams(ctx, self, book)      # pragma: no cover — live

    def _filed_by_requester(self, seams: dict, req: dict) -> None:
        """The requester's own signed commit filed this leaf (the processor's binding): a request someone else
        wrote in their name is not carried out, whatever it asks."""
        try:
            seams["bind"](req)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"it cannot be shown that {req.get('requester')} filed this request "
                             f"({type(e).__name__}: {str(e)[:200]}): not carried out") from None

    def _approve_by_tool(self, ctx: Any, book: Any, req: dict) -> dict:
        """join_project: the role on the project (filed in the ledger, the requester seated on its books), then
        the request closed with what was done, delivered into their book. connect_book: the tool re-reads the
        request, seats the address on the book the CHAIN names, and advances the request itself."""
        kind, uuid, seams = req.get("kind"), req.get("uuid"), self._seams_of(ctx, book)
        self._filed_by_requester(seams, req)
        if kind == "deliver_message":
            return self._release_held(ctx, book, req)
        if kind == "join_project":
            p = req.get("params") or {}
            st = self._state(uuid)
            if st.get("executed"):                  # joined before; only the close did not land
                out = st["executed"]
            else:
                out = self._tool("join_project", ctx, {
                    "operator": req.get("requester"), "custodian": self.custodian, "inventory_book_uuid": self.inv,
                    "inventory_channel": self.inv_ch, "project_id": p.get("project_id"),
                    "project_uuid": p.get("project_uuid"), "role": p.get("role")})
                if out.get("status") in ("routed", "refused", "failed"):
                    raise RuntimeError(f"not carried out: {out.get('reason') or out.get('status')}")
                out = {k: out.get(k) for k in ("project_id", "role", "reason")}
                # recorded BEFORE the close: a close that fails leaves "carried out, not closed", never "failed"
                self._save(uuid, {"begun": self.now(), "executed": out})
            said = (f"joined project {out.get('project_id') or p.get('project_id')} as {out.get('role') or p.get('role')}"
                    + (f". {out['reason']}" if out.get("reason") else ""))
            base = {"request": uuid, "kind": kind, "role": out.get("role"), "project_id": out.get("project_id")}
            try:
                closed = self._tool("respond_to_request", ctx, {
                    "request": req, "response": said, "request_book": self.rb, "request_channel": self.rc,
                    "status": "closed", "deliver_response": seams.get("response")})
            except Exception as e:  # noqa: BLE001 — the join stands; say so, and let Approve again close it
                return {**base, "status": "joined",
                        "note": f"joined, but the request could not be closed ({type(e).__name__}: {str(e)[:200]}): "
                                "approve it again to close it (the join is not repeated)"}
            self._save(uuid, {"executed": out, "recorded": self.now()})
            return {**base, "status": "closed", "delivered": closed.get("delivered"),
                    "note": None if closed.get("delivered") else
                    f"joined and closed, but the answer did not reach their book: {closed.get('reason') or 'not delivered'}"}
        out = self._tool("connect_book", ctx, {"request": req, "request_book": self.rb, "request_channel": self.rc,
                                               "deliver": seams.get("key")})
        if out.get("status") == "failed":
            raise RuntimeError(f"PARTLY carried out, and the request is recorded failed: {out.get('reason')}. What "
                               f"landed: {str(out.get('result') or out.get('grants') or '')[:300]}. Check the book's access")
        if out.get("status") != "done":
            raise RuntimeError(f"not carried out: {out.get('reason') or out.get('status')}")
        return {"request": uuid, "kind": kind, "status": "done", "note": out.get("reason")}

    # ---- deliver_message (organization plan D3): release or drop a held message ---------------------------------

    def _post_office(self, ctx: Any, req: dict) -> Any:
        """The post office drain, for a deliver_message the POST OFFICE filed (never one another actant wrote)."""
        if req.get("requester") != self.postoffice:
            raise ValueError(f"this deliver_message was not filed by the post office ({self.postoffice}): nothing "
                             "is released or dropped for it")
        if self._releaser is None:
            raise ValueError("the post office spool is not wired to this machine (POSTOFFICE_BUCKET): nothing was "
                             "released or dropped")
        return self._releaser(ctx)

    def _release_held(self, ctx: Any, book: Any, req: dict) -> dict:
        """RELEASE the held message (the drain re-checks its sha256, its sender and the recipient's current policy
        before it files), then record the request: done when delivered, rejected when the recipient's policy now
        drops the sender (the message is dropped). A refusal leaves both the message and the request as they were.
        A second approval finds it released already and delivers nothing again."""
        p = req.get("params") or {}
        try:
            out = self._post_office(ctx, req).release_held(str(p.get("held_id") or ""), request=req, auto=False)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"not released: {type(e).__name__}: {str(e)[:300]}") from None
        outcome = out.get("status")
        status = "done" if outcome in ("delivered", "already_released") else "rejected"
        result = {"held_id": p.get("held_id"), "outcome": "delivered" if status == "done" else "dropped"}
        book.update_request_status(req["uuid"], status, created_at=req["created_at"], signer=ctx.signer,
                                   committed_at=self.now()[:10], result=result)
        return {"request": req.get("uuid"), "kind": "deliver_message", "status": status, "result": result,
                "note": out.get("reason")}

    def _drop_held(self, ctx: Any, book: Any, req: dict, text: str) -> dict:
        """Drop the held message a declined deliver_message points at — ONLY when the post office provably filed
        this request (its requester, and the binding proves the filing commit; gate M3). A copy someone else staged
        (naming the post office or not) is answered and closed like any request, and NO held message is touched.
        A held message whose bytes no longer match the request is not dropped either (the drain refuses)."""
        p = req.get("params") or {}
        if req.get("requester") != self.postoffice:
            return {"status": "not_dropped", "why": "not filed by the post office: only this request is answered"}
        try:
            self._seams_of(ctx, book)["bind"](req)
        except Exception as e:  # noqa: BLE001
            return {"status": "not_dropped",
                    "why": f"its filing cannot be proven ({type(e).__name__}): only this request is answered"}
        post = self._post_office(ctx, req)
        try:
            return post.drop_held(str(p.get("held_id") or ""), request=req, reason=text[:300])
        except ValueError as e:
            return {"status": "not_dropped", "why": str(e)[:300]}
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"the held message could not be dropped ({type(e).__name__}): nothing was answered"
                               ) from None

    # ---- create_namespace and a create_book in a namespace (NS1c): the custodian's own approval -----------------

    def _by_hand_params(self, ctx: Any, req: dict, seams: dict) -> tuple:
        """The toolbox tool and its params for a by-hand request, checked before anything is begun. The ledger and
        the key custody are this archive's (the custodian's principal book); the custodian signs."""
        kind, p, now = req.get("kind"), req.get("params") or {}, self.now()
        ledger = {"keyring_path": self.keyring_path, "custody_book_uuid": self.inv, "custody_channel": self.inv_ch,
                  "inventory_book_uuid": self.inv, "inventory_channel": self.inv_ch, "configurator": self.custodian,
                  "committed_at": now}
        if kind == "create_namespace":
            # exactly the request's fields: the tool re-checks each (a bool is a bool; display a non-empty name)
            return "create_namespace", {"path": req.get("target"), "display": p.get("display"),
                                        "sealed": p.get("sealed"), "admin": p.get("admin"),
                                        "request_uuid": req.get("uuid"), "requester": req.get("requester"), **ledger}
        if p.get("drive") is True:
            raise ValueError("it also asks to connect the drive, which this machine does not hold: close it with a "
                             "note (nothing was done)")
        project = p.get("project_id") or p.get("app_id")
        if not project and (p.get("project_uuid") or p.get("app_uuid")):
            raise ValueError("it names its project only by uuid; books are filed by project id: close it with a note "
                             "asking them to re-file naming the project_id (nothing was done)")
        tool_params = {"requester": req.get("requester"), "namespace": p.get("namespace"),
                       **({"owning_project": project} if project else {}), "purpose": p.get("purpose") or "",
                       "request_uuid": req.get("uuid"), "deliver": seams.get("key"),
                       # the custodian's own approval: D13's own-namespace limit is a STANDING rule's, never a human's
                       "own_namespace_only": False, **ledger}
        if p.get("writer") is not None:
            tool_params.update(writer=p["writer"], request=req)      # the tool checks the two agree
        return "create_book", tool_params

    def _approve_by_hand(self, ctx: Any, book: Any, req: dict, *, again: bool = False) -> dict:
        """Carry out a `create_namespace` or a namespace `create_book` the custodian approved, with the toolbox's own
        tool (NS1c) — after proving the requester filed it. Recorded as BEGUN before the tool runs and EXECUTED right
        after, then the status is filed on the request (signed by the custodian), like the processor's kinds. Both
        tools adopt what an earlier run of the same request made, so "Approve again" never makes a second one."""
        kind, uuid, seams = req.get("kind"), str(req.get("uuid") or ""), self._seams_of(ctx, book)
        self._filed_by_requester(seams, req)
        st = self._state(uuid)
        if st.get("executed"):                      # carried out before; only its status did not get recorded
            done = st["executed"]
        else:
            if st.get("begun") and not again:
                raise ValueError("an approval of this request began and did not report back: check what it made, then "
                                 "approve again (the tool adopts what that run made; it never makes a second one)")
            name, tool_params = self._by_hand_params(ctx, req, seams)
            self._save(uuid, {"begun": self.now()})
            out = self._tool(name, ctx, tool_params)
            status = _STATUS.get(str(out.get("status")))
            if status is None or status == "rejected":
                self._save(uuid, {})                # not carried out: the request stays open
                raise RuntimeError(f"not carried out: {out.get('reason') or out.get('status')}")
            if name == "create_namespace":
                result = {k: out.get(k) for k in ("path", "channel_id", "book_uuid") if out.get(k) is not None}
                result["admin_seated"] = bool(out.get("admin_seated"))
            else:
                b = out.get("book") or {}
                result = {"book_uuid": b.get("book_uuid"), "channel_id": b.get("channel_id"),
                          "namespace": out.get("namespace"), "namespace_channel": out.get("namespace_channel"),
                          "project": out.get("project")}
                if out.get("writer"):
                    result["writer"] = out["writer"]
            done = {"status": status, "result": result}
            self._save(uuid, {"begun": st.get("begun") or self.now(), "executed": done})
        book.update_request_status(req["uuid"], done["status"], created_at=req["created_at"], signer=ctx.signer,
                                   committed_at=self.now()[:10], result=done.get("result"))
        self._save(uuid, {"executed": done, "recorded": self.now()})
        note = None
        if kind == "create_book" and done["status"] == "in_progress":
            note = ("the book is made, but its key could not be sealed to them yet (no verified principal): give them "
                    "access on the Books page once they have joined through a Reading Room")
        return {"request": uuid, "kind": kind, **done, "note": note}

    def discover_choices(self, ctx: Any, params: dict) -> dict:
        """What the custodian may pick from to answer a discover ask: the ledger's projects, or one project's
        books. Only what is picked is ever shared (share_discovery seals exactly that list)."""
        book = self._book(ctx)
        req = self._current(book, str(params.get("uuid") or ""), str(params.get("digest") or ""))
        return {"request": self._ask_view(req), "choices": self._choices(ctx, req)}

    @staticmethod
    def _ask_view(req: dict) -> dict:
        return {"uuid": req.get("uuid"), "requester": req.get("requester"), "scope": (req.get("params") or {}).get("scope"),
                "project_uuid": (req.get("params") or {}).get("project_uuid"), "digest": ask_digest(req)}

    def _choices(self, ctx: Any, req: dict) -> list:
        if req.get("kind") != "discover":
            raise ValueError("only a discover request is answered with a share")
        p = req.get("params") or {}
        scope = p.get("scope")
        ledger = {"inventory_book_uuid": self.inv, "inventory_channel": self.inv_ch}
        if scope == "projects":
            out = self._tool("list_projects", ctx, ledger)
            if "projects" not in out:
                raise ValueError(str(out.get("reason") or "the projects could not be read"))
            return [{"project_id": r.get("project_id"), "project_uuid": r.get("project_uuid"),
                     **({"display": r["display"]} if r.get("display") else {})}
                    for r in out["projects"] if isinstance(r, dict) and r.get("project_uuid")
                    and r.get("status") != "retired"]
        if scope == "books":
            if not p.get("project_uuid"):
                raise ValueError("a books ask names its project (project_uuid)")
            out = self._tool("list_books", ctx, {"project_uuid": p["project_uuid"], "scope": "project", **ledger})
            if "books" not in out:
                raise ValueError(str(out.get("reason") or "the project's books could not be read"))
            return [{"book_uuid": r.get("book_uuid"), "channel_id": int(r["channel_id"]),
                     **({"purpose": r["purpose"]} if r.get("purpose") else {})}
                    for r in out["books"] if isinstance(r, dict) and r.get("book_uuid")
                    and isinstance(r.get("channel_id"), int) and r.get("status", "active") == "active"]
        raise ValueError(f"a {scope!r} ask is not answered on this machine: close it with a note")

    def share(self, ctx: Any, params: dict) -> dict:
        """Answer a discover ask with exactly the entries the custodian picked: sealed into the requester's own
        book (their /discovery lane), then the ask closed with a count (never the coordinates)."""
        book = self._book(ctx)
        req = self._current(book, str(params.get("uuid") or ""), str(params.get("digest") or ""))
        picked = [str(x) for x in (params.get("picked") or [])]
        choices = self._choices(ctx, req)
        key = "project_uuid" if (req.get("params") or {}).get("scope") == "projects" else "book_uuid"
        shared = [c for c in choices if c[key] in set(picked)]
        if len(shared) != len(set(picked)):
            raise ValueError("a pick is not among what this archive holds now: look again")
        seams = self._seams_of(ctx, book)
        self._filed_by_requester(seams, req)        # coordinates go only to the one who asked
        out = self._tool("share_discovery", ctx, {
            "request": req, "shared": shared, "request_book": self.rb, "request_channel": self.rc,
            "deliver_discovery": seams.get("discovery")})
        if out.get("status") != "delivered":
            raise RuntimeError(f"not shared: {out.get('reason') or out.get('status')}")
        return {"request": req.get("uuid"), "shared_count": out.get("shared_count"), "closed": out.get("closed"),
                "note": None if out.get("closed") else out.get("reason")}

    # ---- the top-up ledger: payments whose outcome is unknown --------------------------------------------------

    def top_up_unsettled(self, ctx: Any, params: dict) -> dict:  # noqa: ARG002
        """The top-up payments the custodian's ledger holds as reserved or unknown (a crash, or a transfer that
        raised): each stays counted against the lane's limits, and its request routes, until a person clears it."""
        ledger = _top_up_ledger()
        if ledger is None:
            raise ValueError("no top-up ledger is configured here (TOP_UP_LEDGER_PATH)")
        return {"unsettled": ledger.unsettled()}

    def clear_top_up_payment(self, ctx: Any, params: dict) -> dict:  # noqa: ARG002
        """Clear ONE reserved or unknown top-up payment, after checking the chain showed it did NOT land (the
        requester's balance and the custodian's transfers). It stops counting, and the request may be approved
        again. `token` names the reservation as `top_up_unsettled` listed it; `note` says what the chain showed."""
        ledger = _top_up_ledger()
        if ledger is None:
            raise ValueError("no top-up ledger is configured here (TOP_UP_LEDGER_PATH)")
        key = str(params.get("key") or "")
        if not ledger.clear(key, params.get("token"), str(params.get("note") or "")):
            raise ValueError(f"no reserved or unknown payment {key!r} with that token in the ledger (a paid one is "
                             f"never cleared; list them again with top_up_unsettled)")
        return {"cleared": key}

    def confirm_top_up_payment(self, ctx: Any, params: dict) -> dict:  # noqa: ARG002
        """Mark ONE reserved or unknown top-up payment PAID, after checking the chain showed it landed (`block`).
        It keeps counting against the lane's limits, and the machine is no longer held as "in flight"."""
        ledger = _top_up_ledger()
        if ledger is None:
            raise ValueError("no top-up ledger is configured here (TOP_UP_LEDGER_PATH)")
        key = str(params.get("key") or "")
        if not ledger.confirm(key, params.get("token"), str(params.get("note") or ""),
                              block=params.get("block") or None):
            raise ValueError(f"no reserved or unknown payment {key!r} with that token in the ledger (list them "
                             f"again with top_up_unsettled)")
        return {"confirmed": key}

    def prepare_namespace(self, ctx: Any, params: dict) -> dict:
        """N1: FILE a `create_namespace` request, the custodian as its requester, for the person's click in the console
        (a namespace is always a human decision: a standing rule never matches it). Makes NOTHING on a chain and writes
        no ledger row; the click runs `create_namespace` through the by-hand path (`_by_hand_params`), keyed on this
        request's uuid. Idempotent: the uuid is the setup's (`orgsetup.request_uuid`), so a request already in the book is
        reported, never filed twice; one the person REJECTED is not filed again behind their back (it says so).
        Answers `{status: filed|already_filed|declined|gone, request_uuid, request_status?, reason?}`: `declined` is a request the
        person decided against (or closed), `gone` one that was approved and carried out but whose namespace is not there. Neither is
        filed again, and neither stops the setup: the other namespaces still go ahead."""
        from physical.requests import build_request
        path, rid = str(params.get("path") or "").strip(), str(params.get("request_uuid") or "")
        if not path or not rid:
            raise ValueError("a namespace has a path, and the act names itself (request_uuid)")
        display, sealed = params.get("display") or path.rsplit("/", 1)[-1], params.get("sealed", False)
        body = {"display": str(display), "sealed": sealed, "admin": False}   # admin False: nobody is seated by filing it;
        # `build_request` walls path and params with the request kind's own validator, so a bad ask raises here
        book = self._book(ctx)
        for r in book.list_requests():
            if r.get("uuid") == rid:
                st = r.get("status")
                if st in OPEN_REQUEST_STATUSES:
                    return {"status": "already_filed", "request_uuid": rid, "request_status": st}
                if st == "done":                            # approved and carried out, yet the caller found no namespace
                    return {"status": "gone", "request_uuid": rid, "request_status": st,
                            "reason": f"its request was approved and carried out, but {path} is not on the chain now; "
                                      f"it is not filed again by itself (look at the request in the console's Inbox)"}
                return {"status": "declined", "request_uuid": rid, "request_status": st,
                        "reason": f"its request was {st} earlier; it is not filed again without you "
                                  f"(look at it in the console's Inbox)"}
        now = self.now()
        book.file_request(build_request("create_namespace", path, self.custodian, created_at=now, uuid=rid,
                                        params=body), signer=ctx.signer, committed_at=now)
        return {"status": "filed", "request_uuid": rid, "request_status": "pending"}

    def namespace_request(self, ctx: Any, params: dict) -> dict:
        """N3 (a read): where the setup's own `create_namespace` request for `request_uuid` stands. `{status: none}` when no
        such request is in the book, else its status (`pending`, `in_progress`, `done`, `rejected`, ...). The person-add
        plan reads it to tell a folder THIS setup made (a resume after the click) from one someone else holds."""
        rid = str(params.get("request_uuid") or "")
        if not rid:
            raise ValueError("a request is named by its uuid")
        for r in self._book(ctx).list_requests():
            if r.get("uuid") == rid and r.get("kind") == "create_namespace":
                return {"status": r.get("status") or "none", "request_uuid": rid}
        return {"status": "none", "request_uuid": rid}

    def tools(self) -> dict:
        return {"requests": self.requests, "approve_request": self.approve_request,
                "prepare_namespace": self.prepare_namespace, "namespace_request": self.namespace_request,
                "reject_request": self.reject_request, "discover_choices": self.discover_choices,
                "share": self.share, "top_up_unsettled": self.top_up_unsettled,
                "clear_top_up_payment": self.clear_top_up_payment,
                "confirm_top_up_payment": self.confirm_top_up_payment}


# ---- books, projects and access (L6a) --------------------------------------------------------------------

class _no_gate:
    """The gate of a toolbox with no console-hand key configured: it still knows a person's folder, and refuses it."""

    def __init__(self, deployment: str):
        self.deployment = deployment

    def is_person_folder(self, path: Any) -> bool:
        from custodian_toolbox.org.folder_gate import FolderGate  # noqa: PLC0415
        return FolderGate.is_person_folder(self, path)

    def make(self, params: dict, do: Callable) -> dict:
        from custodian_toolbox.org import approval as appr  # noqa: PLC0415
        raise appr.ApprovalRefused("this toolbox has no console-hand key configured, so it cannot verify the console's "
                                   "approval, so this tool makes no person's folder (the by-hand request route is not covered: A4c). Nothing was made")


class Books:
    """The custodian's own acts on its archive's books (no member asked): projects, books, who may read or write a
    book, giving an address access (the chain seat, then the book's key sealed to their verified principal), and
    revoking an address everywhere. Each wraps the toolbox's own tool; each signature is the custodian's (wallet or
    `arann sign`)."""

    def __init__(self, *, admissions: "Admissions", keyring_path: str, dispatch: Optional[Callable] = None,
                 deliverer: Optional[Callable] = None, checker: Optional[Callable] = None,
                 folder_gate: Optional[Callable] = None):
        self.adm = admissions
        self.keyring_path = keyring_path
        self._gate = folder_gate                     # A4b: `FolderGate` (live) or None: then no person's folder is made here
        self._dispatch = dispatch
        self._deliverer = deliverer                  # tests: deliverer(ctx) -> object with try_deliver(book, address)
        self._checker = checker                      # tests: checker(ctx, book, address) -> _recipient_check's shape

    def _run(self, name: str, ctx: Any, params: dict) -> Any:
        if self._dispatch is None:
            from custodian_toolbox.registry import dispatch
            self._dispatch = dispatch
        return self._dispatch(name, ctx, params)

    @property
    def _ledger(self) -> dict:
        d = self.adm._dep
        return {"inventory_book_uuid": d["custodian_principal_book"], "inventory_channel": d["custodian_principal_channel"]}

    @property
    def _custody(self) -> dict:
        return {"keyring_path": self.keyring_path, "custody_book_uuid": self._ledger["inventory_book_uuid"],
                "custody_channel": self._ledger["inventory_channel"], **self._ledger}

    def projects(self, ctx: Any, params: dict) -> dict:
        out = self._run("list_projects", ctx, dict(self._ledger)) or {}
        if out.get("status") == "routed" or "projects" not in out:
            # a read that failed is said, never shown as "no projects"
            raise ValueError(str(out.get("reason") or "the projects could not be read"))
        return {"projects": [p for p in out["projects"] if isinstance(p, dict) and p.get("status") != "retired"]}

    def create_project(self, ctx: Any, params: dict) -> dict:
        pid = str(params.get("project_id") or "").strip()
        if not pid:
            raise ValueError("a project has an id")
        # NS2a: a namespace the console names rides through; the tool resolves it (ledger + chain) before any
        # write and refuses one it cannot honour, which surfaces here as an error, never a project elsewhere.
        ns = str(params.get("namespace") or "").strip() or None
        out = self._run("create_project", ctx, {"requester": self.adm.custodian, "configurator": self.adm.custodian,
                                               "project_id": pid, "display": params.get("display") or None,
                                               **({"namespace": ns} if ns else {}),
                                               **self._custody}) or {}
        if out.get("status") in ("routed", "refused", "failed"):
            raise ValueError(str(out.get("reason") or out.get("status")))
        # "in_progress" with seals means only that no key was delivered to the requester: here the requester is
        # the custodian, who already holds both keys. The project and its books stand.
        out.pop("seals", None)
        out["note"] = (f"made the project {out.get('project_id') or pid} with its code and data books"
                       + (" (it already existed: adopted)" if out.get("adopted") else ""))
        return out

    def create_book(self, ctx: Any, params: dict) -> dict:
        """A book in one of the custodian's projects. `request_uuid` (made once per act by the console, and carried
        by its "Finish this book") makes a re-run ADOPT the book it made, not make a second one."""
        project, rid = str(params.get("owning_project") or ""), str(params.get("request_uuid") or "")
        ns = str(params.get("namespace") or "").strip() or None
        # NS2a / D7: a book belongs to a project, or lives in a namespace with none (this console IS the
        # custodian's own hand, which is the approval Q-A3 asks for).
        if not (project or ns) or not rid:
            raise ValueError("a book belongs to a project or a namespace, and the act names itself (request_uuid)")
        out = self._run("create_book", ctx, {
            "requester": self.adm.custodian, "configurator": self.adm.custodian,
            **({"owning_project": project} if project else {}), **({"namespace": ns} if ns else {}),
            "purpose": str(params.get("purpose") or ""), "request_uuid": rid, **self._custody}) or {}
        if out.get("status") in ("routed", "refused", "failed"):
            raise ValueError(str(out.get("reason") or out.get("status")))
        return out

    def create_namespace(self, ctx: Any, params: dict) -> dict:
        """A namespace the custodian makes on its own archive (NS2b): the toolbox's `create_namespace`, keyed on the
        act's own `request_uuid` so a re-run adopts what it made. `display` names it, `sealed` seals it on chain.
        The custodian is the requester here, so there is nobody else to seat as its admin. `dry_run: true` runs the
        tool's own checks and writes nothing (the plan the setup shows before the person's yes)."""
        path, rid = str(params.get("path") or "").strip(), str(params.get("request_uuid") or "")
        if not path or not rid:
            raise ValueError("a namespace has a path, and the act names itself (request_uuid)")
        sealed = params.get("sealed", False)
        if type(sealed) is not bool:
            raise ValueError("sealed is true or false")
        dry = params.get("dry_run", False)
        if type(dry) is not bool:
            raise ValueError("dry_run is true or false")
        def make() -> dict:
            return self._run("create_namespace", ctx, {
                "path": path, "dry_run": dry, "display": params.get("display") or None, "sealed": sealed, "admin": False,
                "request_uuid": rid, "requester": self.adm.custodian, "configurator": self.adm.custodian,
                "keyring_path": self.keyring_path, "custody_book_uuid": self._ledger["inventory_book_uuid"],
                "custody_channel": self._ledger["inventory_channel"], **self._ledger}) or {}
        # A4b: a DIRECT call for a PERSON's folder (parann/<this archive>/<slug>) is made here only with the console's approval,
        # verified by this hand (`FolderGate`; told apart by the path, never by the caller's word). NOT covered (A4c): the
        # by-hand request route (`Requests._approve_by_hand`) calls the registry tool itself and is not gated. Every other path, and any dry run
        # (which writes nothing), goes straight through as before.
        gate = self._gate or _no_gate(self.adm.deployment)
        out = gate.make(params, make) if not dry and gate.is_person_folder(path) else make()
        if out.get("status") in ("routed", "refused", "failed"):
            raise ValueError(str(out.get("reason") or out.get("status")))
        return out

    def book_access(self, ctx: Any, params: dict) -> dict:
        out = self._run("list_book_access", ctx, {"channel_id": int(params.get("channel_id"))}) or {}
        if out.get("status") == "routed" or ("actants" not in out and "listeners" not in out):
            raise ValueError(str(out.get("reason") or "the book's access lists could not be read"))
        return out

    def access_check(self, ctx: Any, params: dict) -> dict:
        """Before anything is signed: does this archive hold the book's key, is the address a member (or one the
        directory marks revoked), and can the key be sealed to them (a verified principal on the seating record)?"""
        from content.addresses import is_ss58
        book, address = str(params.get("book_uuid") or ""), str(params.get("address") or "")
        if not is_ss58(address):
            raise ValueError("not an address (its checksum does not match)")
        check = self._checker if self._checker else (lambda c, b, a: _recipient_check(c, self.adm, b, a))
        return check(ctx, book, address)

    def give_access(self, ctx: Any, params: dict) -> dict:
        """Seat `address` on the book (read: listener; write: actant AND listener), then seal the book's key to
        their verified principal. Refused before anything is signed: a book that must never be handed out, a key
        this archive does not hold, an address the directory marks revoked, and (unless `seat_only`) an address
        the key cannot be sealed to."""
        from custodian_toolbox.tools.invites import book_refusal
        book, address, access = str(params.get("book_uuid") or ""), str(params.get("address") or ""), params.get("access")
        channel = int(params.get("channel_id"))
        if access not in ("read", "write"):
            raise ValueError("access is read or write")
        refusal = book_refusal(ctx.stack, self.adm.dep, book, channel)
        if refusal:
            raise ValueError(refusal)
        check = self.access_check(ctx, {"book_uuid": book, "address": address})
        if not check.get("held"):
            raise ValueError("this archive does not hold that book's key, so it cannot give it: nothing was signed")
        if check.get("revoked"):
            raise ValueError(f"{address} is marked revoked in the people directory (a lost or retired device): "
                             "nothing was signed")
        seat_only = bool(params.get("seat_only"))
        if not check.get("receivable") and not seat_only:
            raise ValueError(f"the key cannot be sealed to them: {check.get('reason')}. Nothing was signed; give "
                             "access again once they have joined, or choose to seat them without the key")
        seats = (["actant", "listener"] if access == "write" else ["listener"])
        for tier in seats:
            self._run("grant", ctx, {"channel_id": channel, "address": address, "tier": tier})
        delivered, why = False, check.get("reason")
        if check.get("receivable"):
            try:
                deliverer = self._deliverer(ctx) if self._deliverer else _key_deliverer(ctx, self.adm)
                delivered = bool(deliverer.try_deliver(book, address))
                why = None if delivered else "the seal was held back (see the toolbox log)"
            except Exception as e:  # noqa: BLE001 — the seats stand; the key is a second step, said plainly
                why = f"sealing the key failed ({type(e).__name__}: {str(e)[:200]})"
        return {"book_uuid": book, "address": address, "access": access, "seated": seats, "key_delivered": delivered,
                "member": check.get("member"),
                "note": None if delivered else (f"seated, but the book's key was not delivered: {why}. Give access "
                                                "again once they have joined through a Reading Room")}

    def revoke_preview(self, ctx: Any, params: dict) -> dict:
        return self._run("revoke_access", ctx, self._revoke_params(params, dry_run=True)) or {}

    def revoke(self, ctx: Any, params: dict) -> dict:
        out = self._run("revoke_access", ctx, self._revoke_params(params, dry_run=False)) or {}
        if out.get("status") in ("refused", "failed"):
            raise ValueError(str(out.get("reason") or out.get("status")))
        return out

    def _revoke_params(self, params: dict, *, dry_run: bool) -> dict:
        address = str(params.get("address") or "")
        if not address:
            raise ValueError("revoke names an address")
        dep = self.adm.dep
        return {"address": address, "deployment": dep, "directory": dep.get("directory_databook"),
                "reason": params.get("reason") or None, "dry_run": dry_run}

    def grant_book(self, ctx: Any, params: dict) -> Any:
        """The toolbox's `grant_book` with this archive's deployment (B1d: it says whether the requester is an
        agent; the toolbox refuses the grant without it). A directory file that is there but names no book is not
        "no directory": the grant is refused, as the processor's standing rule routes on the same file."""
        import os as _os
        if self.adm.directory() is None and _os.path.lexists(self.adm._dir_path()):
            return {"tool": "grant_book", "status": "routed",
                    "reason": f"{self.adm._dir_path()} is there but names no directory book {{uuid, channel}}; "
                              f"fix it (or remove it if this archive has no directory) — nothing was written"}
        return self._run("grant_book", ctx, {**params, "deployment": self.adm.dep})

    def tools(self) -> dict:
        return {"grant_book": self.grant_book,
                "projects": self.projects, "create_project": self.create_project, "create_book": self.create_book,
                "create_namespace": self.create_namespace, "book_access": self.book_access, "access_check": self.access_check, "give_access": self.give_access,
                "revoke_preview": self.revoke_preview, "revoke_address": self.revoke}


def _key_deliverer(ctx: Any, adm: "Admissions") -> Any:  # pragma: no cover — live
    from custodian_toolbox.deliverers import KeyDeliverer
    d = adm._dep
    return KeyDeliverer(ctx.stack.raw, ctx.signer, verify=adm._verify(),
                        seat_registry={"custodian_principal_book": d["custodian_principal_book"],
                                       "custodian_principal_channel": d["custodian_principal_channel"]},
                        after_delivered=_catch_up_after_key(ctx))


def _recipient_check(ctx: Any, adm: "Admissions", book: str, address: str) -> dict:  # pragma: no cover — live
    """{held, member, revoked, receivable, reason}: what give_access checks before it signs anything."""
    stack = ctx.stack.raw
    try:
        stack.key_for(book)
        held = True
    except KeyError:
        held = False
    member, revoked = None, False
    dep = adm.dep
    if dep.get("directory_databook"):
        from custodian_toolbox.tools.revocation import _open_directory
        try:
            row = _open_directory(ctx, dep["directory_databook"], dep)[2].resolve(address)
        except Exception:  # noqa: BLE001 — an unreadable directory is said, not taken as "not a member"
            row, member = None, "unknown (the people directory could not be read)"
        if row:
            member, revoked = row.get("handle"), row.get("status") == "revoked"
    receivable, reason = False, "they have no principal book on this chain yet"
    pc = stack.mnembook.principal_channel_of(address)
    if pc:
        from custodian_toolbox.seat_record import HOLD_REASONS, seat_verdict
        d = adm._dep
        try:
            v = seat_verdict(chain=stack.mnembook, stack=stack, address=address, principal_channel=int(pc),
                             deployment={"custodian_principal_book": d["custodian_principal_book"],
                                         "custodian_principal_channel": d["custodian_principal_channel"]},
                             verify=adm._verify(), require_recorded_key=False)
            if v["hold"] or v["no_key"]:
                reason = HOLD_REASONS.get(v["hold"], "no principal key that verifies at its fixed path")
            else:
                receivable, reason = True, None
        except Exception as e:  # noqa: BLE001
            reason = f"their seating record could not be read ({type(e).__name__})"
    return {"held": held, "member": member, "revoked": revoked, "receivable": receivable, "reason": reason}


def _sr25519_verify() -> Callable:  # pragma: no cover — live
    from substrateinterface import Keypair

    def v(address: str, msg: bytes, sig: str) -> bool:
        try:
            return Keypair(ss58_address=address).verify(msg, bytes.fromhex(sig.removeprefix("0x")))
        except Exception:  # noqa: BLE001
            return False
    return v


def with_service_copies(ctx: Any, custodian: str, verify: Optional[Callable] = None,
                        memory_path: Optional[str] = None) -> Any:
    """Wire the service copies on a ToolContext (namespaces-and-services §8): `DeploymentDeliverer` is the
    one deliverer of a service's sealed copy into an actant's principal book. `deliver_deployment` is what a
    deploy, stop, resume and retire call; `service_copies` is what a seat's catch-up calls. The custodian is
    left out of the recipients: its own inventory already holds the record. `memory_path` is where it keeps what
    it delivered, so an unchanged copy is not filed again.

    A deliverer that cannot be built (an import or setup failure) leaves the hand as it was: delivery is OFF, and
    the log says so, rather than every tool run failing."""
    try:
        from bootstrap.correspondence_delivery import DeploymentDeliverer
        copies = DeploymentDeliverer(ctx.stack.raw, ctx.signer, verify=verify or _sr25519_verify(),
                                     custodian=custodian, memory_path=memory_path)
    except Exception as exc:  # noqa: BLE001
        print(f"[toolbox] service copies are OFF: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr, flush=True)
        return ctx
    ctx.service_copies = copies
    ctx.deliver_deployment = copies.try_deliver
    return ctx


def hand_context(chain: Any, signer: Any, sudo_signer: Any, stack: Any, custodian: str, *, state_dir: str) -> Any:
    """The ToolContext a run gets: the custodian's signers and stack, sudo parked, and the service copies wired
    (`with_service_copies`), remembering what it delivered under the toolbox's state directory."""
    from custodian_toolbox.context import ToolContext
    return with_service_copies(
        ToolContext(chain=chain, signer=signer, sudo_signer=sudo_signer, sudo_parked=True, stack=stack), custodian,
        memory_path=os.path.join(state_dir, "service-copies.json"))


def _catch_up_after_key(ctx: Any) -> Callable[[str, str], Any]:
    """The `KeyDeliverer.after_delivered` hook: when the custodian answers an actant's key request it also
    delivers the current state of the services under that seat (§4, point 3)."""
    def after(book_uuid: str, requester: str) -> Any:
        from custodian_toolbox.tools.deploy import catch_up_services
        return catch_up_services(ctx, requester, book_uuid=book_uuid)
    return after


def _request_seams(ctx: Any, req: "Requests", book: Any) -> dict:  # pragma: no cover — live
    """The requester binding (as the processor's Executor proves it), and the deliverers a request's answer goes
    out through: the book key (connect_book), the answer (a closed request), the curated share (discover), each
    into the requester's own principal book."""
    from autoapprover.requester_binding import BookRequesterBinding
    from bootstrap.correspondence_delivery import DiscoveryDeliverer, ResponseDeliverer
    from custodian_toolbox.deliverers import KeyDeliverer
    stack, verify = ctx.stack.raw, req._verify()
    if req.index_url:
        from content.index_sync import IndexReadClient
        reader = IndexReadClient(req.index_url)
        row = lambda path: reader.row(book.book_uuid, path)  # noqa: E731
    else:
        row = lambda path: stack.repository.leaf_row(book.book_uuid, path)  # noqa: E731
    bind = BookRequesterBinding(book, index_row=row, verify=verify, trusted_filers={req.custodian})
    key = KeyDeliverer(stack, ctx.signer, verify=verify,
                       seat_registry={"custodian_principal_book": req.inv, "custodian_principal_channel": req.inv_ch},
                       after_delivered=_catch_up_after_key(ctx))
    return {"bind": bind, "key": key.try_deliver,
            "response": ResponseDeliverer(stack, ctx.signer, verify=verify).try_deliver,
            "discovery": DiscoveryDeliverer(stack, ctx.signer, verify=verify).try_deliver}


# ---- the people directory (L6b) ---------------------------------------------------------------------------

#: a person change the custodian makes: the toolbox tool, and the params it takes beside the directory
#: ("edit" is profile fields only: a name and the email are the custodian's own acts, `set_name` / `set_email`)
PERSON_CHANGES = {"edit": ("directory_edit_person", ("handle", "changes")),
                  "label": ("directory_label_address", ("handle", "address", "label")),
                  "merge": ("directory_merge_people", ("source", "target", "labels")),
                  "set_name": ("directory_set_name", ("handle", "first_name", "last_name", "full_name")),
                  "set_email": ("directory_set_email", ("handle", "email", "email_confirmed")),
                  "set_slug": ("directory_set_slug", ("handle", "slug"))}
#: the changes whose tool previews with `dry_run` (answering `planned` and its `digest`): the change then writes
#: with that digest as `expect_digest`, which the tool checks against the person as loaded for the write
DRY_RUN_CHANGES = ("set_name", "set_email", "set_slug")


class People:
    """The archive's people directory, as mnem.com's custodian console shows it: everyone in it, one person in
    full (each address and what their own principal book says), and the custodian's changes to a person (their
    profile; their name and their email, each its own act; an address's label; two records of one person merged). A change is always a
    PREVIEW first, whose digest the change then carries: a person that changed since is refused."""

    def __init__(self, *, admissions: "Admissions", dispatch: Optional[Callable] = None):
        self.adm = admissions
        self._dispatch = dispatch

    def _run(self, name: str, ctx: Any, params: dict) -> dict:
        if self._dispatch is None:
            from custodian_toolbox.registry import dispatch
            self._dispatch = dispatch
        return self._dispatch(name, ctx, params) or {}

    def _where(self) -> dict:
        dep = self.adm.dep
        if not dep.get("directory_databook"):
            raise ValueError("this archive has no people directory yet (Members → set it up)")
        return {"directory": dep["directory_databook"], "deployment": dep}

    @staticmethod
    def _ok(out: dict, what: str) -> dict:
        if out.get("status") in ("failed", "routed", "refused", "missing"):
            raise ValueError(str(out.get("reason") or f"{what}: {out.get('status')}"))
        return out

    def people(self, ctx: Any, params: dict) -> dict:
        return {"people": self._ok(self._run("directory_people", ctx, self._where()), "the directory").get("people") or []}

    def person(self, ctx: Any, params: dict) -> dict:
        out = self._ok(self._run("directory_person_full", ctx, {**self._where(), "handle": str(params.get("handle") or "")}),
                       "that person")
        return {k: v for k, v in out.items() if k != "tool"}

    def _change(self, ctx: Any, params: dict, *, digest: Optional[str]) -> dict:
        what = params.get("change")
        if what not in PERSON_CHANGES:
            raise ValueError("a change is edit, label, merge, set_name, set_email or set_slug")
        tool, keys = PERSON_CHANGES[what]
        args = {k: params[k] for k in keys if k in params}
        if what in DRY_RUN_CHANGES:
            if not digest:
                planned = self._ok(self._run(tool, ctx, {**self._where(), **args, "dry_run": True}), "the change")
                if planned.get("status") != "planned" or not planned.get("digest"):
                    raise ValueError("the directory did not preview this change")
                return {**planned, "status": "preview"}
            return self._ok(self._run(tool, ctx, {**self._where(), **args, "dry_run": False,
                                                  "expect_digest": digest}), "the change")
        out = self._run(tool, ctx, {**self._where(), **args, **({"preview_digest": digest} if digest else {})})
        return self._ok(out, "the change")

    def person_preview(self, ctx: Any, params: dict) -> dict:
        out = self._change(ctx, params, digest=None)
        if out.get("status") != "preview" or not out.get("digest"):
            raise ValueError("the directory did not preview this change")
        return out

    def person_change(self, ctx: Any, params: dict) -> dict:
        digest = str(params.get("digest") or "")
        if not digest:
            raise ValueError("a change carries the digest of the preview the custodian saw")
        return self._change(ctx, params, digest=digest)

    #: what `person_add` passes on to `directory_add_person`: the person's names, email, slug and id, nothing else
    #: (no `namespace`: departments are gone and nothing is granted by placement; no ledger: the tool reads none)
    ADD_KEYS = ("first_name", "last_name", "full_name", "email", "slug", "person_id", "dry_run")

    def person_add(self, ctx: Any, params: dict) -> dict:
        """A pending person, before they have any address (`directory_add_person`): `dry_run: true` first, then the
        same params with the `person_id` the dry run returned. Grants nothing: the namespaces a person gets are the
        grants on their invite. A `namespace` from an older caller is not sent on, and the answer says so. A write,
        so it runs under the toolbox's one write lock like every other directory change (the directory's indexes are
        read-modify-write)."""
        args = {k: params[k] for k in self.ADD_KEYS if k in params}
        out = self._ok(self._run("directory_add_person", ctx, {**self._where(), **args}), "adding this person")
        if params.get("namespace") is not None:
            note = ("a namespace is not given to a person when they are added (departments are gone): grant it on "
                    "their invite (create_invite with namespaces and attach_handle)")
            out = {**out, "notes": [*(out.get("notes") or []), note]}
        return out

    def tools(self) -> dict:
        return {"people": self.people, "person": self.person, "person_preview": self.person_preview,
                "person_change": self.person_change, "person_add": self.person_add}


# ---- the seat-terms lane's view and its stop switch (seat expiry X3) --------------------------------------------

class SeatTerms:
    """The processor's seat-terms lane, for the custodian's views: `seat_terms` reads it (on or off, the stop switch,
    the last cycle, the OVERDUE items: a seat still on an hour after its end), `pause_seat_terms` turns the switch on
    and `resume_seat_terms` off. Resuming removes nothing by itself: the lane catches up on its next cycle, through
    the same checks. Nothing here signs; the processor keeps the switch (it survives a restart)."""

    def __init__(self, *, processor_url: str, token: str = "", http: Optional[Callable] = None):
        self.url = (processor_url or "").rstrip("/")
        self.token = token                          # the toolbox's own token: the processor's /seat-terms routes need it
        self._http = http                           # tests: http(method, url, body, headers) -> dict

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        if self._http is not None:
            return self._http(method, f"{self.url}{path}", body, headers)
        import json as _json  # pragma: no cover — live
        import urllib.request
        req = urllib.request.Request(f"{self.url}{path}", method=method,
                                     data=_json.dumps(body).encode() if body is not None else None,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 — the archive's own processor
                return _json.loads(r.read() or b"{}")
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"the request processor is not answering ({type(exc).__name__}), so the seat-terms "
                             f"lane cannot be read or switched (arann up)") from None

    def status(self, ctx: Any, params: dict) -> dict:
        return {"seat_terms": self._call("GET", "/seat-terms")}

    def pause(self, ctx: Any, params: dict) -> dict:
        by = str(params.get("by") or "custodian")[:200]
        return {"seat_terms": self._call("POST", "/seat-terms/pause", {"by": by, "why": str(params.get("why") or "")})}

    def resume(self, ctx: Any, params: dict) -> dict:
        by = str(params.get("by") or "custodian")[:200]
        return {"seat_terms": self._call("POST", "/seat-terms/resume", {"by": by})}

    def tools(self) -> dict:
        return {"seat_terms": self.status, "pause_seat_terms": self.pause, "resume_seat_terms": self.resume}


def _door_reader(deployment: str, path: str) -> Callable[[], Optional[dict]]:
    """The network door's endpoints while it is open (its marker, `{data}/door/open`, which `arann door open`
    writes with the door's port), else None. Read each time: no restart is needed after opening or closing."""
    def read() -> Optional[dict]:
        import json as _json
        try:
            with open(path) as f:
                port = int(_json.loads(f.read() or "{}")["port"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        from .door import Gate, endpoints
        if Gate(path).why_closed():                 # open, but on another network: it answers no one here
            return None
        return endpoints(deployment, port)
    return read


def _post_office_releaser() -> Callable:  # pragma: no cover — live
    """D3: the post office drain over the GCS spool the endpoint writes (POSTOFFICE_BUCKET / POSTOFFICE_PREFIX), signed
    by the custodian (the drain's own identity), so an approval here releases a held message into a person's book."""
    def make(ctx: Any) -> Any:
        from content.reqauth import sr25519_verifier
        from postoffice.drain import MailDrain
        from postoffice.store import GcsStore
        stack = ctx.stack.raw
        verify = sr25519_verifier()
        store = GcsStore(os.environ["POSTOFFICE_BUCKET"], prefix=os.environ.get("POSTOFFICE_PREFIX", "postoffice"))
        secret = os.environ.get("POSTOFFICE_SENDER_REF_SECRET")
        return MailDrain(store, stack, ctx.signer, verify=verify, inventory=stack.inventory, send_verify=verify,
                         sender_ref_secret=bytes.fromhex(secret) if secret else None)
    return make


def _processor_routed() -> dict:  # pragma: no cover — live
    """{uuid: reason} of the requests the request processor routed to the custodian (its GET /routed)."""
    import json as _json
    import urllib.request
    with urllib.request.urlopen(f"{os.environ['TOOLBOX_PROCESSOR_URL'].rstrip('/')}/routed", timeout=10) as r:
        rows = _json.loads(r.read() or b"[]")
    return {e.get("uuid"): e.get("route_reason") for e in rows if isinstance(e, dict) and e.get("uuid")}


def _join_accept_live(ctx: Any, params: dict, *, on_provisioned, verify, apply_invite) -> dict:  # pragma: no cover
    from custodian_toolbox.tools.onboarding import join_accept
    stack = ctx.stack
    return join_accept(chain=ctx.chain, signer=ctx.signer, stack=stack, params=params,
                       sudo_signer=ctx.sudo_signer, verify=verify,
                       push_projection=getattr(stack, "push_projection", None),
                       verify_projection=getattr(stack, "verify_projection", None),
                       on_provisioned=on_provisioned, apply_invite=apply_invite)


def _plain(v: Any) -> Any:
    """A result as JSON-able data (bytes as hex, which never includes a key: tools return coordinates)."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, bytes):
        return "0x" + v.hex()
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def create_app(toolbox: Toolbox, *, token: str):
    from fastapi import Body, FastAPI, Header, HTTPException
    from fastapi.responses import JSONResponse, Response

    app = FastAPI(title="arann toolbox", docs_url=None, redoc_url=None, openapi_url=None)

    def auth(authorization: Optional[str]) -> None:
        got = (authorization or "").removeprefix("Bearer ").strip()
        if not got or not hmac.compare_digest(got, token):
            raise HTTPException(status_code=401, detail="toolbox token required")

    @app.get("/healthz")
    def healthz():
        from content.build_info import health_fields
        return {"ok": True, **health_fields("toolbox")}

    @app.get("/version")
    def version():
        """What build this toolbox runs (auto-update plan S1). Names and versions only, so no token."""
        from content.build_info import version_body
        return version_body("toolbox")

    @app.post("/runs")
    def start(tool: str = Body(..., embed=True), params: dict = Body(default_factory=dict, embed=True),
              authorization: Optional[str] = Header(None)):
        auth(authorization)
        try:
            run = toolbox.start(tool, params)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
        return {"id": run.id, "tool": run.tool, "state": run.state}

    @app.get("/runs/{run_id}")
    def status(run_id: str, authorization: Optional[str] = Header(None)):
        auth(authorization)
        run = toolbox.runs.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="no such run")
        return {"id": run.id, "tool": run.tool, "state": run.state, "result": run.result, "error": run.error}

    @app.post("/signing/take")
    def take(body: Optional[dict] = Body(None), authorization: Optional[str] = Header(None)):
        auth(authorization)
        try:                                     # `arann sign` asks two queues in turn (S4): a short wait each
            wait = max(0.0, min(float((body or {}).get("wait", 20.0)), 30.0))
        except (TypeError, ValueError):
            wait = 20.0
        job = toolbox.queue.take(wait=wait)
        return JSONResponse(job) if job else Response(status_code=204)

    @app.post("/signing/{job_id}/hold")
    def hold(job_id: str, authorization: Optional[str] = Header(None)):
        auth(authorization)
        return JSONResponse({"ok": toolbox.queue.hold(job_id)})

    @app.post("/signing/{job_id}")
    def answer(job_id: str, signature: str = Body("", embed=True), refused: str = Body("", embed=True),
               release: bool = Body(False, embed=True), by: str = Body("", embed=True),
               authorization: Optional[str] = Header(None)):
        auth(authorization)
        out = toolbox.queue.answer(job_id, signature=signature or None, refused=refused, release=release, by=by)
        return JSONResponse(out, status_code=200 if out.get("ok") else 409)

    return app


def _folder_gate(deployment: str):
    """A4b: the gate on a person's folder, built from the environment: the console-hand key file (made here, the first time
    the hand starts, 0600 in a 0700 folder) and the used-approvals ledger in the hand's own state folder. With no
    `MNEM_CONSOLE_HAND_KEY_FILE` there is no gate and no person's folder is made through this tool."""
    from custodian_toolbox.org import hand_key
    from custodian_toolbox.org.folder_gate import FolderGate

    from .orgsetup import request_uuid
    key_file = os.environ.get(hand_key.ENV_FILE) or None
    if key_file:
        try:
            hand_key.ensure(key_file)
        except hand_key.HandKeyError as e:   # never take down every tool: the gate re-reads the key per call and refuses
            import logging  # noqa: PLC0415
            logging.getLogger("arann.toolbox").error("console-hand key not usable at start: %s", e)   # names the path only
    return FolderGate(deployment=deployment, key_file=key_file,
                      ledger_path=os.path.join(os.environ["TOOLBOX_STATE_DIR"], "person-approvals.json"),
                      request_uuid_for=lambda path, owner: request_uuid(deployment, path, owner))


def live_app():  # pragma: no cover — wires the live chain, stores and the stored seat from env
    """The service arann runs. Env (local.yaml): TOOLBOX_TOKEN, MNEM_RPC, MNEM_CLOUD_STORE_REF, MNEM_KEYRING_PATH,
    MNEM_SHARED_INDEX_URL, TOOLBOX_CUSTODIAN, TOOLBOX_SUDO, TOOLBOX_RECOVERY_PUBLIC (the key escrow's recovery
    public key, which arann derives from the custodian's stored seat at launch: no word reaches this process) and
    TOOLBOX_RECOVERY_HYBRID_PUBLIC (a post-quantum native custodian's hybrid recovery key, else empty)."""
    token = os.environ["TOOLBOX_TOKEN"]
    rpc = os.environ["MNEM_RPC"]
    custodian, sudo = os.environ["TOOLBOX_CUSTODIAN"], os.environ["TOOLBOX_SUDO"]
    recovery = os.environ.get("TOOLBOX_RECOVERY_PUBLIC", "")
    recovery_hybrid = os.environ.get("TOOLBOX_RECOVERY_HYBRID_PUBLIC", "")

    # decision 11: sudo never rides the signing queue. A sudo step is PARKED in the archive's data
    # (`<data>/sudo/acts`) and signed on the Archivist (`arann sudo sign`, or its Sudo tab); the run says "parked".
    acts = os.environ.get("TOOLBOX_SUDO_ACTS_DIR") or ""
    if not acts:
        from custodian_toolbox.sudo_acts import acts_dir
        acts = str(acts_dir(os.path.dirname(os.environ["TOOLBOX_STATE_DIR"].rstrip("/"))))

    def make_ctx(run_id: str, queue: SigningQueue):
        from content.escrow import EscrowConfig
        from custodian_toolbox.context import ToolContext, connect_chain
        from custodian_toolbox.livestack import build_live_stack
        from custodian_toolbox.sudo_acts import ParkingSigner, SudoActs
        cust = WalletSigner(queue, address=custodian, role="custodian", run=run_id)
        root = ParkingSigner(SudoActs(acts), address=sudo, deployment=os.environ["TOOLBOX_DEPLOYMENT"],
                             genesis=os.environ["TOOLBOX_GENESIS"], origin={"by": "console", "run": run_id})
        # with no recovery key the escrow is UNCONFIGURED (None): a mint is then refused, never made without
        # its chain copy (K2). A custodian founded post-quantum native (build plan N3b) also has its PQ seed's
        # hybrid key: the home grant is then v2 to it. An older founding keeps its X25519-only (v1) key; against a
        # home leaf that already holds a v2 grant mnem-core refuses a v1 add, so a missed key is loud.
        escrow = (EscrowConfig(custodian=custodian, signer=cust, recovery_public=bytes.fromhex(recovery),
                               recovery_hybrid_public=bytes.fromhex(recovery_hybrid) if recovery_hybrid else None)
                  if recovery else None)
        keyring = os.environ.get("MNEM_KEYRING_PATH", "")
        stack = build_live_stack(rpc=rpc, cloud_store_ref=os.environ.get("MNEM_CLOUD_STORE_REF", ""),
                                 keyring_path=keyring, keyring_paths=(keyring,) if keyring else (),
                                 index_url=os.environ.get("MNEM_SHARED_INDEX_URL", ""), signer=cust,
                                 escrow=escrow)
        return hand_context(connect_chain(rpc), cust, root, stack, custodian,
                            state_dir=os.environ["TOOLBOX_STATE_DIR"])

    from intake.client import IntakeClient
    deployment = os.environ["TOOLBOX_DEPLOYMENT"]
    dep = {"rpc": rpc, "genesis": os.environ["TOOLBOX_GENESIS"], "media": os.environ["TOOLBOX_MEDIA_URL"],
           "index_url": os.environ.get("MNEM_SHARED_INDEX_URL", ""), "deployment_name": deployment,
           "custodian_principal_book": os.environ["MNEM_INVENTORY_BOOK_UUID"],
           "custodian_principal_channel": int(os.environ["MNEM_INVENTORY_CHANNEL"]),
           "custodian_request_book": os.environ["TOOLBOX_REQUEST_BOOK_UUID"],
           "custodian_request_channel": int(os.environ["TOOLBOX_REQUEST_CHANNEL"])}
    # its people directory, once made (setup_directory), is added per run by Admissions.dep
    adm = Admissions(intake=IntakeClient(os.environ["TOOLBOX_INTAKE_URL"], os.environ["TOOLBOX_INTAKE_TOKEN"]),
                     deployment=deployment, dep=dep, custodian=custodian,
                     state_dir=os.environ["TOOLBOX_STATE_DIR"],
                     door=_door_reader(deployment, os.path.join(os.path.dirname(
                         os.environ["TOOLBOX_STATE_DIR"].rstrip("/")), "door", "open")))
    req = Requests(request_book=dep["custodian_request_book"], request_channel=dep["custodian_request_channel"],
                   custodian=custodian, inventory_book=dep["custodian_principal_book"],
                   inventory_channel=dep["custodian_principal_channel"],
                   keyring_path=os.environ.get("MNEM_KEYRING_PATH", ""), state_dir=os.environ["TOOLBOX_STATE_DIR"],
                   index_url=os.environ.get("MNEM_SHARED_INDEX_URL", ""), routed=_processor_routed,
                   releaser=_post_office_releaser() if os.environ.get("POSTOFFICE_BUCKET") else None,
                   postoffice=os.environ.get("POSTOFFICE_ADDRESS") or None)
    books = Books(admissions=adm, keyring_path=os.environ.get("MNEM_KEYRING_PATH", ""), folder_gate=_folder_gate(deployment))
    people = People(admissions=adm)
    seat_terms = SeatTerms(processor_url=os.environ.get("TOOLBOX_PROCESSOR_URL", ""), token=token)
    from custodian_toolbox.one_writer import configured as _writer_lock
    return create_app(Toolbox(make_ctx=make_ctx, local={**adm.tools(), **req.tools(), **books.tools(),
                                                        **people.tools(), **seat_terms.tools()},
                              writer_lock=_writer_lock()), token=token)

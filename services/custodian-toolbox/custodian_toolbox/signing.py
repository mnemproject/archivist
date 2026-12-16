"""Signing on someone else's key: a queue of signing jobs a tool waits on, and the signer a tool is handed.

A tool that must sign with a key this process does not hold (the custodian's in a browser wallet, sudo in the person's
own terminal) is handed a `WalletSigner` in place of a `Keypair`. Its `sign` / `sign_payload` put a JOB on a
`SigningQueue` and wait. Whoever holds the key takes the job (`take`, a long poll), signs the exact bytes, and answers
(`answer`); the signature is CHECKED here against the address and the bytes before the tool sees it. Nobody polling,
a "no", or a timeout fails the tool with a sentence; every tool is re-runnable.

Shared by arann's local toolbox (the archive's own, signed in a browser wallet or by `arann sign`) and mnem cloud's
hand on a self-host machine (sudo answered by `arann sign`, docs/local-console-and-move-up-plan.md §2.4). Moved here
from `arann/toolbox.py` unchanged, so both import one implementation.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

DEADLINE = 180.0          # how long a signing job waits for the wallet
PAGE_SEEN = 120.0         # a console page counts as open when the console polled this recently (a background
                          # tab's timers slow to about once a minute)
POLL_WAIT = 20.0          # one take waits this long for a job
LEASE = 45.0              # a taken job no page holds again within this goes back to waiting

#: what a tool is told when nothing is polling for its signature; each caller says where to go instead
NOBODY = ("this act needs a signature and nothing is there to give it: run `arann sign <archive>` in a terminal "
          "(your recovery words), and run it again")


class SigningError(RuntimeError):
    """A signature that was not made: refused in the wallet, timed out, no console open, or not the right one."""


@dataclass
class Job:
    id: str
    run: str
    address: str
    role: str                     # "custodian" | "sudo"
    kind: str                     # "raw" | "payload"
    data: str                     # 0x-hex: the bytes (raw) or the payload bytes the chain checks (payload)
    payload: Optional[dict]
    what: str
    created: float = field(default_factory=time.monotonic)
    state: str = "waiting"        # waiting | taken | signed | refused | expired
    held_at: float = 0.0          # when a page last took or held it (taken jobs)
    signature: Optional[bytes] = None
    why: str = ""
    done: threading.Event = field(default_factory=threading.Event)

    def public(self) -> dict:
        # the bytes for both kinds: a wallet signs a payload from its fields, `arann sign` from these bytes
        return {"id": self.id, "run": self.run, "address": self.address, "role": self.role, "kind": self.kind,
                "data": self.data, "payload": self.payload, "what": self.what,
                "seconds_left": max(0, int(DEADLINE - (time.monotonic() - self.created)))}


def _pub(address: str) -> bytes:
    from substrateinterface.utils.ss58 import ss58_decode
    return bytes.fromhex(ss58_decode(address))


def verify_raw(address: str, data: bytes, signature: bytes) -> bool:
    """Over the bytes, or over `<Bytes>…</Bytes>` (what a wallet's signRaw signs)."""
    import sr25519
    try:
        pub = _pub(address)
        return bool(sr25519.verify(signature, data, pub) or
                    sr25519.verify(signature, b"<Bytes>" + data + b"</Bytes>", pub))
    except Exception:  # noqa: BLE001
        return False


def verify_payload(address: str, payload: bytes, signature: bytes) -> bool:
    """The chain's own check: over the payload, or its blake2-256 when it is over 256 bytes; never wrapped."""
    import sr25519
    msg = hashlib.blake2b(payload, digest_size=32).digest() if len(payload) > 256 else payload
    try:
        return bool(sr25519.verify(signature, msg, _pub(address)))
    except Exception:  # noqa: BLE001
        return False


def signature_bytes(text: str, kind: str) -> bytes:
    raw = bytes.fromhex(text[2:] if str(text).startswith("0x") else str(text))
    if kind == "payload" and len(raw) == 65 and raw[0] == 1:
        raw = raw[1:]                 # MultiSignature::Sr25519: the type byte wallets put first
    if len(raw) != 64:
        raise SigningError("the wallet returned something that is not an sr25519 signature")
    return raw


class SigningQueue:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, nobody: str = NOBODY):
        self.nobody = nobody          # the sentence a tool gets when nothing is polling to give a signature
        self._lock = threading.Condition()
        self._jobs: dict[str, Job] = {}
        self._seen = float("-inf")
        self.clock = clock

    def ask(self, *, run: str, address: str, role: str, kind: str, data: bytes, payload: Optional[dict] = None,
            what: str = "", deadline: float = DEADLINE) -> bytes:
        with self._lock:
            if self.clock() - self._seen > PAGE_SEEN:
                raise SigningError(self.nobody)
            job = Job(id=secrets.token_hex(12), run=run, address=address, role=role, kind=kind,
                      data="0x" + bytes(data).hex(), payload=payload, what=what[:200])
            self._jobs[job.id] = job
            self._lock.notify_all()
        try:
            if not job.done.wait(deadline):
                with self._lock:
                    if job.state in ("waiting", "taken"):
                        job.state, job.why = "expired", "it was not approved in the wallet in time"
            if job.state != "signed":
                raise SigningError(f"not signed: {job.why or job.state}")
            return job.signature
        finally:
            with self._lock:
                self._jobs.pop(job.id, None)

    def take(self, *, wait: float = POLL_WAIT) -> Optional[dict]:
        """The oldest job no page holds: waiting, or taken by a page that went away (its lease ran out: a reload
        mid-poll, a dropped request). Handing one out twice is safe: the first valid answer wins."""
        end = self.clock() + wait
        with self._lock:
            while True:
                now = self._seen = self.clock()
                for job in sorted(self._jobs.values(), key=lambda j: j.created):
                    if job.state == "waiting" or (job.state == "taken" and now - job.held_at > LEASE):
                        job.state, job.held_at = "taken", now
                        return job.public()
                left = end - self.clock()
                if left <= 0:
                    return None
                self._lock.wait(min(left, 1.0))

    def hold(self, job_id: str) -> bool:
        """The page still has this job open in the wallet's popup."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "taken":
                return False
            job.held_at = self._seen = self.clock()
            return True

    def answer(self, job_id: str, *, signature: Optional[str] = None, refused: str = "", release: bool = False,
               by: str = "") -> dict:
        """A signature, a "no", or a RELEASE (this browser has no wallet holding the key: another may). Only the
        job's own address may say no: anyone else's no is a release, so a second signed-in identity or a browser
        without the key can never stop a tool."""
        with self._lock:
            self._seen = self.clock()
            job = self._jobs.get(job_id)
            if job is None or job.state not in ("waiting", "taken"):
                return {"ok": False, "error": "that signing request is no longer open"}
            if release or (refused and not signature and by and by != job.address):
                job.state, job.held_at = "waiting", 0.0
                self._lock.notify_all()
                return {"ok": True, "released": True}
            if refused or not signature:
                job.state, job.why = "refused", (refused or "refused in the wallet")[:200]
                job.done.set()
                return {"ok": True}
            try:
                sig = signature_bytes(signature, job.kind)
            except (ValueError, SigningError) as e:
                job.state, job.why = "refused", str(e)[:200]
                job.done.set()
                return {"ok": False, "error": job.why}
            data = bytes.fromhex(job.data[2:])
            good = verify_raw(job.address, data, sig) if job.kind == "raw" else verify_payload(job.address, data, sig)
            if not good:
                job.state, job.why = "refused", f"the wallet's signature is not {job.address}'s over what was asked"
                job.done.set()
                return {"ok": False, "error": job.why}
            job.state, job.signature = "signed", sig
            job.done.set()
            return {"ok": True}


class WalletSigner:
    """What a tool is handed in place of a `Keypair`: `ss58_address`, `sign(data)` and, for an extrinsic,
    `sign_payload(bytes, payload)` (the chain client calls it for a signer flagged `extension`)."""

    def __init__(self, queue: SigningQueue, *, address: str, role: str, run: str = "", what: str = ""):
        self.queue, self.ss58_address, self.role, self.run, self.what = queue, address, role, run, what
        self.extension = True

    def sign(self, data) -> bytes:
        if isinstance(data, str):
            data = bytes.fromhex(data[2:]) if data.startswith("0x") else data.encode("utf-8")
        elif hasattr(data, "data"):        # a ScaleBytes
            data = bytes(data.data)
        return self.queue.ask(run=self.run, address=self.ss58_address, role=self.role, kind="raw",
                              data=bytes(data), what=self.what)

    def sign_payload(self, payload_bytes: bytes, payload: dict, what: str = "") -> bytes:
        return self.queue.ask(run=self.run, address=self.ss58_address, role=self.role, kind="payload",
                              data=bytes(payload_bytes), payload=payload, what=what or self.what)

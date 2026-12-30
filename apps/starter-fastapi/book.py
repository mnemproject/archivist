"""Save what this service makes in its own data book, and read it back.

    from book import book
    book.save("report.json", {"total": 3})        # returns when it is on the chain
    book.read("report.json")                      # the bytes

The archive gives a service deployed from a code book two settings of its own: its key (`MNEM_SERVICE_KEY`) and a card
(`MNEM_SERVICE_BOOK`) that names its one data book and holds that book's key, locked to the service's key. There is nothing to
configure, and no key goes in the code, the code book or the image. Importing this module takes both out of the process's
environment, so that an error page or a program the app starts does not show them. So import it first, use it in the app
itself, and never print or return `os.environ` or the settings: whoever has the key can write in this service's book.

A save seals the data on this machine, puts it in the archive's store, and signs one commit that the archive's relay carries
to the chain. It takes some seconds and costs the service a little of its balance. So save a report, a result or a day's
records, not every click: an app with many small writes uses the windowed pattern in `session_write.py`.

Saving a name again keeps the older version in the book's history. Two copies of the service that each read a name, change it
and save it do not see each other's change: the last one saved is the current one. Give each item its own name instead.

The archive's chain may be asleep, and waking takes some minutes: `save` and `read` wait for it, up to `WAKE` seconds. So call
them from a plain `def` route or a background job, never straight from an `async def` one. A chain that does not answer in
time raises `SaveFailed`; `e.maybe_saved` is True when the data may still arrive. When the archive stops this service's
access, the next save raises `SaveFailed`, and a service started after that has no key (`NoBook`).
"""
from __future__ import annotations

import contextlib
import json
import os
import random
import re
import secrets
import threading
import time
import unicodedata
from typing import Any, Callable, Optional

KEY, CARD = "MNEM_SERVICE_KEY", "MNEM_SERVICE_BOOK"
#: seconds a call goes on trying: while the archive's chain wakes up; from the first other failure that can pass; and in all,
#: which leaves the last try time to end within the five minutes Cloud Run gives a request
WAKE, PATIENCE, IN_ALL = 200.0, 60.0, 230.0


class NoBook(RuntimeError):
    """This process has no key or no data book of its own."""


class SaveFailed(RuntimeError):
    """The data was not saved, and the message says why. `maybe_saved`: the last answer was lost, so it may still arrive."""

    def __init__(self, text: str, *, maybe_saved: bool = False):
        super().__init__(text)
        self.maybe_saved = maybe_saved


class ReadFailed(RuntimeError):
    """The archive did not give the file. The message says why. (`KeyError`: the book has no such file.)"""


class _Hidden:
    """A key in memory. An error report that prints the variables of a function prints this in its place."""
    __slots__ = ("value",)

    def __init__(self, value: Any):
        self.value = value

    def __repr__(self) -> str:
        return "<hidden>"


def _taken() -> tuple:
    """This process's key and card, out of its environment."""
    return _Hidden(os.environ.pop(KEY, "")), _Hidden(os.environ.pop(CARD, ""))


def _path(name: str) -> str:
    text = unicodedata.normalize("NFC", name) if isinstance(name, str) else ""      # one spelling of an accented letter
    parts = text.strip("/").split("/")
    if not all(parts) or any(p.startswith(".") or p != p.strip() for p in parts) or not text.isprintable():
        raise ValueError(f"not a name to save under: {name!r}. Use a name like report.json or reports/2027-01/05/daily.json")
    return "/" + "/".join(parts)


def _bytes(data: Any) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, str):
        return data.encode("utf-8")
    try:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise ValueError(f"this cannot be saved as JSON ({e}). Turn dates and the like into text first") from None


def _verdict(e: BaseException) -> str:
    """What a failure means for the next try: "asleep" (the chain is being woken), "raced" (somebody else's write came first,
    so ours is not there), "lost" (nobody knows whether it arrived), or "no" (refused; the same again is refused again)."""
    if isinstance(e, (ValueError, TypeError, LookupError, AttributeError, NameError)):     # the name is a folder; a fault of our own
        return "no"
    text, low = str(e), str(e).lower()
    if "HTTP 503" in text:
        return "asleep"
    refused = re.search(r"code\W+1010\b", text) is not None           # by the node, before it is in any block
    if "Mismatch" in text or "priority is too low" in low or (refused and ("outdated" in low or "stale" in low)):
        return "raced"
    if refused:
        return "no"
    code = re.search(r"HTTP (?:Error )?(\d{3})|failed \((\d{3})\)", text)
    if code:
        n = int(code.group(1) or code.group(2))
        # 404: written a moment ago and not seen yet. 400 to a commit: the relay says it also when it could not read the receipt
        return "lost" if n >= 500 or n in (404, 408, 429) or (n == 400 and "submit-prepared" in text) else "no"
    if type(e) is RuntimeError:                                         # the core's own refusals
        return "no"
    ours = type(e).__module__.split(".")[0] == "mnem_core"
    return "no" if ours and not re.search(r"relay (GET|POST) \S+ failed: ", text) else "lost"


def _unlock(raw: str, card: str) -> Any:
    """`(card, signer, book key, relay token)`; the name of a package that is missing; or None when the two do not fit.
    On its own, and raising nothing, so that neither is in a variable of a function that can still fail."""
    try:
        import base64

        from mnem_core.keygrants import _context
        from mnem_core.keywrap import derive_recipient_keypair_v2, unwrap_key_scheme
        from substrateinterface import Keypair
        facts = json.loads(card)
        seed = bytes.fromhex(raw.strip().removeprefix("mnem-service-key:").removeprefix("0x"))
        signer = Keypair.create_from_seed("0x" + seed.hex(), ss58_format=42)
        private, _public = derive_recipient_keypair_v2(seed)

        def opened(part: str, context: bytes) -> bytes:
            return unwrap_key_scheme(base64.b64decode(facts[part]["sealed_b64"]), private, scheme=facts[part]["scheme"],
                                     context=context)
        if facts["v"] != 1:
            return None
        out = {"channel": int(facts["channel"]), **{k: str(facts[k]) for k in (
            "address", "book_uuid", "genesis", "relay", "index", "media")}}
        return (out, signer, _Hidden(opened("book_key", _context(out["book_uuid"]))),
                _Hidden(opened("relay_token", f"mnem-relay-token:{out['address']}".encode()).decode("ascii")))
    except ImportError as e:
        return str(e.name)
    except Exception:  # noqa: BLE001 — the reason could quote either, so it is not passed on
        return None


def _post_json(url: str, body: dict) -> tuple:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 — the index named on the service's card
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"detail": f"HTTP {e.code}"}


_clock, _sleep = time.monotonic, time.sleep


class Book:
    """This service's data book. Opened at the first `save` or `read`, so an app starts without it. The keyword arguments are
    for tests: the key and the card, the chain client and the store."""

    def __init__(self, key: Optional[str] = None, card: Optional[str] = None, *, chain: Optional[Callable] = None,
                 backend: Optional[Callable] = None):
        self._own = _OWN if key is None else (_Hidden(key), _Hidden(card or ""))
        self._make_chain, self._make_backend = chain, backend
        self._lock, self._open = threading.RLock(), None
        self._turns, self._waiting = threading.Condition(), {}      # name -> its saves, in the order they were called

    def save(self, name: str, data: Any, *, note: Optional[str] = None, ytype: str = "/ytypes/document/") -> str:
        """Put `data` in the book as `name`: bytes and text as they are, anything else as JSON. `note` says why, in the
        book's history. Returns the content address once the chain has it; raises `SaveFailed` if it does not."""
        path, plain = _path(name), _bytes(data)
        if ytype.rstrip("/") == "/ytypes/list":
            raise ValueError("a list is a folder, and `save` makes files")
        kuri, sending, maybe = None, [], False

        def once(b: dict) -> str:
            nonlocal kuri
            sending.clear()
            if kuri is None:
                kuri = b["archiver"].archive(plain, b["channel"], key=b["key"].value)
            self._commit(b, path, kuri, len(plain), ytype, note or f"save {path}", sending)
            return kuri

        def failed(verdict: str, text: str) -> None:
            nonlocal maybe                      # the same data under the same address again is one save, however often it is sent
            maybe = maybe or (bool(sending) and (verdict == "lost" or (verdict == "asleep" and "submit-prepared" in text)))
        began = _clock()
        with self._turn(path) as mine:                      # saves of one name land in the order they were called
            done, why = self._patiently(once, failed, began) if mine else (None, "earlier saves of it still wait for the archive")
        if why is None:
            return done
        if maybe:
            raise SaveFailed(f"{path} may or may not be saved: an answer of the archive was lost, and the last try said: {why}. "
                             f"Read it back before you save it again", maybe_saved=True)
        raise SaveFailed(f"{path} was not saved: {why}")

    def read(self, name: str) -> bytes:
        """The latest saved bytes of `name`; `KeyError` when the book has none, `ReadFailed` when the archive does not answer."""
        path = _path(name)

        def once(b: dict) -> Optional[bytes]:
            kuri = self._holds(b, b["chain"].channel_custodian_metadata(b["channel"]), path)
            return None if kuri is None else b["archiver"].retrieve(kuri, b["channel"], key=b["key"].value)
        data, why = self._patiently(once)
        if why is not None:
            raise ReadFailed(f"{path} could not be read: {why}")
        if data is None:
            raise KeyError(name)
        return data

    # ---- how ----

    @contextlib.contextmanager
    def _turn(self, path: str) -> Any:
        """Wait until no earlier save of this name is at work. False when that took the whole time."""
        me = object()
        with self._turns:
            line = self._waiting.setdefault(path, [])
            line.append(me)
        try:
            with self._turns:
                mine = self._turns.wait_for(lambda: line[0] is me, timeout=IN_ALL)
            yield mine
        finally:
            with self._turns:
                line.remove(me)
                if not line:
                    del self._waiting[path]
                self._turns.notify_all()

    def _patiently(self, once: Callable[[dict], Any], failed: Callable[[str, str], None] = lambda verdict, text: None,
                   began: Optional[float] = None) -> tuple:
        """`(answer, None)`, or `(None, why)`: `once(book)` until it answers, is refused, or the time is up. One try at a time,
        each built on the one before it; nobody holds the others up while it only waits. The reason goes back as text, not as
        an exception, whose own variables an error report could print."""
        began = _clock() if began is None else began
        awake, tries, why = None, 0, "the service's other saves are still waiting for the archive"
        while True:
            if not self._lock.acquire(timeout=max(0.0, began + IN_ALL - _clock())):
                return None, why
            try:
                return once(self._opened()), None
            except NoBook:
                raise
            except Exception as e:  # noqa: BLE001
                why, verdict = str(e) or type(e).__name__, _verdict(e)
            finally:
                self._lock.release()
            failed(verdict, why)
            if verdict != "asleep" and awake is None:
                awake, tries = _clock(), 0
            wait = min(15.0, 0.3 * 2 ** tries) * random.uniform(0.7, 1.3)
            until = began + WAKE if verdict == "asleep" else min(awake + PATIENCE, began + IN_ALL)
            if verdict == "no" or _clock() + wait > until:
                return None, why
            tries += 1
            _sleep(wait)

    def _opened(self) -> dict:
        if self._open is None:
            self._open = self._connect()
        return self._open

    def _connect(self) -> dict:
        if not (self._own[0].value and self._own[1].value):
            raise NoBook(f"{KEY} and {CARD} are not here. An archive that gives services a key of their own sets them when it "
                         f"deploys this one from a code book. If this is a deployed service, ask the custodian whether the archive "
                         f"does that yet, or has stopped this service's access. A program that the app started has none: save in "
                         f"the app itself. On your own machine there is none: give your tests a fake book")
        try:
            from mnem_core.archiver import Archiver
            from mnem_core.gateway_backend import HttpGatewayBackend, make_gateway_mint, make_gateway_put
            from mnem_core.mnembook.relay_client import RelayMnembook
            from mnem_core.store import ContentStore
            found: Any = _unlock(self._own[0].value, self._own[1].value)
        except ImportError as e:
            found = str(e.name)
        if isinstance(found, str):
            raise NoBook(f"{found} is not in the image; requirements.txt of the starter names what `book` needs")
        if found is None:
            raise NoBook("this service's key and its book card do not fit each other. Ask the archive's custodian to deploy the "
                         "service again")
        card, signer, key, token = found
        if signer.ss58_address != card["address"]:
            raise NoBook("this service's book card is for another key. Ask the archive's custodian to deploy the service again")

        chain = (self._make_chain or (lambda c: RelayMnembook(c["relay"], keypair=signer, token=token.value)))(card)
        who = {"requester": card["address"], "chain_sign": lambda m: signer.sign(m).hex(), "now": lambda: int(time.time()),
               "nonce": lambda: secrets.token_hex(8), "post_json": _post_json, "index_base": card["index"]}
        backend = (self._make_backend or (lambda c: HttpGatewayBackend(
            c["media"], c["book_uuid"], make_gateway_mint(**who), put=make_gateway_put(**who))))(card)
        if str(chain.genesis_hash()) != card["genesis"]:
            raise NoBook("the relay on this service's book card answers for another chain; nothing was signed")
        store = ContentStore(backend)
        return {"archiver": Archiver(store, chain), "store": store, "chain": chain, "signer": signer, "key": key,
                "book": card["book_uuid"], "channel": card["channel"]}

    def _holds(self, b: dict, root: Optional[str], path: str) -> Optional[str]:
        from mnem_core.navigate import classify
        kind, kuri, _hit = classify(b["store"], root, path) if root else ("absent", None, path)
        return kuri if kind == "leaf" else None

    def _commit(self, b: dict, path: str, kuri: str, size: int, ytype: str, note: str,
                sending: list) -> None:
        """One commit on top of the chain's own root. The chain refuses it if that root moved meanwhile, so what somebody
        else saved is never written over. A commit whose answer was lost is found here by the next try, and not made again.
        `sending` gets a mark right before anything is sent to the chain."""
        from mnem_core.cascade import Leaf, cascade, cascade_delta
        from mnem_core.commit import build_commit
        from mnem_core.commit_root import channel_commit_policy, commit_root, stable_commit_head
        from mnem_core.tree import canonical_json
        chain, store, ch, signer = b["chain"], b["store"], b["channel"], b["signer"]
        base = chain.channel_custodian_metadata(ch) or None
        before = self._holds(b, base, path)
        if before == kuri:
            return
        leaf = Leaf(path=path, kuri=kuri, ytype=ytype, size=size)
        if base:
            tree = cascade_delta(base, store, changed=[leaf])
            total, delta = chain.channel_commit_size(ch) + tree.size_delta, tree.size_delta
        else:
            tree, total, delta = cascade([leaf], store), size, size
        head = stable_commit_head(chain, ch, store) or None
        seq = int(json.loads(store.get(head))["seq"]) + 1 if head else 0
        old = tree.prior_folder_kuris
        commit = build_commit(
            seq=seq, from_root=base, to_root=tree.root_kuri, previous_commit_kuri=head, book=b["book"],
            documents=[{"path": path, "kuri": kuri, "change": "modified" if before else "added"}],
            changed=[{"path": f, "kuri": k, "previous_kuri": old.get(f)} for f, k in tree.folder_kuris.items() if old.get(f) != k],
            committed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), size_bytes=total, size_delta_bytes=delta,
            signer=signer, summary=note)
        commit_kuri, policy = store.put(canonical_json(commit).encode("utf-8")), channel_commit_policy(chain, ch)
        sending.append(commit_kuri)
        commit_root(chain, ch, from_root=base, to_root=tree.root_kuri, commit_kuri=commit_kuri, commit_size=total,
                    signer=signer, leaf_kuris=[kuri], folder_kuris=list(tree.folder_kuris.values()), book_uuid=b["book"],
                    store=store, policy=policy)
        getattr(chain, "audit", []).clear()                 # the client's list of what it signed; the chain has it


_OWN = _taken()
book = Book()

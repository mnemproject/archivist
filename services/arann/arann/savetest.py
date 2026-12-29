"""The save test: does saving a file work, the way it works for the people you let in?

Every service can answer and saving can still be refused: the index gives out upload links that Google then turns down, or the
media server cannot hand out what was stored. Only doing it shows it. So setup is not complete until a small file went the
whole way: a link asked of the index, the bytes put where it points, and the same bytes read back through the media server,
signed for as a member of the archive. An update of a service on that way does it again before it counts as done.

The file is a line of text with random letters, in the custodian's request book, where a person's first request goes too. No
record names it, so nobody ever sees it, and it is removed after. Nothing is written on the chain.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

FACT = "save_test"
#: the rows whose services a saved file goes through: moving one runs the test again
ROWS = ("store-index", "media")
MAKES = ("nothing that stays: one small file is saved, read back and removed",)
TRIES, WAIT = 6, 20.0                              # a new permission takes Google a minute or two to follow everywhere
TIMEOUT = 60


class SaveTestError(RuntimeError):
    """What did not work, in plain words."""


class KeyAway(SaveTestError):
    """Nothing was tried: the archive's key cannot be read on this computer now. That says nothing about saving."""


def _http(method: str, url: str, body: Optional[bytes] = None, headers: Optional[dict] = None) -> "tuple[int, bytes]":
    """(status, body). 0: nobody answered. Never the address: an upload link lets whoever has it store something."""
    try:
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (OSError, ValueError, http.client.HTTPException):   # the last one names the address in its words
        return 0, b""


def not_possible(a: Any) -> Optional[str]:
    """Why this archive has no save test, or None. Its key is not one this Archivist holds, so nobody here may sign for it."""
    from . import chainupgrade
    f = a.founding or {}
    if not f.get("committed_at") or chainupgrade.can(a):
        return None
    return ("Not tested from here: this archive's own key is not one this Archivist holds. Save a first file in the Reading Room "
            "to see that it works")


def passed(a: Any) -> bool:
    """Quick, no network: it was done for the archive there is now, and has not failed since."""
    if not_possible(a):
        return True
    said = (a.records.read()["facts"] or {}).get(FACT)
    return isinstance(said, dict) and said.get("ok") is True and bool(said.get("genesis")) \
        and said["genesis"] == (a.founding or {}).get("genesis")


def once(*, index: str, media: str, book: str, signer: Any, http: Callable = _http,
         remove: Callable[[str], None] = lambda kuri: None) -> str:
    """One file there and back. Returns its kuri; raises SaveTestError with the step that failed. `remove` is told the kuri
    whenever the file may have been stored, so none is left by a test that failed after that."""
    from content import reqauth
    from content.store import blake3_kuri
    data = f"arann save test {os.urandom(16).hex()}\n".encode()
    kuri = blake3_kuri(data)

    def ask(route: str) -> dict:
        body = reqauth.authorize_request_body(signer.ss58_address, lambda m: signer.sign(m).hex(), book, kuri,
                                              now=int(time.time()), nonce=os.urandom(8).hex(), ttl_seconds=300)
        code, out = http("POST", f"{index.rstrip('/')}{route}", json.dumps(body).encode(), {"content-type": "application/json"})
        what = "a place to save" if route == "/authorize-write" else "leave to read"
        if code != 200:
            raise SaveTestError(f"the index did not give {what} ({code or 'no answer'})")
        try:
            got = json.loads(out)
        except ValueError:
            got = None
        if not isinstance(got, dict):
            raise SaveTestError(f"the index's answer to asking for {what} could not be read")
        return got

    put = ask("/authorize-write").get("put_url")
    if not isinstance(put, str) or not put.startswith("https://"):
        raise SaveTestError("the index gave no upload link")
    code, _ = http("PUT", put, data)
    if code not in (200, 201):
        if not code:                                         # no answer is not a no: it may be there
            remove(kuri)
        raise SaveTestError(f"Google refused the file ({code or 'no answer'})" + (
            ": the index may not store files in your archive's storage" if code == 403 else ""))
    try:
        _read_back(ask, http, f"{media.rstrip('/')}/{book}/objects/{kuri}", data)
    finally:
        remove(kuri)
    return kuri


def _read_back(ask: Callable, http: Callable, url: str, data: bytes) -> None:
    from content.remote_read import CAPABILITY_HEADER
    leave = ask("/authorize-request").get("capability")
    if not isinstance(leave, str) or not leave:
        raise SaveTestError("the index gave no pass to read the file back")
    code, back = http("GET", url, None, {CAPABILITY_HEADER: leave})
    if code != 200:
        raise SaveTestError(f"the file was saved, but the media server did not hand it back ({code or 'no answer'})")
    if back != data:
        raise SaveTestError("the file that came back is not the one that was saved")


class Test:
    """`Seams.saves`: what stands behind the save-test row."""

    def __init__(self, *, http: Callable = _http, sleep: Callable[[float], None] = time.sleep, signer: Optional[Callable] = None):
        self.http, self.sleep, self.signer = http, sleep, signer

    not_possible, passed = staticmethod(not_possible), staticmethod(passed)

    def run(self, a: Any, say: Callable[[str], None], *, run: Callable) -> dict:
        """The fact that marks the row done. Raises SaveTestError when saving does not work, after some minutes of trying."""
        from . import chainenact, gcprender as gr
        why = not_possible(a)
        if why:
            return {"genesis": a.founding.get("genesis"), "ok": True, "skipped": True}
        index = (a.placement or {}).get("index_url")
        rc, out = run(["gcloud", "run", "services", "describe", "media", "--region", a.settings.region, "--project",
                       a.settings.project, "--format=value(status.url)", "--quiet"])
        media = out.strip() if rc == 0 and (out or "").strip().startswith("https://") else None
        if index and not media:
            raise SaveTestError("Google did not say where your media server is")
        try:
            book = a.founding["books"]["custodian"]["req_book_uuid"]
        except (KeyError, TypeError):
            book = None
        if not (index and media and book):
            raise SaveTestError("where your index, media server and request book are is not on record here")
        try:
            signer = self.signer(a) if self.signer else next(iter(chainenact.vault_signers(a.manifest).values()))[1]
        except chainenact.EnactError:
            raise KeyAway("your archive's key cannot be read on this computer now. If your vault is on a disk, connect it, "
                          "then choose Try again") from None
        for left in range(TRIES - 1, -1, -1):
            try:
                say("saving a small file and reading it back, the way people will")
                once(index=index, media=media, book=book, signer=signer, http=self.http,
                     remove=lambda kuri: self._remove(a, gr.names(a.name, a.settings)["content"], book, kuri, say, run))
                break
            except SaveTestError as e:
                if not left:
                    raise
                say(f"not yet: {e}. Trying again")
                self.sleep(WAIT)
        say("saving works")
        return {"genesis": a.founding["genesis"], "ok": True}

    @staticmethod
    def _remove(a: Any, bucket: str, book: str, kuri: str, say: Callable[[str], None], run: Callable) -> None:
        """Exactly the one object this run made. Left behind it harms nothing: no record names it."""
        from content.cloud_store import object_key
        rc, _ = run(["gcloud", "storage", "rm", f"gs://{bucket}/{object_key(kuri, prefix=book + '/')}", "--project",
                     a.settings.project, "--quiet"])
        if rc != 0:
            say("the small test file could not be removed; it is harmless")

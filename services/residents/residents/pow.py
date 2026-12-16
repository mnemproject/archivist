"""A proof-of-work check in front of the sign-in code request (docs/residents-build-plan.md, R1c).

WHY. `POST /signin/code` is the one public form that makes the portal send mail. The rate limits (`login.py`) bound
what one address or one email can cost, but a botnet has many addresses. A small proof of work makes each request
cost the SENDER a fraction of a CPU-second, needs no third party (no CAPTCHA vendor sees who signs in), no account
and no key anyone has to create.

THE SHAPE (the ALTCHA scheme, written out here rather than imported):
- `challenge()` picks a random `number` below `max_number` and a `salt` that carries its own expiry
  (`<unix expiry>.<random hex>`), and publishes `challenge = sha256(salt + str(number))` with
  `signature = HMAC(key, salt|challenge)`. The number itself is never sent.
- The browser tries 0, 1, 2, … until `sha256(salt + str(n)) == challenge` (on average `max_number / 2` hashes) and
  posts `n` back with the salt, challenge and signature.
- `verify()` checks, in order, all without touching any store: the fields' shapes, the signature (constant time),
  the expiry, and the hash. Only a payload that passes all of that is MARKED USED, through `mark_used(challenge)`,
  which must answer True exactly once per challenge across every instance (online: the login store's windowed
  counter, a Datastore transaction). A replay is refused.

The key is the caller's: online it is DERIVED from the session secret under its own label
(`derive_key`), so the check needs no new secret and its key is never the session key itself.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Callable, Optional

#: average work is half of this many SHA-256s in the browser (a fraction of a second on a laptop, about a second on
#: a slow phone). It stops form-posting bots that run no script; the rate limits remain the bound on a real botnet.
MAX_NUMBER = 50_000
#: how long a challenge may be solved and spent; the page is re-served with a fresh one after that
TTL_SECONDS = 600
_LABEL = b"residents-pow-v1"

_SALT_RE = re.compile(r"\A([0-9]{10})\.([0-9a-f]{24})\Z")   # [0-9], never \d: \d matches any Unicode digit
_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_NUMBER_RE = re.compile(r"\A(0|[1-9][0-9]{0,8})\Z")


class PowRefused(ValueError):
    """The check did not pass. The message is for logs; people see one sentence (`REFUSAL`)."""


REFUSAL = "The browser check did not finish. Please wait a moment on this page and send again."


def derive_key(secret: bytes) -> bytes:
    """The check's own key from a portal secret: HMAC(secret, label). Distinct from the secret, and from anything
    else derived from it under another label."""
    if not secret or len(secret) < 32:
        raise ValueError("the proof-of-work key needs a secret of at least 32 bytes")
    return hmac.new(secret, _LABEL, hashlib.sha256).digest()


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("ascii")).hexdigest()


class MemoryUsed:
    """`mark_used` for one process (tests, a single instance): True the first time a challenge is seen."""

    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self._seen: dict = {}
        self._lock = threading.Lock()
        self._now = now

    def __call__(self, challenge: str) -> bool:
        now = self._now()
        with self._lock:
            for k in [k for k, t in self._seen.items() if t < now - 2 * TTL_SECONDS]:
                del self._seen[k]
            if challenge in self._seen:
                return False
            self._seen[challenge] = now
            return True


class Pow:
    def __init__(self, key: bytes, *, mark_used: Optional[Callable[[str], bool]] = None,
                 max_number: int = MAX_NUMBER, ttl: int = TTL_SECONDS,
                 now: Optional[Callable[[], float]] = None) -> None:
        if not key or len(key) < 32:
            raise ValueError("the proof-of-work key must be at least 32 bytes")
        if not 1_000 <= max_number <= 10_000_000:
            raise ValueError("max_number is out of range")
        self._key, self.max_number, self.ttl = key, max_number, ttl
        self._now = now or time.time
        self._mark_used = mark_used or MemoryUsed(self._now)

    def _sign(self, salt: str, challenge: str) -> str:
        return hmac.new(self._key, f"{salt}|{challenge}".encode("ascii"), hashlib.sha256).hexdigest()

    def challenge(self) -> dict:
        salt = f"{int(self._now()) + self.ttl:010d}.{secrets.token_hex(12)}"
        number = secrets.randbelow(self.max_number)
        ch = _sha(salt + str(number))
        return {"algorithm": "SHA-256", "salt": salt, "challenge": ch, "signature": self._sign(salt, ch),
                "max_number": self.max_number}

    def verify(self, *, salt: str, challenge: str, signature: str, number: str) -> None:
        """Raises PowRefused unless this is a fresh, correctly solved challenge this portal issued, seen once."""
        salt, challenge, signature, number = (str(x or "") for x in (salt, challenge, signature, number))
        m = _SALT_RE.fullmatch(salt)
        if not m or not _HEX64_RE.fullmatch(challenge) or not _HEX64_RE.fullmatch(signature) \
                or not _NUMBER_RE.fullmatch(number):
            raise PowRefused("malformed")
        if not hmac.compare_digest(self._sign(salt, challenge), signature):
            raise PowRefused("not signed by this portal")
        if int(m.group(1)) < self._now():
            raise PowRefused("expired")
        if int(number) >= self.max_number or _sha(salt + number) != challenge:
            raise PowRefused("wrong answer")
        if not self._mark_used(challenge):
            raise PowRefused("already used")


def solve(ch: dict) -> str:
    """What the browser does (`pow.js`), for tests and tools: the number that answers a challenge."""
    for n in range(int(ch["max_number"])):
        if _sha(ch["salt"] + str(n)) == ch["challenge"]:
            return str(n)
    raise ValueError("no answer below max_number")


#: the browser half: solve on page load, fill the hidden field, then let the form submit. SubtleCrypto is async, so
#: the page stays responsive; a form submitted before the answer is ready waits for it.
SCRIPT = """(function(){
var f=document.getElementById('signin'); if(!f) return;
var salt=f.elements['pow_salt'].value, ch=f.elements['pow_challenge'].value, max=+f.getAttribute('data-pow-max');
var out=f.elements['pow_number'], st=document.getElementById('pow-status'), enc=new TextEncoder(), want=false, sent=false;
function hex(b){var a=new Uint8Array(b),s='';for(var i=0;i<a.length;i++)s+=(a[i]<16?'0':'')+a[i].toString(16);return s;}
async function run(){
  for(var n=0;n<max;n++){
    var h=hex(await crypto.subtle.digest('SHA-256',enc.encode(salt+n)));
    if(h===ch){out.value=String(n); if(st) st.textContent=''; if(want&&!sent){sent=true; f.submit();} return;}
  }
  if(st) st.textContent='The browser check could not finish. Reload the page.';
}
f.addEventListener('submit',function(e){
  if(sent){ e.preventDefault(); return; }             // a second click would spend the answer twice: one send only
  if(!out.value){ e.preventDefault(); want=true; if(st) st.textContent='Checking this browser…'; return; }
  sent=true;
});
if(!(window.crypto&&crypto.subtle)){ if(st) st.textContent='This browser cannot run the sign-in check. Try another browser.'; return; }
run().catch(function(){ if(st) st.textContent='The browser check could not finish. Reload the page.'; });
})();
"""

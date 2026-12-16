"""Mutation check for SA8 `physical/tenant_inbox.py` (run by hand, in the background; not collected by pytest).

    cd services/physical && python tests/mutants_tenant_inbox.py

Each mutant edits ONE spot of the module in place (restored in `finally`), runs its test file, and must be KILLED."""
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
SRC = PKG / "physical" / "tenant_inbox.py"
TESTS = ["tests/test_tenant_inbox.py"]
# EQUIVALENT mutants, deliberately not run (each is a redundant guard, not an untested rule):
#  - "vault not a folder allowed": the next check (mode 0700 and ours, on the same lstat) already refuses a link;
#  - "file size not capped": `os.read` is bounded by the same constant, and an over-long read then fails the key-shape check;
#  - "card: non-object accepted": a non-object becomes {} and fails the id check, so the same InboxReadError is raised.
# EQUIVALENT mutants, deliberately not run (redundant guards, not untested rules):
#  - the four single 'expired' checks in default_fetch (after the headers, in the loop, at the end): a connection cut at the deadline
#    surfaces through at least one of the others or as an exception from the read, so removing ONE changes nothing observable;
#    removing ALL of them is run below ('fetch: no cut check anywhere') and is killed by the slow-header and slow-body tests;
#  - 'time: length unbounded': the regex already bounds the length (at most 35 characters);
#  - 'url: port 65536 accepted': urlsplit().port itself raises ValueError above 65535, which is refused first.
M = [
    ('non-200 read as ok', '        if status != 200:\n            raise InboxReadError(f"the Inbox answered', '        if False:\n            raise InboxReadError(f"the Inbox answered'),
    ('a redirect-ish status accepted', '        if status != 200:\n            raise InboxReadError(f"the Inbox answered', '        if status >= 500:\n            raise InboxReadError(f"the Inbox answered'),
    ("transport error text passed on", 'raise InboxReadError(f"the Inbox could not be reached ({type(e).__name__})") from None',
     'raise InboxReadError(str(e)) from None'),
    ("shape: extra keys allowed", 'set(doc) != {"pending"}', '"pending" not in doc'),
    ("shape: pending not a list allowed", ' or not isinstance(doc["pending"], list)', ''),
    ("bad json read as empty", 'raise InboxReadError("the Inbox answer is not JSON") from None', 'return []'),
    ("item cap off", 'if len(doc["pending"]) > self._max_items:', 'if False:'),
    ("item cap off by one", 'if len(doc["pending"]) > self._max_items:', 'if len(doc["pending"]) >= self._max_items:'),
    ("duplicate id allowed", 'if it.id in seen:', 'if False:'),
        ("answer size not checked", 'or len(body) > MAX_BYTES:', ':'),
    ('http url allowed', 'if (u.scheme != "https" or', 'if (False or'),
    ("url userinfo allowed", ' or "@" in u.netloc', ''),
    ("url query allowed", ' or u.query or u.fragment', ''),
    ("key shape not checked", 'if not isinstance(key, str) or not _KEY_RE.fullmatch(key):', 'if not isinstance(key, str):'),
    ("key matched by search not fullmatch", '_KEY_RE.fullmatch(key)', '_KEY_RE.search(key)'),
    ("bearer scheme dropped", '"Bearer " + self._key', 'self._key'),
    ("repr shows the key", 'return f"TenantInboxSource({self.tenant_url!r})"', 'return f"TenantInboxSource({self.tenant_url!r}, {self._key!r})"'),
    ("vault mode not checked", 'or stat.S_IMODE(vst.st_mode) != 0o700:', ':'),
        ("file mode not checked", 'and stat.S_IMODE(st.st_mode) == 0o600):', '):'),
    ("file mode 0640 allowed", 'stat.S_IMODE(st.st_mode) == 0o600', 'stat.S_IMODE(st.st_mode) & 0o007 == 0'),
    ("hard links allowed", 'and st.st_nlink == 1\n', '\n'),
    ("symlink followed", 'os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK', 'os.O_RDONLY | os.O_NONBLOCK'),
    ("other owner allowed", 'st.st_uid == os.geteuid() and st.st_nlink', 'st.st_nlink'),
        ("trailing text allowed", 'if text.endswith("\\n"):\n        text = text[:-1]', 'text = text.strip()'),
        ('non-https fetched', '    if u.scheme not in _schemes:', '    if False:'),
    ('body cap not enforced', '            if total > max_bytes:', '            if False:'),
    ("url path allowed", '            or u.path not in ("", "/")):', '            or False):'),
    ("url path: any path", 'or u.path not in ("", "/")', 'or u.path.startswith("//")'),
    ("tail slash kept in the url", 'return url.rstrip("/")', 'return url'),
    ("card: card_text kept", 'card_text="", created=created', 'card_text=str(r.get("card_text") or ""), created=created'),
    ("card: params kept", 'target=target, params=None)', 'target=target, params=r.get("params") if isinstance(r.get("params"), dict) else None)'),
    ("card: id not a uuid", 'if not isinstance(rid, str) or not _UUID.fullmatch(rid):', 'if not isinstance(rid, str):'),
    ("card: uuid by search", '_UUID.fullmatch(rid)', '_UUID.search(rid)'),
    ("card: kind unchecked", 'if not isinstance(kind, str) or not _KIND.fullmatch(kind):', 'if not isinstance(kind, str):'),
    ('card: created unchecked', '    if not isinstance(created, str) or not _real_time(created):', '    if not isinstance(created, str):'),
    ("card: field length unbounded", ' or len(v) > MAX_FIELD or', ' or'),
    ("card: field bound off by one", 'len(v) > MAX_FIELD', 'len(v) >= MAX_FIELD'),
    ("card: control characters allowed", ' or not v.isprintable()', ''),
    ("card: padding allowed", ' or v != v.strip()', ''),
        ("card: requester required but absent allowed wrongly", 'requester = _text(r.get("requester"), "requester", required=False) or ""', 'requester = _text(r.get("requester"), "requester", required=True) or ""'),
            ('fetch: HTTP error body kept', '            return status, b""\n        chunks, total', '            return status, resp.read(100)\n        chunks, total'),
    ("credential name changed", 'CREDENTIAL_FILE = "agent-inbox-read.key"', 'CREDENTIAL_FILE = "inbox-read.key"'),
    ("fetch: the timer never starts", "    timer.start()\n", "    pass\n"),
    ("fetch: the socket is shut down by close only", "                sock.shutdown(socket.SHUT_RDWR)            # wakes a read that is blocked in another thread (close alone does not)", "                pass"),
    ("fetch: no socket held for the timer", "        held.append(conn.sock)\n", "        pass\n"),
                ("fetch: the timeout is not the deadline", "    timer = threading.Timer(timeout, cut)", "    timer = threading.Timer(timeout * 100, cut)"),
    ("time: fractions refused", "(?:\\.\\d{1,9})?", ""),
    ("time: fraction length unbounded", "(?:\\.\\d{1,9})?", "(?:\\.\\d+)?"),
    ("time: no offset form", "(?:Z|[+-](\\d\\d):(\\d\\d))", "Z"),
    ("time: no real calendar check", "        datetime(y, mo, d, h, mi, sec)", "        pass"),
    ("time: offset range unchecked", "    if oh is not None and not (int(oh) <= 23 and int(om) <= 59):\n        return False", "    pass"),
    ("time: offset minutes unchecked", "int(oh) <= 23 and int(om) <= 59", "int(oh) <= 23"),
        ("json: recursion crashes", "(ValueError, UnicodeDecodeError, RecursionError, MemoryError)", "(ValueError, UnicodeDecodeError, MemoryError)"),
    ("json: memory error crashes", "(ValueError, UnicodeDecodeError, RecursionError, MemoryError)", "(ValueError, UnicodeDecodeError, RecursionError)"),
    ("url: a non-numeric port accepted", "    except ValueError:\n        raise InboxReadError(\"the tenant URL has a port that is not a number from 1 to 65535\") from None\n    if port", "    except ValueError:\n        port = None\n    if port"),
    ("url: port range unchecked", "    if port is not None and not 1 <= port <= 65535:", "    if False:"),
    ("url: port 0 accepted", "not 1 <= port <= 65535", "not 0 <= port <= 65535"),
    ("fetch: no cut check anywhere", "if expired.is_set():", "if False:", 4),
]


def run() -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS], cwd=PKG,
                          capture_output=True, text=True)


def main() -> int:
    orig = SRC.read_text()
    if run().returncode != 0:
        print("the unmutated source FAILS: fix the tests first")
        return 2
    survived = []
    try:
        for name, old, new, *rest in M:
            want = rest[0] if rest else 1
            assert orig.count(old) == want, f"mutant {name!r}: pattern must match exactly {want} time(s) ({orig.count(old)})"
            SRC.write_text(orig.replace(old, new))
            r = run()
            killed = r.returncode == 1 and "failed" in r.stdout
            print("KILLED  " if killed else "SURVIVED", name, flush=True)
            if not killed:
                survived.append(name)
    finally:
        SRC.write_text(orig)
    print(f"{len(M) - len(survived)} killed, {len(survived)} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())

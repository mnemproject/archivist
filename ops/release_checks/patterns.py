"""Content patterns for scanning shipped files: secrets, emails, home paths, cloud ids, private IPs.

ops/ship.py (#1442) is the repo's own scanner; it is not on main yet, so build.audit uses these, written to the
same classes the plan names. Replace with ship.py's when it lands. A hit is reported by RULE NAME and position
only; the matched text is never returned."""
import re

from release_checks.core import GUARD_RULES

# Placeholders and documentation domains a shipped file may legitimately show.
SAFE_EMAIL_DOMAINS = ("example.org", "example.com", "example.net", "localhost", "invalid", "test")
SAFE_EMAIL_ADDRESSES = ("noreply@anthropic.com",)  # the commit trailer's address, exactly; not the whole domain
SAFE_HOME_NAMES = {"you", "user", "username", "name", "me", "shared", "example", "yourname", "your-name", "<you>",
                   "<user>", "$user", "${user}", "runner", "ubuntu", "app", "nonroot", "root", "x", "alice", "bob"}

# In shipped files a secret is a quoted literal assigned to a secret-named setting; `token = foo(x)` is code.
_SECRET_LITERAL = re.compile(r"(?i)\b(?:secret|token|passw(?:or)?d|api[_-]?key|mnemonic|seed)\w*[\"']?\s*[:=]\s*"
                             r"[\"']([A-Za-z0-9+/_=.-]{12,})[\"']")
_PLACEHOLDER_VALUE = re.compile(r"(?i)^(x+|\.+|your|example|changeme|change-me|placeholder|redacted|dummy|sample|"
                                r"test|fake|none|null|todo|[a-z_]+\(.*)|(?:xxx|example|placeholder|dummy|fake|"
                                r"changeme|your[-_])")
# the lookbehind makes the scan linear: without it every start position inside a long run of address characters
# re-reads the whole run (a 1 MB hex line took minutes)
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])" + next(rx for n, rx in GUARD_RULES if n == "email").pattern)
_HOME = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)([^/\\\s\"'`:;,)\]}>]+)")
_PRIV_IP = re.compile(r"(?<![\d.\w-])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
                      r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(?![\d]|\.\d)")
_CLOUD = (
    ("aws-account-id", re.compile(r"\barn:aws[a-z-]*:[a-z0-9-]*:[a-z0-9-]*:\d{12}:")),
    ("gcp-service-account", re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z0-9._-]+@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com")),
    ("gcp-oauth-client", re.compile(r"\b\d{8,}-[a-z0-9]{20,}\.apps\.googleusercontent\.com")),
    ("gcp-project-path", re.compile(r"\bprojects/(?!PROJECT|<|\$|\{|-|my-|your|example|YOUR|project)[a-z][a-z0-9-]{4,28}[a-z0-9]/"
                                    r"(?:locations|serviceAccounts|secrets|topics|subscriptions|buckets|services)\b")),
)


def scan_line(line):
    """Rule names the line breaks. Never the matched text."""
    hits = []
    for name, rx in GUARD_RULES:
        if name in ("email", "assigned-secret"):
            continue
        if rx.search(line):
            hits.append(name)
    for m in _SECRET_LITERAL.finditer(line):
        if not _PLACEHOLDER_VALUE.search(m.group(1)):
            hits.append("assigned-secret")
            break
    for m in _EMAIL.finditer(line):
        domain = m.group(0).rsplit("@", 1)[1].lower()
        if m.group(0).lower() in SAFE_EMAIL_ADDRESSES:
            continue
        if not any(domain == d or domain.endswith("." + d) for d in SAFE_EMAIL_DOMAINS):
            hits.append("email")
            break
    for m in _HOME.finditer(line):
        if m.group(1).lower() not in SAFE_HOME_NAMES and not m.group(1).startswith(("<", "$", "{", "%")):
            hits.append("home-path")
            break
    if _PRIV_IP.search(line):
        hits.append("private-ip")
    for name, rx in _CLOUD:
        if rx.search(line):
            hits.append(name)
    return hits


def scan_bytes(data):
    """Rule names for a BINARY blob, scanned as latin-1 text split at newlines and NUL bytes (so a key block, an
    address or a cloud id inside a compiled or packed file is still seen). Never returns the matched text."""
    hits = set()
    for line in re.split(r"[\n\0]", data.decode("latin-1")):
        if len(line) >= 8:
            hits.update(scan_line(line))
    return sorted(hits)

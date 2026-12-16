"""src.defaults: no default admin token, debug switch, open bind or sample key in the shipped defaults.

Scans, at the commit, the files that ship as defaults: example/sample/template and .env files, config files
(under deploy/ or config/, or named config/default/settings/example/sample/template) and service entry points
(__main__/main/app/server/wsgi/asgi/entrypoint scripts, Dockerfiles, compose files). Tests, docs, vendored
third_party code and *.md are out of scope. One finding per `path:line rule`; the matched value is never shown.

Rules:
  default-secret    a token/secret/password/key setting whose value is a well-known weak default, or an env
                    lookup that falls back to a non-empty literal (os.environ.get("X_TOKEN", "literal"))
  sample-key        a key/seed/mnemonic setting holding a real-looking value (not a <placeholder>, ${VAR} or
                    your-...), a private-key block, an AWS key id, or a substrate dev seed (//Alice ...)
  debug-on          DEBUG switched on, debug=True, reload=True, FLASK_DEBUG=1
  bind-all-no-auth  a 0.0.0.0 / :: bind in a file that shows no auth marker (token, auth, bearer, api key,
                    signature, verify). Heuristic: the finding says where to look, it does not prove exposure.
Accepted findings live in ops/release-checklist-defaults-allow.json ({path, rule, reason}); not by line.
Open routes need per-service knowledge and are NOT covered here."""
import json
import re

from release_checks import gitfiles
from release_checks.core import error, fail, ok

ALLOW_FILE = "ops/release-checklist-defaults-allow.json"

EXCLUDE = re.compile(r"(^|/)(tests?|docs?|third_party|vendor|node_modules|\.git|examples?)/|(^|/)test_[^/]*$|"
                     r"(^|/)[^/]*_test\.py$|\.md$|\.lock$", re.I)
DEFAULT_FILE = re.compile(r"\.(example|sample|template|tmpl)$|(^|/)\.env(\.[^/]*)?$|\.env(\.[^/]*)?$", re.I)
CONFIG_EXT = re.compile(r"\.(ya?ml|toml|ini|cfg|conf|json)$", re.I)
CONFIG_NAME = re.compile(r"(config|default|settings|example|sample|template)", re.I)
CONFIG_DIR = re.compile(r"(^|/)(deploy|config|conf|configs)/", re.I)
ENTRY = re.compile(r"(^|/)(__main__|main|app|server|wsgi|asgi)\.py$|(^|/)[^/]*entrypoint[^/]*\.(py|sh)$|"
                   r"(^|/)Dockerfile[^/]*$|\.Dockerfile$|(^|/)(docker-)?compose[^/]*\.ya?ml$", re.I)

WEAK = r"(?:admin|changeme|change-me|change_me|password|passw0rd|secret|test|testing|dev|devel|default|token|" \
       r"letmein|root|1234\w*|qwerty|foobar|example)"
SECRET_KEY = r"[A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|pwd|api[_-]?key|auth[_-]?key)[A-Za-z0-9_]*"
PLACEHOLDER = re.compile(r"^(<[^>]*>|\$\{?[A-Za-z_][^}]*\}?|\{\{.*\}\}|%\(.*\)s|your[-_ ].*|x{3,}|\.{3}|\*+|"
                         r"<.*|replace[-_ ].*|todo.*|none|null|false|)$", re.I)

RULES = (
    ("default-secret", re.compile(r"(?i)(?:environ\.get|getenv)\(\s*[\"'][A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|"
                                  r"API_?KEY)[A-Za-z0-9_]*[\"']\s*,\s*[\"'][^\"']+[\"']")),
    ("sample-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("sample-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("sample-key", re.compile(r"[\"']//(?:Alice|Bob|Charlie|Dave|Eve|Ferdie)[\"']")),
    ("debug-on", re.compile(r"(?i)\b(?:flask_)?debug[\"']?\s*[:=]\s*[\"']?(?:true|1|yes|on)\b")),
    ("debug-on", re.compile(r"\breload\s*=\s*True\b")),
)
# a weak literal assigned to a secret-named setting. In code an unquoted word is an identifier (token=token), so
# only a quoted literal counts there; in plain config (env, yaml, ini, json) any value counts.
WEAK_CODE = re.compile(r"(?i)\b" + SECRET_KEY + r"\b[\"']?\s*[:=]\s*[\"']" + WEAK + r"[\"']\s*(?:[#,;)}\]]|$)")
WEAK_CONFIG = re.compile(r"(?i)^[\s\"'-]*" + SECRET_KEY + r"[\"']?\s*[:=]\s*[\"']?" + WEAK + r"[\"']?\s*(?:[#,;]|$)")
CODE_EXT = re.compile(r"\.(py|sh|bash)$|(^|/)Dockerfile[^/]*$|\.Dockerfile$", re.I)
KEYED_VALUE = re.compile(r"(?i)\b[A-Za-z0-9_.-]*(?:api[_-]?key|secret[_-]?key|private[_-]?key|seed|mnemonic)[\"']?"
                         r"\s*[:=]\s*[\"']?([A-Za-z0-9+/_ -]{16,})[\"']?\s*$")
BIND_ALL = re.compile(r"(?:--host[ =]|host\s*=\s*|HOST\s*=\s*|bind\s*=\s*|\bbind\s+)[\"']?(?:0\.0\.0\.0|::)(?![\w:])|"
                      r"[\"']0\.0\.0\.0[\"']")
AUTH_MARK = re.compile(r"(?i)token|auth|bearer|api[_-]?key|signature|verify")


def in_scope(path):
    if EXCLUDE.search(path):
        return False
    base = path.rsplit("/", 1)[-1]
    return bool(DEFAULT_FILE.search(path) or ENTRY.search(path)
                or (CONFIG_EXT.search(base) and (CONFIG_DIR.search(path) or CONFIG_NAME.search(base))))


def scan_text(text, path="", dir_has_auth=None):
    """-> [(line_no, rule)] for one file's text. Values are never returned. `dir_has_auth` (a Dockerfile's service
    directory shows an auth marker) is consulted instead of the file's own text when given."""
    hits = []
    lines = text.splitlines()
    has_auth = bool(AUTH_MARK.search(text)) if dir_has_auth is None else dir_has_auth
    weak = WEAK_CODE if CODE_EXT.search(path) else WEAK_CONFIG
    for n, line in enumerate(lines, 1):
        if weak.search(line):
            hits.append((n, "default-secret"))
        for rule, rx in RULES:
            if rx.search(line):
                hits.append((n, rule))
        m = KEYED_VALUE.search(line)
        if m and not PLACEHOLDER.match(m.group(1).strip()) and not re.match(r"(?i)^(<|\$|your|x{3})", m.group(1)):
            hits.append((n, "sample-key"))
        if BIND_ALL.search(line) and not has_auth:
            hits.append((n, "bind-all-no-auth"))
    return sorted(set(hits))


def run(ctx):
    try:
        # read FROM THE COMMIT, never the working tree (an uncommitted edit cannot make the commit pass)
        raw = json.loads(gitfiles.read_text(ctx.root, ctx.commit, ALLOW_FILE) or "")
        allow = {(a["path"], a["rule"]) for a in raw["allow"] if a.get("reason", "").strip()}
    except (gitfiles.GitError, ValueError, KeyError, TypeError, AttributeError):
        return error("the allow list %s is missing or unreadable at this commit" % ALLOW_FILE)
    try:
        files = [p for p in gitfiles.list_files(ctx.root, ctx.commit) if in_scope(p) and p != ALLOW_FILE]
        findings, accepted, scanned, unscanned = [], 0, 0, 0
        all_files = None
        for p in files:
            text = gitfiles.read_text(ctx.root, ctx.commit, p)
            if text is None:
                unscanned += 1  # binary or over 1 MB: not scanned, and said so
                continue
            scanned += 1
            dir_auth = None
            if re.search(r"(^|/)Dockerfile[^/]*$|\.Dockerfile$", p) and "/" in p:
                # a container's bind address is the platform's business; judge the service whose code it runs
                if all_files is None:
                    all_files = gitfiles.list_files(ctx.root, ctx.commit)
                d = p.rsplit("/", 1)[0] + "/"
                dir_auth = any(AUTH_MARK.search(gitfiles.read_text(ctx.root, ctx.commit, q) or "")
                               for q in all_files if q.startswith(d) and q.endswith(".py")
                               and not EXCLUDE.search(q))
            for n, rule in scan_text(text, p, dir_auth):
                if (p, rule) in allow:
                    accepted += 1
                else:
                    findings.append("%s:%d %s" % (p, n, rule))
    except gitfiles.GitError as e:
        return error(str(e))
    if scanned == 0:
        return error("no shipped-default files found at this commit; nothing was scanned")
    summary = "%d default files scanned, %d in-scope files binary or over 1 MB not scanned, %d findings accepted via " \
              "allow list; file list from git ls-tree, not ship.py; open routes not covered" % (
                  scanned, unscanned, accepted)
    if findings:
        return fail("%d findings: %s. %s" % (len(findings), "; ".join(findings), summary))
    return ok(summary)

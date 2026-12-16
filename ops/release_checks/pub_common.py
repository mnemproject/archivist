"""Shared plumbing for the pub.* smoke tests: configuration from env, an injectable HTTP fetch, the feed's
signature verification, and a safe unzip.

Every pub.* check is READ-ONLY: it fetches from the public build and never writes to GitHub, a bucket or a book.
Network and process calls go through the small functions `fetch` and `run_command` so tests replace them with a
fake that answers like the real thing (status, headers, bytes; exit code, stdout).

Config (all from ctx.env; the release step that calls the check supplies them):
  MNEM_PUB_VERSION        the version that was just published (required: a check never guesses what to expect)
  MNEM_PUB_PRODUCT        default reading-room          MNEM_PUB_CHANNEL   default nightly
  MNEM_PUB_BASE           default https://get.mnem.com  (https only; MNEM_PUB_ALLOW_HTTP=1 for a local test server)
  MNEM_PUB_PINNED_KEY_<LINE>  the ONE lower-case hex ed25519 public key the updater pins for that release line
                          (MNEM_PUB_PINNED_KEY_NIGHTLY, MNEM_PUB_PINNED_KEY_STABLE; required for MNEM_PUB_CHANNEL:
                          a feed is never verified against the key it names itself, and a record of one line signed
                          by the other line's key is refused, as the updater does)
"""
import hashlib
import json
import os
import pwd
import re
import signal
import stat
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

SIGNING_DOMAIN = b"yettagam-release/v1\n"
CUTOVER = datetime(2027, 1, 1, tzinfo=timezone.utc)
DEFAULT_SIGNED = ("product", "channel", "version", "released_at", "kuri", "artifacts", "source_revision",
                  "install_instructions", "publisher", "signature_scheme", "expires_at", "min_host_version")
HEX = re.compile(r"[0-9a-f]+")
MAX_FEED = 64 * 1024  # the updater's MAX_FEED_BYTES: a feed it would not read is not a pass
LINES = ("stable", "nightly")
SEMVER_RE = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
DATED_RE = re.compile(r"\d{4}\.\d{2}\.\d{2}-\d{1,6}")
MUST_BE_SIGNED = ("product", "channel", "version", "released_at", "artifacts", "publisher", "signature_scheme",
                  "expires_at", "min_host_version")
HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_DOWNLOAD = 500 * 1024 * 1024


class PubError(Exception):
    """The check could not run (config missing, network down): outcome `error`, never `pass`. The message is
    written for the record, so it never carries a response body or a header value."""


class Config:
    def __init__(self, env):
        g = env.get
        self.version = g("MNEM_PUB_VERSION", "")
        self.product = g("MNEM_PUB_PRODUCT", "reading-room")
        self.channel = g("MNEM_PUB_CHANNEL", "nightly")
        self.base = (g("MNEM_PUB_BASE", "https://get.mnem.com")).rstrip("/")
        self.allow_http = g("MNEM_PUB_ALLOW_HTTP") == "1"
        if self.channel not in LINES:
            raise PubError("MNEM_PUB_CHANNEL must be one of %s" % ", ".join(LINES))
        key = g("MNEM_PUB_PINNED_KEY_" + self.channel.upper(), "").strip()
        if key and not HEX64.fullmatch(key):
            raise PubError("MNEM_PUB_PINNED_KEY_%s must be one 64-character lower-case hex key" % self.channel.upper())
        self.pins = [key] if key else []
        self.env = env
        if not self.version:
            raise PubError("MNEM_PUB_VERSION is not set: say which version was published")
        for seg in (self.product, self.channel):
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", seg):
                raise PubError("product and channel must be plain lower-case names")
        if not (self.base.startswith("https://") or (self.allow_http and self.base.startswith("http://"))):
            raise PubError("MNEM_PUB_BASE must be https://")

    @property
    def feed_url(self):
        return "%s/%s/%s/latest.json" % (self.base, self.product, self.channel)


class _NoDowngrade(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to http(s), and never from https to anything but https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url).scheme, urllib.parse.urlsplit(newurl).scheme
        if new not in ("http", "https") or (old == "https" and new != "https"):
            raise urllib.error.HTTPError(req.full_url, code, "redirect to a weaker scheme refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, max_bytes=MAX_FEED, headers=None):
    """-> (status, headers dict lower-cased, body bytes). Replaced in tests. Raises PubError when the network or
    TLS fails; a 4xx/5xx is returned, not raised. Reads at most max_bytes+1 and refuses a larger body. A redirect
    that would leave https, or leave http(s), is refused (it comes back as the 3xx status)."""
    req = urllib.request.Request(url, headers=dict(headers or {}, **{"User-Agent": "mnem-release-checklist"}))
    try:
        with urllib.request.build_opener(_NoDowngrade).open(req, timeout=60) as r:
            body = r.read(max_bytes + 1)
            status, hdrs = r.status, {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        status, hdrs, body = e.code, {k.lower(): v for k, v in e.headers.items()}, e.read(max_bytes + 1)
    except (urllib.error.URLError, OSError) as e:
        raise PubError("could not reach %s (%s)" % (url.split("?")[0], type(e).__name__))
    if len(body) > max_bytes:
        raise PubError("response from %s is larger than the %d byte limit" % (url.split("?")[0], max_bytes))
    return status, hdrs, body


def _i_json_ok(v):
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return True
    if isinstance(v, int):
        return abs(v) <= 2 ** 53 - 1
    if isinstance(v, list):
        return all(_i_json_ok(x) for x in v)
    if isinstance(v, dict):
        return all(isinstance(k, str) and k.isascii() and _i_json_ok(x) for k, x in v.items())
    return False


def signing_payload(rec):
    names = rec.get("signed_fields", DEFAULT_SIGNED)
    signed = {k: rec[k] for k in names if k in rec and k != "signed_fields"}
    if "signed_fields" in rec:
        signed["signed_fields"] = rec["signed_fields"]
    return json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_feed(rec, pins):
    """True when rec is an ed25519 release record the real updater would also accept: the signed list (when the
    record has one) holds exactly the YIP-0036 field names, each once; the signed values are I-JSON; `publisher`
    IS one of the pinned keys; the signature verifies over the YIP-0036 payload with the domain prefix, or, for a
    record whose `released_at` is a `Z` date-time before the 2027-01-01 cutover, over the bare payload. Raises
    PubError when no ed25519 library is present: an unverifiable feed is never a pass.

    The signed list is held to EXACTLY the YIP-0036 field set, each once. That is the intersection of what the
    two real verifiers accept: `release_book.verify_ed25519` takes a superset (any known fields) and the updater's
    `signed_names`/`MUST_BE_SIGNED` takes a subset that must still cover its nine required fields; a record in
    the intersection is read the same by both."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise PubError("no ed25519 verifier here (pip install cryptography); the feed was not verified")
    if not isinstance(rec, dict) or rec.get("signature_scheme") != "ed25519":
        return False
    listed = rec.get("signed_fields", list(DEFAULT_SIGNED))
    if (not isinstance(listed, (list, tuple)) or not all(isinstance(n, str) for n in listed)
            or len(set(listed)) != len(listed) or set(listed) != set(DEFAULT_SIGNED)):
        return False
    if not _i_json_ok({k: rec[k] for k in listed if k in rec}):
        return False
    pub, sig = rec.get("publisher"), rec.get("signature")
    if not all(isinstance(v, str) and HEX.fullmatch(v) for v in (pub, sig)) or pub not in pins:
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub))
        sigb = bytes.fromhex(sig)
        bodies = [SIGNING_DOMAIN + signing_payload(rec)]
        at = rec.get("released_at")
        if isinstance(at, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", at) and \
                datetime.fromisoformat(at[:-1] + "+00:00") < CUTOVER:
            bodies.append(signing_payload(rec))
    except (ValueError, TypeError):
        return False
    for b in bodies:
        try:
            key.verify(sigb, b)
            return True
        except (InvalidSignature, ValueError):
            continue
    return False


def _no_repeats(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise ValueError("repeated member name")
        seen[k] = v
    return seen


def load_feed(cfg):
    """The parsed, signature-verified feed record naming cfg.version. Raises PubError (could not run) or
    FeedProblem (ran, and the public build is wrong)."""
    if not cfg.pins:
        raise PubError("MNEM_PUB_PINNED_KEY_%s is not set: the feed is verified against the pinned key of its "
                       "line only" % cfg.channel.upper())
    status, _, body = fetch(cfg.feed_url)
    if status != 200:
        raise FeedProblem("the feed answered HTTP %d" % status)
    try:
        rec = json.loads(body.decode("utf-8"), object_pairs_hook=_no_repeats)
    except ValueError:
        raise FeedProblem("the feed is not JSON, or repeats a member name")
    if not isinstance(rec, dict):
        raise FeedProblem("the feed is not a JSON object")
    if not verify_feed(rec, cfg.pins):
        raise FeedProblem("the feed's signature does not verify under a pinned key")
    _updater_rules(rec, cfg)
    return rec


def _when(rec, name):
    raw = rec.get(name)
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00")) if isinstance(raw, str) else None
    except ValueError:
        t = None
    if t is None or t.tzinfo is None:
        raise FeedProblem("the feed names no valid %s (a date-time with a timezone is required)" % name)
    return t.astimezone(timezone.utc)


def payload_name(version):
    return "reading-room-payload-%s.zip" % version


def payload_artifact(rec):
    """The one payload artifact, with the same checks as readingroom/updates.py `artifact(..., media_type=
    "application/zip", platform="any", files=True)`. FeedProblem when it is missing, listed twice or malformed."""
    name = payload_name(rec["version"])
    arts = rec.get("artifacts")
    found = [a for a in arts if isinstance(a, dict) and a.get("name") == name] if isinstance(arts, list) else []
    if not found:
        raise FeedProblem("the feed carries no %s" % name)
    if len(found) > 1:
        raise FeedProblem("the feed names %s twice" % name)
    a = found[0]
    if not (type(a.get("size")) is int and a["size"] > 0 and isinstance(a.get("sha256"), str)
            and HEX64.fullmatch(a["sha256"])):
        raise FeedProblem("the feed's %s has no valid size and sha256" % name)
    if a.get("media_type") != "application/zip" or a.get("platform") != "any":
        raise FeedProblem("the feed's %s is not application/zip for platform any" % name)
    if not (isinstance(a.get("files_sha256"), str) and HEX64.fullmatch(a["files_sha256"])):
        raise FeedProblem("the feed's %s names no valid files_sha256" % name)
    return a


def _updater_rules(rec, cfg):
    """What readingroom/updates.py `verify_record` and `evaluate` refuse beyond the signature, so a feed the real
    updater would refuse is not a pass: every field it reads is inside the signature; released_at and expires_at
    are timezone-aware date-times; expires_at is in the future; min_host_version is the integer string the updater
    reads as its shell generation; the channel is a release line; the version parses; the payload artifact is
    present once with its size, sha256, media type, platform and files_sha256."""
    listed = rec.get("signed_fields", list(DEFAULT_SIGNED))
    missing = [k for k in MUST_BE_SIGNED if k not in listed or k not in rec]
    if missing:
        raise FeedProblem("the feed does not carry %s inside its signature" % ", ".join(missing))
    if rec.get("channel") not in LINES:
        raise FeedProblem("the feed's channel is not a release line")
    _when(rec, "released_at")
    if _when(rec, "expires_at") <= datetime.now(timezone.utc):
        raise FeedProblem("the feed expired at %s" % rec.get("expires_at"))
    v = rec.get("min_host_version")
    if not (isinstance(v, str) and re.fullmatch(r"[1-9]\d{0,5}", v)):
        raise FeedProblem("the feed's min_host_version is not an integer shell generation the updater reads")
    ver = rec.get("version")
    if not (isinstance(ver, str) and (SEMVER_RE.fullmatch(ver) or DATED_RE.fullmatch(ver))):
        raise FeedProblem("the feed's version does not parse as M.N.P or YYYY.MM.DD-n")
    for k, want in (("product", cfg.product), ("channel", cfg.channel), ("version", cfg.version)):
        if rec.get(k) != want:
            raise FeedProblem("the feed names %s %r, expected %r" % (k, rec.get(k), want))
    payload_artifact(rec)
    for a in rec["artifacts"]:
        if not (isinstance(a, dict) and isinstance(a.get("name"), str)):
            raise FeedProblem("the feed lists an artifact without a name")


class FeedProblem(Exception):
    """The check ran and the public build is wrong: outcome `fail`."""


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, max_bytes=MAX_DOWNLOAD):
    status, _, body = fetch(url, max_bytes=max_bytes)
    if status != 200:
        raise FeedProblem("download answered HTTP %d" % status)
    with open(dest, "wb") as f:
        f.write(body)
    return len(body)


def artifact_url(cfg, rec, name):
    """Where the updater fetches a record's file (readingroom/updates.py `artifact_url`): beside the feed,
    `<line>/<YYYY-MM>/<DD>/<name>`, dated by the record's signed `released_at`."""
    t = _when(rec, "released_at")
    parts = urllib.parse.urlsplit(cfg.feed_url)
    folder = parts.path.rsplit("/", 1)[0]
    url = urllib.parse.urlunsplit(parts._replace(path="%s/%s/%s/%s" % (folder, t.strftime("%Y-%m"),
                                                                       t.strftime("%d"), name), query="",
                                                 fragment=""))
    if not (url.startswith("https://") or (cfg.allow_http and url.startswith("http://"))):
        raise PubError("the artifact URL must be https://")
    return url


def pick_artifact(rec, name_env):
    arts = rec.get("artifacts")
    if not isinstance(arts, list) or not arts:
        raise FeedProblem("the feed lists no artifacts")
    if name_env:
        for a in arts:
            if a.get("name") == name_env:
                return a
        raise FeedProblem("the feed has no artifact named %s" % name_env)
    return arts[0]


def safe_extract(zip_path, dest, max_total=2 * 1024 ** 3):
    """Unzip into dest refusing absolute or `..` names, backslashes, symlinks and a zip that expands past max_total.
    Returns the member count. Raises FeedProblem for an unsafe zip."""
    n = 0
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        if sum(i.file_size for i in infos) > max_total:
            raise FeedProblem("the zip expands past the extraction limit")
        for i in infos:
            name = i.filename
            parts = name.split("/")
            if name.startswith("/") or "\\" in name or ".." in parts or (len(name) > 1 and name[1] == ":"):
                raise FeedProblem("the zip has an unsafe member name")
            if stat.S_ISLNK(i.external_attr >> 16):
                raise FeedProblem("the zip has a symlink member")
        z.extractall(dest)
        for i in infos:
            mode = (i.external_attr >> 16) & 0o7777
            if mode & 0o111 and not i.is_dir():
                os.chmod(os.path.join(dest, i.filename), 0o755)
            n += 1
    return n


NOTES = (".release.json", ".release.json.sig", ".checked.json")  # the shell's own notes, outside FILES.json
MAX_FILES_RECORD = 16 * 1024 * 1024


def _open_inside(folder, rel):
    """A read-only fd for the REGULAR file folder/rel, or None. Never follows a link at the last component
    (O_NOFOLLOW), requires the real path to stay inside the real folder and fstat to say regular file. The fd's
    contents are never shown to anyone."""
    root = os.path.realpath(folder)
    path = os.path.join(root, rel)
    parent = os.path.realpath(os.path.dirname(path))
    if parent != root and not parent.startswith(root + os.sep):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return fd


def _hash_fd(fd, cap=None):
    h, n = hashlib.sha256(), 0
    with os.fdopen(fd, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            n += len(chunk)
            if cap is not None and n > cap:
                return None, None
            h.update(chunk)
    return h.hexdigest(), n


def verify_install(folder, art):
    """None when every file in `folder` is exactly what the SIGNED payload artifact says (readingroom/updates.py
    `verify_payload`): FILES.json hashes to the artifact's files_sha256, and the folder holds exactly the files it
    lists with exactly those hashes (links and special files never match). Otherwise a reason made of COUNTS only:
    nothing the install holds is ever echoed. A command that writes a version file or a FILES.json of its own
    cannot pass: the expected hash is the feed's, not the install's."""
    fd = _open_inside(folder, "FILES.json")
    if fd is None:
        return "the install has no readable FILES.json"
    raw = b""
    with os.fdopen(fd, "rb") as f:
        raw = f.read(MAX_FILES_RECORD + 1)
    if len(raw) > MAX_FILES_RECORD:
        return "the install's FILES.json is too large"
    if hashlib.sha256(raw).hexdigest() != art["files_sha256"]:
        return "the install's file list is not the signed one"
    try:
        files = json.loads(raw)
    except ValueError:
        return "the install's file list does not parse"
    if not (isinstance(files, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())):
        return "the install's file list has the wrong shape"
    want = dict(files, **{"FILES.json": art["files_sha256"]})
    have = {}
    root = os.path.realpath(folder)
    for d, dirs, names in os.walk(root, followlinks=False):
        for name in list(dirs):
            if os.path.islink(os.path.join(d, name)):
                have[os.path.relpath(os.path.join(d, name), root).replace(os.sep, "/")] = "link"
                dirs.remove(name)
        for name in names:
            rel = os.path.relpath(os.path.join(d, name), root).replace(os.sep, "/")
            if rel in NOTES:
                continue
            fd = _open_inside(root, rel)
            if fd is None:
                have[rel] = "special"
                continue
            have[rel] = _hash_fd(fd)[0]
    extra = len(set(have) - set(want))
    missing = len(set(want) - set(have))
    changed = len([k for k in set(have) & set(want) if have[k] != want[k]])
    if extra or missing or changed:
        return "the install's files are not the signed ones (%d extra, %d changed, %d missing)" % (
            extra, changed, missing)
    return None


def guarded(fn):
    """Wrap a pub check body: PubError -> error (could not run), FeedProblem -> fail (the public build is wrong)."""
    from release_checks.core import error, fail

    def run(ctx):
        try:
            return fn(Config(ctx.env), ctx)
        except PubError as e:
            return error(str(e))
        except FeedProblem as e:
            return fail(str(e))
        except OSError as e:  # the scratch area or an extracted file could not be written: could not run
            return error("a local file operation failed (%s)" % type(e).__name__)
    run.__doc__ = fn.__doc__
    return run


SENSITIVE_HOME_DIRS = (".mnem-vault", ".mnem-archivist", ".claude", ".ssh", ".gnupg", ".aws", ".config/gcloud",
                       "Library/Keychains", "Library/Application Support")
# Mach services a walled command may still look up: name resolution, logging, preferences, the user database.
# Everything else (pasteboard, launchservicesd, the keychain daemons, AppleEvents' targets) is refused.
MACH_ALLOW = ("com.apple.system.opendirectoryd.libinfo", "com.apple.system.opendirectoryd.membership",
              "com.apple.system.notification_center", "com.apple.logd", "com.apple.logd.events",
              "com.apple.system.logger", "com.apple.diagnosticd", "com.apple.cfprefsd.daemon",
              "com.apple.cfprefsd.agent", "com.apple.dnssd.service", "com.apple.SystemConfiguration.configd",
              "com.apple.SystemConfiguration.DNSConfiguration", "com.apple.SystemConfiguration.NetworkInformation",
              "com.apple.AppleDatabaseChanged", "com.apple.FSEvents", "com.apple.fseventsd", "com.apple.bsd.dirhelper",
              "com.apple.system.DirectoryService.libinfo_v1", "com.apple.system.DirectoryService.membership_v1",
              "com.apple.coreservices.quarantine-resolver", "com.apple.lsd.mapdb", "com.apple.lsd.modifydb")
_KEYCHAIN_MACH = ("com.apple.SecurityServer", "com.apple.securityd", "com.apple.secd", "com.apple.trustd",
                  "com.apple.security", "com.apple.ctkd", "com.apple.CryptoTokenKit")


BROAD_DENY = ("/Users", "/Volumes", "/private/var/folders", "/private/tmp", "/tmp", "/private/var/tmp",
              "/opt/homebrew/var", "/usr/local/var")


def denied_roots(home):
    """Every folder the wall denies for reads and writes, apart from `deny=` extras: the broad list, the home folder
    and its sensitive subfolders."""
    return list(BROAD_DENY) + [home] + [os.path.join(home, d) for d in SENSITIVE_HOME_DIRS]


def real_home():
    """The account's home from the user database, never from $HOME (a wrapper, `sudo -H` or a scratch HOME may
    have changed that)."""
    return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)


def wall_profile(scratch, deny=None, network=False, home=None, runtime=(), allow_read=()):
    """The sandbox-exec profile text. Allow-by-default, then, later rules winning:
      files   reads and writes of the real home (from the user database), /Users, /Volumes, /private/var/folders,
              /private/tmp, /tmp, /private/var/tmp and the homebrew/local var dirs are denied (other sessions' scratch
              and worktrees live there); `scratch` is re-allowed; writes are denied everywhere else except
              /dev. `deny` adds paths (tests).
      network all denied. With network=True only outbound TCP to port 443 is allowed, and loopback and Unix
              sockets (the local Reading Room API, ssh-agent, gpg-agent) are denied again after it.
      process exec is allowed only from the system directories and scratch; information about other processes
              (process-info, kern.proc*, procargs) is denied; POSIX shared memory is denied;
              signals to processes outside the wall are denied; lsopen and AppleEvents are denied; /usr/bin/security
              cannot be exec'd (a COPY of it is stopped by the keychain mach denials below).
      mach    lookup is denied except MACH_ALLOW (the keychain names are denied by name and by prefix).
    Not a deny-default profile: dyld, the frameworks and the libraries a downloaded build needs make one a
    moving target; this one is as strict as that allows, and the PR says what is not covered."""
    home = os.path.realpath(home or real_home())
    scratch = os.path.realpath(scratch)
    q = lambda p: '(subpath "%s")' % p.replace("\\", "\\\\").replace('"', '\\"')
    denied = denied_roots(home) + [os.path.realpath(d) for d in deny or []]
    runtime = [os.path.realpath(r) for r in runtime]
    exec_ok = ["/usr/bin", "/bin", "/usr/sbin", "/sbin", "/usr/libexec", "/System", "/Library/Developer/CommandLineTools",
               "/Applications/Xcode.app/Contents/Developer", scratch] + runtime
    lines = ["(version 1)", "(allow default)",
             "(deny file-read* file-write* %s)" % " ".join(q(d) for d in denied),
             "(deny file-write*)",
             "(allow file-write* (subpath \"/dev\"))",
             "(allow file-read* file-write* %s)" % q(scratch)]
    for d in (os.path.realpath(x) for x in deny or []):
        if d == scratch or d.startswith(scratch + "/"):  # a denied path inside scratch stays denied
            lines.append("(deny file-read* file-write* %s)" % q(d))
    # the runtime (and any read allowance) is read-only; a later rule wins, so re-deny whatever the wall denies that
    # lies INSIDE one (runtime_paths already refuses a runtime that contains a denied folder)
    for d in runtime + [os.path.realpath(x) for x in allow_read]:
        lines.append("(allow file-read* %s)" % q(d))
        lines += ["(deny file-read* file-write* %s)" % q(x) for x in denied
                  if x.casefold().startswith(d.rstrip("/").casefold() + "/")]  # APFS: case-insensitive
    lines += ["(deny process-exec*)", "(allow process-exec* %s)" % " ".join(q(d) for d in exec_ok),
              "(deny process-exec %s)" % " ".join('(literal "%s")' % b for b in NO_EXEC),
              "(deny process-info* (target others))", "(deny ipc-posix-shm*)", "(deny ipc-sysv-shm ipc-sysv-sem ipc-sysv-msg)",
              "(deny sysctl-read (sysctl-name-prefix \"kern.proc\") (sysctl-name \"kern.procargs2\") "
              "(sysctl-name \"kern.procargs\"))"]
    lines += ["(deny network*)"]
    if network:
        lines.append("(allow network-outbound (remote tcp \"*:443\"))")
    lines += ["(deny network* (remote unix-socket))", "(deny network* (remote ip \"localhost:*\"))",
              "(deny network-bind)"]
    if network:  # name resolution talks to mDNSResponder over this one Unix socket
        lines.append("(allow network-outbound (remote unix-socket (path-literal \"/private/var/run/mDNSResponder\")))")
    lines += ["(deny signal (target others))", "(deny lsopen)", "(deny appleevent-send)",
              "(deny mach-register)",
              "(deny mach-lookup)",
              "(allow mach-lookup %s)" % " ".join('(global-name "%s")' % n for n in MACH_ALLOW),
              "(deny mach-lookup %s)" % " ".join('(global-name "%s")' % n for n in _KEYCHAIN_MACH),
              "(deny mach-lookup (global-name-prefix \"com.apple.security\") (global-name-prefix "
              "\"com.apple.pasteboard\") (global-name-prefix \"com.apple.coreservices.launchservicesd\") "
              "(global-name-prefix \"com.apple.xpc.launchd\") (global-name-prefix \"com.apple.system.\"))",
              "(allow mach-lookup (global-name \"com.apple.system.opendirectoryd.libinfo\") (global-name "
              "\"com.apple.system.opendirectoryd.membership\") (global-name \"com.apple.system.notification_center\") "
              "(global-name \"com.apple.system.logger\") (global-name \"com.apple.system.DirectoryService.libinfo_v1\") "
              "(global-name \"com.apple.system.DirectoryService.membership_v1\"))"]
    return "\n".join(lines)


def wall_argv(argv, scratch, deny=None, network=False, home=None, runtime=(), allow_read=()):
    """`argv` wrapped in the sandbox-exec profile of `wall_profile`, or PubError when no wall is available (a
    check that runs downloaded code never runs it bare)."""
    exe = "/usr/bin/sandbox-exec"
    if sys.platform != "darwin" or not os.path.exists(exe):
        raise PubError("no sandbox available here (sandbox-exec, macOS): downloaded code is not run without a wall")
    return [exe, "-p", wall_profile(scratch, deny, network, home, runtime, allow_read)] + list(argv)


# system tools a walled command may not start even though their directory is allowed: the keychain CLI, launchd's
# CLI (launchd itself is NOT walled off: see wall_profile), AppleScript, `open`, remote shells, sudo
NO_EXEC = ("/usr/bin/security", "/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/ssh",
           "/usr/bin/ssh-add", "/usr/bin/ssh-agent", "/usr/bin/scp", "/usr/bin/sftp", "/usr/bin/sudo", "/usr/bin/su",
           "/usr/bin/pbcopy", "/usr/bin/pbpaste", "/usr/bin/sandbox-exec", "/usr/bin/crontab", "/usr/bin/at")
MAX_OUTPUT = 1 << 20


def run_command(argv, cwd, env, timeout=600, scratch=None, deny=None, network=False, home=None, runtime=(),
                allow_read=()):
    """-> (returncode, stdout text). Replaced in tests. The command runs behind `wall_argv` (PubError when there
    is no wall, or when the wall's profile does not apply), in its own session. Its stdout and stderr go to FILES
    in scratch, never a pipe, so a descendant that keeps them open cannot block the check. The wait is bounded:
    on timeout the process group is killed and given 5 seconds to be reaped. When it exits, its group is killed
    and so is every process still holding a file open under scratch (`lsof +D`). A descendant that called
    setsid() AND closed every file in scratch AND moved its working directory out of it is a KNOWN GAP."""
    scratch = scratch or cwd
    wrapped = wall_argv(argv, scratch, deny, network, home, runtime, allow_read)
    base = tempfile.mkdtemp(prefix="run-", dir=scratch)
    out_path, err_path = os.path.join(base, "stdout"), os.path.join(base, "stderr")
    try:
        with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
            try:
                proc = subprocess.Popen(wrapped, cwd=cwd, env=env, stdout=out_f, stderr=err_f,
                                        stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                raise PubError("could not run the command (%s)" % type(e).__name__)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            _kill_group(proc)
            left = _reap_scratch(scratch)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise PubError("the command could not be stopped")
        if left:
            raise PubError("%d process(es) started by the command survived the sweep: the check cannot vouch for "
                           "the machine" % len(left))
        if timed_out:
            raise PubError("the command did not finish in %d seconds and was killed" % timeout)
        if proc.returncode == 65 and _head(err_path).startswith(b"sandbox-exec:"):
            raise PubError("the sandbox profile did not apply (sandbox-exec exited 65): downloaded code was not run")
        if proc.returncode == 71 and _head(err_path).startswith(b"sandbox-exec: execvp()"):
            raise PubError("the wall does not allow running %s (exec allowlist: system directories, scratch and "
                           "MNEM_PUB_RUNTIME): the check could not run" % os.path.basename(argv[0]))
        return proc.returncode, _head(out_path).decode("utf-8", "replace")
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _head(path, n=MAX_OUTPUT):
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _holders(scratch):
    """pids (not this process) with a file or working directory under scratch, by `lsof +D`."""
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-t", "+D", scratch], capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        # no sweep means no promise that nothing is left running: that is not a pass
        raise PubError("could not list the processes holding the scratch folder (%s)" % type(e).__name__)
    if r.returncode not in (0, 1):  # lsof exits 1 when it finds nothing
        raise PubError("lsof failed (exit %d): the scratch folder could not be swept" % r.returncode)
    return sorted({int(p) for p in r.stdout.split() if p.isdigit() and int(p) != os.getpid()})


def _reap_scratch(scratch):
    """Kill every process (but this one) with a file or working directory under scratch: what escaped the group
    with setsid() but still holds a file there. Best effort, bounded to 20 seconds a pass. Returns the pids still
    there after a second look, which the caller reports as an `error`."""
    pids = _holders(scratch)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if not pids:
        return []
    time.sleep(0.5)
    return _holders(scratch)


def _on_disk_path(p):
    """The path as the file system spells it (letter case included), from F_GETPATH on an open descriptor.
    APFS is case-insensitive: realpath does not fix case, and the sandbox matches a rule whatever the case."""
    import fcntl
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | (getattr(os, "O_DIRECTORY", 0) if os.path.isdir(p) else 0)
    fd = os.open(p, flags)
    try:
        raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
    finally:
        os.close(fd)
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace")


def runtime_paths(cfg):
    """MNEM_PUB_RUNTIME: absolute paths (os.pathsep-separated) of the interpreter or app bundle a doctor/updater
    needs (for example the Reading Room shell's bundled Python under /Applications), allowed for READ and EXEC (never
    write) inside the wall. A folder grants its WHOLE subtree, siblings included; a file grants only itself. Each
    must be a real path as the file system spells it (case and all: checked with F_GETPATH), with no symlink in it,
    below a top-level folder, not under and not CONTAINING any folder the wall denies (home folder, /Users,
    /Volumes, /tmp, /private/tmp, /private/var, /var, /opt/homebrew/var, /usr/local/var, /System/Volumes), the
    comparison done case-insensitively too. A user-writable folder is the person's to trust. PubError otherwise."""
    raw = cfg.env.get("MNEM_PUB_RUNTIME", "")
    out = []
    home = real_home()
    bad_roots = denied_roots(home) + ["/private/var", "/var", "/System/Volumes", "/private/etc/ssh", "/dev"]
    for p in [x for x in raw.split(os.pathsep) if x]:
        norm = os.path.normpath(p)
        if not os.path.isabs(p) or norm != p or not os.path.exists(p):
            raise PubError("MNEM_PUB_RUNTIME must list existing normalised absolute paths")
        if os.path.realpath(p) != norm:
            raise PubError("MNEM_PUB_RUNTIME paths must not pass through a symlink (give the real path)")
        try:
            spelled = _on_disk_path(p)
        except OSError as e:
            raise PubError("MNEM_PUB_RUNTIME path cannot be opened: %s" % e.strerror)
        if spelled != norm:
            raise PubError("MNEM_PUB_RUNTIME must be spelled as the file system spells it (%s)" % spelled)
        if len([c for c in norm.split("/") if c]) < 2:
            raise PubError("MNEM_PUB_RUNTIME paths must be below a top-level folder, not the folder itself")
        low = norm.casefold()
        for bad in bad_roots:
            b = bad.rstrip("/").casefold()
            if low == b or low.startswith(b + "/"):
                raise PubError("MNEM_PUB_RUNTIME may not be under %s" % bad)
            if b.startswith(low + "/"):
                raise PubError("MNEM_PUB_RUNTIME may not contain %s (it would re-open what the wall denies)" % bad)
        out.append(norm)
    return out


def command_from_env(cfg, name):
    """A command as a JSON list of strings in env var `name` (no shell). PubError when absent or malformed."""
    raw = cfg.env.get(name)
    if not raw:
        raise PubError("%s is not set (a JSON list, the command to run in the extracted folder)" % name)
    try:
        argv = json.loads(raw)
    except ValueError:
        argv = None
    if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
        raise PubError("%s must be a JSON list of strings" % name)
    return argv


def clean_env(scratch):
    """The environment a downloaded build runs under: a scratch HOME, a minimal PATH, nothing inherited."""
    home = os.path.join(scratch, "home")
    os.makedirs(home, exist_ok=True)
    return {"HOME": home, "PATH": "/usr/bin:/bin:/usr/local/bin", "LANG": "C.UTF-8", "TMPDIR": scratch}

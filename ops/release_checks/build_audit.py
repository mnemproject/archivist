"""build.audit: scan the finished zip's members as data (nothing is extracted or executed).

Which zips: MNEM_BUILD_ZIP, one path or several separated by os.pathsep (the release zip and its payload zip).
None given is `error`. For each zip it fails on:
  - a symlink member, a member name that is absolute, has `..`, a backslash or an empty part (zip-slip shapes)
  - a member that is not a tracked file of the commit (the ship list, until ops/ship.py #1442 is on main; a
    top-level folder shared by every member is stripped first, or MNEM_BUILD_ZIP_PREFIX when set)
  - a line matching a content rule (release_checks/patterns.py): secret shapes, emails, home paths, cloud ids,
    private IPs. Binary members (a NUL byte) are scanned as bytes, never skipped.
  - a zip, wheel or jar inside the zip is opened (to 3 levels, inside the 200 MB budget) and its members audited
    as `outer!inner`. A member is treated as a zip when it is named .zip/.whl/.jar, starts with a zip local
    header, or carries an end-of-central-directory record in its last 64 KB (offset archives: a .pyz, junk in
    front); one that will not open is `nested-archive-unreadable`. A gzip/xz/bzip2/7z/zstd member (a .tar.gz, a
    .pem.gz) is NOT opened: it is the finding `compressed-archive` unless its exact name is allow-listed; a duplicate member name and a
    directory entry that carries data are findings
  - a member over 5 MB (rule `oversize`): it cannot be scanned here, so it fails unless allow-listed
Accepted findings live in ops/release-checklist-audit-allow.json ({member, rule, reason}), READ FROM THE COMMIT;
`member` may be an fnmatch pattern (for example `*.png`) except for the secret rules, which take exact member
names only; a bare glob (`*`, `**`, `*/*`) is refused (error); `[` is refused in any glob; content rules need a
literal FOLDER part (`docs/*`, `vendor/*/LICENSE`); suffix-only globs (`*.png`) are for `oversize` only; the rules
`compressed-archive` and `nested-archive-unreadable` take exact names only.
Known gaps, all of which PASS today (stated, not hidden): junk in front of a zip whose local header AND end record
are both damaged; raw zlib, lzma-alone, lz4, rar and `.Z` data; gzip data appended after text; a fake trailing end
record hiding an earlier real zip (Python reads the last one); an exact-name allow of a compressed member accepts
contents nobody saw. An encrypted or unsupported-method member is `error` naming the member. The rule is exact. An `oversize` allow covers the SIZE
only: the member is still scanned. A zip with 0 members is `error`. Evidence is `member:line rule`
(`member (binary) rule` for a binary member) and counts; the matched text is never shown. A zip over 200 MB
expanded is `error`."""
import fnmatch
import json
import io
import os
import re
import stat
import tempfile
import lzma
import zipfile
import zlib

from release_checks import gitfiles, patterns
from release_checks.core import error, fail, ok

ALLOW_FILE = "ops/release-checklist-audit-allow.json"
MAX_TOTAL = 200 * 1024 * 1024
MAX_MEMBER = 5 * 1024 * 1024


def _bad_name(name):
    parts = name.split("/")
    return (name.startswith("/") or "\\" in name or ".." in parts or
            any(p == "" for p in parts[:-1]) or (len(name) > 1 and name[1] == ":"))


def _strip_prefix(names, tracked, forced):
    if forced:
        return forced.rstrip("/") + "/"
    tops = {n.split("/", 1)[0] for n in names if "/" in n}
    if len(tops) == 1 and all("/" in n for n in names) and not (tops & {t.split("/", 1)[0] for t in tracked}):
        return tops.pop() + "/"
    return ""


SECRET_RULES = ("private-key-block", "aws-access-key-id", "github-token", "api-key-sk", "slack-token",
                "assigned-secret")
_GLOB = set("*?[")


EXACT_RULES = SECRET_RULES + ("compressed-archive", "nested-archive-unreadable")


def bad_allow_entry(member, rule):
    """Why an allow entry is refused, or None. The secret rules and the archive rules allow exact member names
    only. Any other rule may use a glob, but never `[` (fnmatch's bracket classes are not parsed here), a leading `/`
    or a `..` part. A content rule's glob needs a LITERAL FOLDER part (`docs/*`, `vendor/*/LICENSE`): a suffix-only
    glob (`*.py`, `*abc`) would hide a finding in every file of that kind, so it is allowed for `oversize` only,
    where it also needs a literal part of 3+ characters (`*.png`)."""
    if not isinstance(member, str) or not member.strip():
        return "empty member"
    if member.startswith("/") or ".." in member.split("/"):
        return "the member %r (a leading / or a .. part)" % member
    has_glob = any(c in _GLOB for c in member)
    if not has_glob:
        return None
    if rule in EXACT_RULES:
        return "a glob for the rule %s (exact member names only)" % rule
    if "[" in member:
        return "the glob %r (no [...] classes)" % member
    segs = member.split("/")
    if rule == "oversize":
        if not any(len(r) >= 3 for r in re.split(r"[*?]+", member) if r):
            return "a bare glob %r (it needs a literal part of 3+ characters)" % member
    elif not any(seg and not (set(seg) & _GLOB) for seg in segs[:-1]):
        return "the glob %r (a content rule needs a literal folder part, e.g. docs/*)" % member
    return None


def _allowed(allow, rel, rule):
    for m, r in allow:
        if r != rule:
            continue
        if rule in EXACT_RULES:
            if m == rel:
                return True
        elif fnmatch.fnmatchcase(rel, m):
            return True
    return False


CHUNK = 1024 * 1024
OVERLAP = 64 * 1024  # a key header padded with up to this many [A-Z ] characters still cannot straddle two chunks
MAX_DEPTH = 3
ARCHIVE_EXT = (".zip", ".whl", ".jar")


_COMPRESSED = ((b"\x1f\x8b", "gzip"), (b"\xfd7zXZ\x00", "xz"), (b"7z\xbc\xaf\x27\x1c", "7z"),
               (b"\x28\xb5\x2f\xfd", "zstd"), (b"BZh", "bzip2"))
EOCD = b"PK\x05\x06"


def _sniff(head, tail):
    """(looks like a zip, compressed-format name or None) from a member's first bytes and last 64 KB. A zip is
    recognised by a local header at the start OR an end-of-central-directory record near the end (an offset
    archive: a .pyz with a shebang, a zip with junk in front)."""
    zipish = head.startswith(b"PK\x03\x04") or EOCD in tail
    comp = None
    for magic, name in _COMPRESSED:
        if head.startswith(magic) and (name != "bzip2" or (len(head) > 9 and head[3:4].isdigit()
                                                           and head[4:10] == b"\x31\x41\x59\x26\x53\x59")):
            comp = name
    return zipish, comp


def _scan_member(z, info, name):
    """Stream one member in chunks (never the whole of it in memory)
    -> (is_binary, [(where, rule)], looks_like_zip, compressed_format)."""
    hits, seen, tail, lineno, binary = [], set(), b"", 1, None
    head, last = b"", b""
    with z.open(info) as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            if len(head) < 16:
                head += chunk[:16 - len(head)]
            last = (last + chunk)[-65557:]
            if binary is None:
                binary = b"\0" in chunk
            if binary:
                for rule in patterns.scan_bytes(tail + chunk):
                    if rule not in seen:
                        seen.add(rule)
                        hits.append(("%s (binary)" % name, rule))
                tail = (tail + chunk)[-OVERLAP:]
                continue
            buf = tail + chunk
            cut = buf.rfind(b"\n") + 1
            body, tail = buf[:cut], buf[cut:]
            for line in body.decode("utf-8", "replace").splitlines():
                hits += [("%s:%d" % (name, lineno), r) for r in sorted(set(patterns.scan_line(line)))]
                lineno += 1
    if binary is False and tail:
        hits += [("%s:%d" % (name, lineno), r) for r in sorted(set(patterns.scan_line(tail.decode("utf-8", "replace"))))]
    zipish, comp = _sniff(head, last)
    return bool(binary), hits, zipish, comp


def audit_zip(path, tracked, allow, prefix_env):
    """-> (findings [str], accepted int, stats dict)."""
    findings, accepted = [], 0
    stats = {"members": 0, "binary": 0, "oversize": 0, "scanned": 0, "nested": 0, "expanded": 0}
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        if not [i for i in infos if not i.is_dir()]:
            raise ValueError("0 members")
        _members(z, infos, "", "", tracked, allow, prefix_env, 0, findings, stats)
    acc = stats.pop("accepted", 0)
    return findings, acc, stats


def _members(z, infos, label, keylabel, tracked, allow, prefix_env, depth, findings, stats):
    """Audit the members of one zip. `label` is the outer-archive prefix (`outer.whl!`) for nested ones."""
    for i in infos:  # a directory entry with an unsafe name, or with data in it, is as bad as a file
        if i.is_dir() and _bad_name(i.filename.rstrip("/")):
            findings.append("%s%s unsafe-member-name" % (label, i.filename.replace("\\", "/")))
        elif i.is_dir() and i.file_size > 0:
            findings.append("%s%s directory-entry-with-data" % (label, i.filename))
    infos = [i for i in infos if not i.is_dir()]
    stats["expanded"] += sum(i.file_size for i in infos)
    if stats["expanded"] > MAX_TOTAL:
        raise ValueError("zip expands to more than the audit limit")
    names = [i.filename for i in infos]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        findings.append("%s%s duplicate-member-name" % (label, dup))
    prefix = _strip_prefix(names, tracked, prefix_env) if depth == 0 else ""
    for i in infos:
        stats["members"] += 1
        name = i.filename
        shown = label + name
        if _bad_name(name):
            findings.append("%s unsafe-member-name" % shown.replace("\\", "/"))
            continue
        mode = (i.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            findings.append("%s symlink" % shown)
            continue
        rel = name[len(prefix):] if prefix and name.startswith(prefix) else name
        if depth == 0 and rel not in tracked:
            findings.append("%s not-in-ship-list" % name)
        key = keylabel + rel  # what an allow entry names: `outer.whl!inner/path`, outer name without the version folder
        if i.file_size > MAX_MEMBER:
            stats["oversize"] += 1
            # the allow covers the SIZE only: the member is scanned all the same
            if _allowed(allow, key, "oversize"):
                stats["accepted"] = stats.get("accepted", 0) + 1
            else:
                findings.append("%s oversize" % shown)
        try:
            is_bin, hits, zipish, comp = _scan_member(z, i, shown)
        except (RuntimeError, NotImplementedError, EOFError, ValueError, OSError, zlib.error, lzma.LZMAError,
                zipfile.BadZipFile) as e:
            # encrypted (RuntimeError), a compression method this Python lacks (NotImplementedError), a bad CRC
            # (BadZipFile), a corrupt deflate/bzip2/lzma stream (zlib.error, OSError, LZMAError) or a truncated one: the member cannot be audited, which is an error, and the evidence names it
            raise ValueError("member %s cannot be read (%s)" % (shown, type(e).__name__))
        stats["binary" if is_bin else "scanned"] += 1
        if comp:
            if _allowed(allow, key, "compressed-archive"):
                stats["accepted"] = stats.get("accepted", 0) + 1
            else:
                findings.append("%s compressed-archive (%s: not opened)" % (shown, comp))
        for where, rule in hits:
            if _allowed(allow, key, rule):
                stats["accepted"] = stats.get("accepted", 0) + 1
            else:
                findings.append("%s %s" % (where, rule))
        if zipish or name.lower().endswith(ARCHIVE_EXT):
            _nested(z, i, shown, key, tracked, allow, depth, findings, stats)


def _nested(z, info, shown, key, tracked, allow, depth, findings, stats):
    """An archive inside the archive ships its members too: look inside, to MAX_DEPTH levels (a wheel is a zip)."""
    if depth + 1 > MAX_DEPTH:
        findings.append("%s nested-archive-too-deep" % shown)
        return
    stats["nested"] += 1
    with tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024) as buf:
        n = 0
        with z.open(info) as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                n += len(chunk)
                if stats["expanded"] + n > MAX_TOTAL:
                    raise ValueError("zip expands to more than the audit limit")
                buf.write(chunk)
        buf.seek(0)
        try:
            inner = zipfile.ZipFile(buf)
        except (zipfile.BadZipFile, NotImplementedError, OSError, EOFError, ValueError):
            # sniffed as a zip (a local header or an end record) or named like one, and it will not open: its
            # members ship unseen, so that is a finding, never a silent skip
            if _allowed(allow, key, "nested-archive-unreadable"):
                stats["accepted"] = stats.get("accepted", 0) + 1
            else:
                findings.append("%s nested-archive-unreadable" % shown)
            return
        with inner:
            ii = inner.infolist()
            if ii:
                _members(inner, ii, shown + "!", key + "!", tracked, allow, "", depth + 1, findings, stats)


def run(ctx):
    raw = ctx.env.get("MNEM_BUILD_ZIP", "")
    zips = [p for p in raw.split(os.pathsep) if p]
    if not zips:
        return error("no finished zip given: set MNEM_BUILD_ZIP (the release zip, and its payload zip after "
                     "os.pathsep)")
    try:
        tracked = set(gitfiles.list_files(ctx.root, ctx.commit))
        if ALLOW_FILE not in tracked:
            return error("the audit allow list %s does not exist at this commit" % ALLOW_FILE)
        # read FROM THE COMMIT, never the working tree
        raw = json.loads(gitfiles.read_text(ctx.root, ctx.commit, ALLOW_FILE) or "")
        allow = {(a["member"], a["rule"]) for a in raw["allow"] if a.get("reason", "").strip()}
    except gitfiles.GitError as e:
        return error("git could not read this commit: %s" % e)
    except (ValueError, KeyError, TypeError, AttributeError):
        return error("the audit allow list %s is missing or unreadable at this commit" % ALLOW_FILE)
    refused = [bad_allow_entry(m, r) for m, r in sorted(allow)]
    refused = [x for x in refused if x]
    if refused:
        return error("the audit allow list %s has entries that are too wide: %s" % (ALLOW_FILE, "; ".join(refused)))
    findings, accepted, totals = [], 0, {"members": 0, "binary": 0, "oversize": 0, "scanned": 0, "nested": 0}
    for z in zips:
        try:
            f, a, s = audit_zip(z, tracked, allow, ctx.env.get("MNEM_BUILD_ZIP_PREFIX", ""))
        except (OSError, zipfile.BadZipFile, ValueError) as e:
            why = str(e) if isinstance(e, ValueError) else type(e).__name__
            return error("%s could not be audited as a zip (%s)" % (os.path.basename(z), why))
        tag = "" if len(zips) == 1 else os.path.basename(z) + ": "
        findings += [tag + x for x in f]
        accepted += a
        for k in totals:
            totals[k] += s[k]
    summary = ("%d zips, %d members, %d text and %d binary members scanned, %d nested archives opened, %d oversize, "
               "%d findings accepted via allow list; ship list is git ls-tree, not ship.py"
               % (len(zips), totals["members"], totals["scanned"], totals["binary"], totals["nested"],
                  totals["oversize"], accepted))
    if findings:
        return fail("%d findings. %s. %s" % (len(findings), summary, "; ".join(findings)))
    return ok(summary)

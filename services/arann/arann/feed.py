"""The Archivist's release feed, read by arann's daily tick (auto-update plan S4, docs/auto-update-build-plan.md).

    https://get.mnem.com/archivist/<line>/latest.json     (once track P5 publishes it)
    file:///…/latest.json                                 (a dry run; `arann upgrade <dep> --feed <url>`)

A feed record is a release record that CARRIES the signed suite pin of that release:

    {"schema": "mnem-release-feed/v1", "product": "mnem-archivist", "line": "nightly",
     "version": "0.18.0", "tag": "v0.18.0", "suite_pin": {"pin": {...}, "sig": {...}}}

The feed is a POINTER, never an authority. A release is one arann may move a service to only when:

  1. its suite pin verifies under a key pinned in ops/release-pins.json (`ops/suite-pin.py`'s verify);
  2. the pin names THIS release: the record's version, and this checkout's product;
  3. the release tag, after the check's fetch, resolves in this checkout to the commit the pin names: the code a
     service will run comes from that tag (ops/update.py moves to tags), never from the feed.

A DOWNLOADED copy (no git: `arann.zipinstall`) has no tag to check, so its third check is the signed pin itself: it must
name the line this copy follows and the zip's own size and sha256 (`download`), which are checked before the zip is
opened. The signature covers the Archivist's own code and mnem-core, not the third-party Python packages its setup then
installs from PyPI (a clone's setup does the same).

A signature does not say that a release is the NEWEST: whoever controls the feed can keep naming an old one. So the
highest release that ever verified here is kept, a feed that names an older one is said to have gone back, and a release
signed long ago is said to be old (`went_back`, `old_release`).

Then `service_rows` compares, service by service, what the release would run with what each service RUNS: the
`service_install` record (S3) when the archive's book has one, else installed.json (the machine's cache), saying which
it used. The codebook distribution (docs/code-distribution-build-plan.md) is not read here yet: the tag is.

TWO SHAPES are read (`load`): the inline record above (a dry run's, `dry_run_record`), and what get.mnem.com publishes
(auto-update P5): a YIP-0036 `release` record on the archivist line whose artifact named `release.json` IS the signed
suite pin, read from the line's dated file route and checked against the record's size and sha256
(`from_release_record`). Either way the pin is what is verified; anything else is refused, never guessed at.
"""
from __future__ import annotations

import hashlib
import json
import re
import os
import subprocess
from pathlib import Path
from typing import Callable, Mapping, Optional
from urllib.parse import urlsplit

from . import installed as ins
from .manifest import REPO_ROOT, Manifest

SCHEMA = "mnem-release-feed/v1"
DEFAULT_BASE = "https://get.mnem.com"
DEFAULT_LINE = "nightly"
#: a test or a dry run points arann at another feed without touching the deployment's settings
ENV = "MNEM_ARCHIVIST_FEED"
MAX_BYTES = 1 << 20


#: a feed whose newest release was signed longer ago than this may be stuck: said, never refused
OLD_DAYS = 45


class FeedError(RuntimeError):
    pass


def went_back(names: str, seen: str) -> str:
    return (f"the release feed now names {names}, but this Archivist has already seen the newer {seen}, signed. A feed should "
            f"never go back: it may be out of date, or someone may be holding updates from you. Nothing is updated from it. "
            f"Look at get.mnem.com, and check again later")


def old_release(pin: Mapping, now=None) -> Optional[str]:
    """A plain warning when the feed's newest release was signed long ago (None: it is recent, or does not say)."""
    from datetime import datetime, timezone
    try:
        at = datetime.fromisoformat(str(pin.get("created_at")))
        days = ((now or datetime.now(timezone.utc)) - at).days
    except (ValueError, TypeError):
        return None
    if days <= OLD_DAYS:
        return None
    return (f"the newest release in the feed was signed on {at:%Y-%m-%d}, {days} days ago. The feed may be out of date: look at "
            f"get.mnem.com for a newer one")


def default_url(line: str = DEFAULT_LINE, base: str = DEFAULT_BASE) -> str:
    return f"{base.rstrip('/')}/archivist/{line}/latest.json"


def settings_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "feed.json"


def feed_url(data: Path, env: Optional[Mapping[str, str]] = None) -> str:
    """The feed this deployment reads: MNEM_ARCHIVIST_FEED, else <data>/upgrade/feed.json's url, else the default."""
    env = os.environ if env is None else env
    if env.get(ENV):
        return env[ENV]
    try:
        url = json.loads(settings_file(data).read_text()).get("url")
    except (OSError, ValueError, AttributeError):
        url = None
    return url if isinstance(url, str) and url else default_url()


def follows(data: Path, env: Optional[Mapping[str, str]] = None) -> str:
    """The line this deployment follows: the one its feed ADDRESS names (`…/archivist/<line>/latest.json`, the
    person's setting), else the default. A release signed for another line is refused in a downloaded copy."""
    m = re.search(r"/archivist/([a-z][a-z0-9-]*)/latest\.json$", feed_url(data, env))
    return m.group(1) if m else DEFAULT_LINE


def set_url(data: Path, url: Optional[str]) -> None:
    """Point the deployment at a feed (None: back to the default)."""
    p = settings_file(data)
    if url is None:
        p.unlink(missing_ok=True)
        return
    _check_scheme(url)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"url": url}, indent=2) + "\n")


def _check_scheme(url: str) -> str:
    scheme = urlsplit(url).scheme
    if scheme not in ("https", "file"):
        raise FeedError(f"a feed is https:// or file:// ({url!r} is neither)")
    return scheme


def open_url(url: str, timeout: float = 20.0):
    """An open https:// or file:// address, to read in a `with`. A redirect to anything but https is refused."""
    import urllib.request
    if _check_scheme(url) == "file":
        return open(urllib.request.url2pathname(urlsplit(url).path), "rb")

    class HttpsOnly(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if urlsplit(newurl).scheme != "https":
                raise FeedError(f"{url} redirects to an address that is not https")
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    return urllib.request.build_opener(HttpsOnly).open(url, timeout=timeout)    # noqa: S310 — https (checked above)


def fetch(url: str, timeout: float = 20.0) -> bytes:
    with open_url(url, timeout=timeout) as r:
        body = r.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise FeedError(f"{url}: larger than {MAX_BYTES} bytes")
    return body


def parse(raw: bytes) -> dict:
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise FeedError(f"the feed record is not JSON ({e})") from None
    if not isinstance(rec, dict) or rec.get("schema") != SCHEMA:
        raise FeedError(f"not a {SCHEMA} record")
    for k in ("product", "version", "tag"):
        if not isinstance(rec.get(k), str) or not rec[k]:
            raise FeedError(f"the feed record has no {k}")
    if not isinstance(rec.get("suite_pin"), dict):
        raise FeedError("the feed record carries no suite pin")
    return rec


RELEASE_YTYPE = "/ytypes/release/"
PIN_ASSET = "release.json"
_SHA256 = re.compile(r"[0-9a-f]{64}")


def from_release_record(rec: Mapping, url: str, read: Callable[[str], bytes]) -> dict:
    """The feed record for a YIP-0036 `release` record (what get.mnem.com's `/<product>/<channel>/latest.json`
    serves once the release book carries the archivist line, auto-update P5): its artifact named exactly
    `release.json` is the signed suite pin. It is read from the line's dated file route,
    `<line>/<YYYY-MM>/<DD>/release.json` (the shard of `released_at`, UTC), and must have the record's `size` and
    `sha256`. The pin is then verified as any feed's is (`verify`), so the record adds no trust of its own: its
    `product` (the book's line name, `archivist`) is not compared; the pin's product is."""
    from datetime import datetime, timezone
    for k in ("product", "channel", "version", "released_at"):
        if not isinstance(rec.get(k), str) or not rec[k]:
            raise FeedError(f"the release record has no {k}")
    arts = [a for a in rec.get("artifacts") or [] if isinstance(a, dict) and a.get("name") == PIN_ASSET]
    if len(arts) != 1:
        raise FeedError(f"the release record carries {'no' if not arts else 'more than one'} {PIN_ASSET} (the suite "
                        f"pin): nothing to verify")
    art = arts[0]
    if not isinstance(art.get("sha256"), str) or not _SHA256.fullmatch(art["sha256"]) \
            or not isinstance(art.get("size"), int) or isinstance(art.get("size"), bool) or not 0 < art["size"] <= MAX_BYTES:
        raise FeedError(f"the record's {PIN_ASSET} has no usable size and sha256")
    if not url.endswith("/latest.json"):
        raise FeedError("a release record is read from <line>/latest.json, so its files can be found beside it")
    try:
        at = datetime.fromisoformat(rec["released_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        raise FeedError(f"released_at {rec['released_at']!r} is not a date-time") from None
    files = f"{url[:-len('/latest.json')]}/{at:%Y-%m}/{at:%d}"
    art_url = f"{files}/{PIN_ASSET}"
    try:
        data = read(art_url)
    except FileNotFoundError:          # the record is there and names it: say so (never "no feed yet")
        raise FeedError(f"the record's {PIN_ASSET} is not there: {art_url}") from None    # the reason first (errors
        # are cut to 300 characters, and a long path would cut it off)
    if len(data) != art["size"] or hashlib.sha256(data).hexdigest() != art["sha256"]:
        raise FeedError(f"the {PIN_ASSET} served is not the one the record names (size or sha256 differ)")
    try:
        env = json.loads(data)
        pin = env["pin"]
        version = pin["version"]
    except (ValueError, KeyError, TypeError):
        raise FeedError(f"the record's {PIN_ASSET} is not a suite pin envelope") from None
    if not isinstance(version, str):
        raise FeedError(f"the record's {PIN_ASSET} names no version")
    return {"schema": SCHEMA, "product": str(pin.get("product", "")), "line": rec["channel"], "version": version,
            "tag": f"v{version}", "suite_pin": env, "files": files,
            "record": {"product": rec["product"], "version": rec["version"], "released_at": rec["released_at"],
                       "pin_sha256": art["sha256"]}}


def load(url: str, read: Callable[[str], bytes] = None) -> dict:
    """The feed record at `url`, either shape: a `mnem-release-feed/v1` record (a dry run's), or a YIP-0036 release
    record whose `release.json` artifact is the suite pin (`from_release_record`)."""
    read = read or fetch
    raw = read(url)
    try:
        rec = json.loads(raw)
    except ValueError as e:
        raise FeedError(f"the feed record is not JSON ({e})") from None
    if isinstance(rec, dict) and rec.get("ytype") == RELEASE_YTYPE:
        return from_release_record(rec, url, read)
    return {**parse(raw), "files": url.rsplit("/", 1)[0]}        # its files sit beside it


def _tag_commit(repo: Path, tag: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def verify(rec: Mapping, repo: Path = REPO_ROOT, *, pins: Optional[list] = None, line: str = DEFAULT_LINE,
           tag_commit: Callable[[Path, str], Optional[str]] = _tag_commit) -> dict:
    """`{ok, signed, signature, why, pin}`: may a service be moved to this release (the module's three checks)?"""
    SP, V = ins.suite_pin(), ins.version_tool()
    env = rec["suite_pin"]
    product = V._product(repo)
    try:
        signed, why = SP.verify(env, pins, tag_version=rec["version"], product=product)
    except Exception as e:  # noqa: BLE001 — PinError (no cryptography), a crafted pin
        signed, why = False, f"not checked: {e}"
    pin = env.get("pin") if isinstance(env.get("pin"), dict) else {}
    out = {"ok": False, "signed": bool(signed), "signature": why, "why": "", "pin": pin}
    if rec.get("product") != product:
        out["why"] = f"the feed names {rec.get('product')!r}, this checkout is {product!r}"
        return out
    if not signed:
        out["why"] = f"the suite pin does not verify ({why})"
        return out
    try:
        if V.parse(rec["tag"]) != V.parse(rec["version"]):
            out["why"] = f"the feed's tag {rec['tag']} is not its version {rec['version']}"
            return out
    except Exception:  # noqa: BLE001
        out["why"] = f"the feed's tag {rec['tag']!r} is not a release tag"
        return out
    if V.zip_release(repo) is not None:
        from . import zipinstall
        if pin.get("line") != line:
            out["why"] = (f"its signature is for the {pin.get('line') or 'unnamed'} line, and this copy follows the "
                          f"{line} line")
            return out
        if not isinstance(pin.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", pin["commit"]):
            out["why"] = "its signature names no commit"
            return out
        _d, why = zipinstall.download_of(pin, rec["version"])
        out.update(ok=why is None, why=why or "")
        return out
    have = tag_commit(repo, rec["tag"])
    if have is None:
        out["why"] = f"the release tag {rec['tag']} is not in this checkout yet (the check fetches it)"
        return out
    if have != pin.get("commit"):
        out["why"] = (f"the tag {rec['tag']} here is {have[:12]}, the signed pin names {str(pin.get('commit'))[:12]}: "
                      f"not moved to")
        return out
    out["ok"] = True
    return out


def target_of(pin: Mapping, source: str, where: str) -> Optional[dict]:
    """What the release runs for a service from `source`: {version, commit} (the Archivist's code), {digest} (a
    binary for this platform), {commit} (the console); None when the release names no build of it."""
    src = ((pin.get("sources") or {}).get(source)) if isinstance(pin.get("sources"), dict) else None
    if source == "archivist":
        c = (src or {}).get("commit") or pin.get("commit")
        return {"version": pin.get("version"), "commit": c} if c else None
    w = ins._wanted(pin, source, where)
    return w


def service_rows(installed_body: Mapping, pin: Mapping, records: Optional[Mapping] = None,
                 prints: Optional[Mapping] = None) -> list:
    """One row per installed service: what it runs (`running`, and from which `basis`), what the release runs
    (`target`), and whether it is `behind`. A `service_install` record and the machine's cache that disagree are
    flagged (`disagrees`): the record is what the running service last CONFIRMED. `prints`: the release's fingerprints, for an
    archive whose services move through the list (`upgrade.on_google`): one made from the same files is not behind."""
    rows = []
    for name, e in sorted((installed_body.get("services") or {}).items()):
        if not isinstance(e, Mapping):
            continue
        src, where = str(e.get("source", "")), str(e.get("where", ""))
        rec = (records or {}).get(name)
        running = {"version": e.get("version"), "commit": e.get("commit"), "digest": e.get("digest")}
        basis = "installed.json"
        disagrees = False
        if isinstance(rec, Mapping) and rec.get("version"):
            disagrees = (rec.get("version"), rec.get("commit")) != (e.get("version"), e.get("commit"))
            running = {"version": rec.get("version"), "commit": rec.get("commit"), "digest": e.get("digest")}
            basis = "service_install"
        t = target_of(pin, src, where)
        if not t or src == ins.CHAIN_NODE:              # the chain's node: its own step, never moved by a release
            behind, to = False, None
        elif "digest" in t:
            behind, to = bool(t["digest"]) and running.get("digest") != t["digest"], pin.get("version")
        elif src == "archivist":
            behind = running.get("commit") != t["commit"] and ins._older(running.get("version"), t["version"])
            to = t["version"]
        else:
            behind = bool(t.get("commit")) and (e.get("commit") != t.get("commit") or (
                name in ins.ARCHIVIST_BUILT and ins._older(e.get("version"), pin.get("version"))))
            to = pin.get("version")
        if behind and where != "local" and not disagrees and ins.prints_tool().same(e, prints, name):
            behind, to = False, e.get("version")         # nothing it is made from has changed in this release
        prev = e.get("previous") if isinstance(e.get("previous"), Mapping) else {}
        rows.append({"name": name, "where": where, "source": src, "running": running.get("version"),
                     "previous": prev.get("version") if prev.get("commit") else None,
                     "running_commit": running.get("commit"), "basis": basis, "disagrees": disagrees,
                     "target": to, "target_commit": (t or {}).get("commit"), "behind": bool(behind)})
    return rows


def records_for(m: Manifest, call: Optional[Callable[[str, dict], dict]]) -> tuple[Optional[dict], Optional[str]]:
    """({service: record}, None), or (None, why) when the book cannot be read (no toolbox, not founded)."""
    if call is None:
        return None, "no toolbox for this deployment"
    try:
        out = call("list_service_installs", {"deployment": m.deployment})
    except (Exception, SystemExit) as e:  # noqa: BLE001 — ToolboxUnreachable is a SystemExit
        return None, str(e) or type(e).__name__
    if (out or {}).get("status") != "done":
        return None, str((out or {}).get("reason") or (out or {}).get("status") or "no answer")
    return {r["service"]: r for r in out.get("records") or [] if isinstance(r, dict) and r.get("service")}, None


def check(m: Manifest, *, read: Callable[[str], bytes] = fetch, call=None, repo: Path = REPO_ROOT,
          pins: Optional[list] = None, tag_commit=_tag_commit, env: Optional[Mapping[str, str]] = None) -> dict:
    """The feed half of `arann upgrade --check`: read, verify, diff. Never raises; a feed that cannot be read or does
    not verify says why and lists nothing to move."""
    url = feed_url(m.data, env)
    out: dict = {"url": url, "version": None, "line": None, "ok": False, "signed": False, "signature": "",
                 "error": None, "services": [], "behind": [], "records": None, "created_at": None, "went_back": False,
                 "warnings": []}
    try:
        rec = load(url, read)
    except FileNotFoundError:
        out["error"] = "no feed at this address yet"
        return out
    except Exception as e:  # noqa: BLE001 — unreachable, 404 (P5 not published), malformed
        out["error"] = str(e)[:300] or type(e).__name__
        return out
    out.update(version=rec["version"], line=rec.get("line"))
    v = verify(rec, repo, pins=pins, tag_commit=tag_commit, line=follows(m.data, env))
    if v["ok"]:
        out["created_at"] = v["pin"].get("created_at")
        out["warnings"] += [w for w in [old_release(v["pin"])] if w]
    if v["ok"] and ins.version_tool().zip_release(repo) is not None:
        have = kept_release(m.data, repo, pins=pins, line=follows(m.data, env))
        if have and ins._older(rec["version"], have["version"]):       # never replaced by an older one
            out["went_back"] = True
            out["warnings"].insert(0, went_back(rec["version"], have["version"]))
        else:
            keep_release(m.data, rec)                # what a plan reads: a downloaded copy has no tags
    out.update(ok=v["ok"], signed=v["signed"], signature=v["signature"], error=v["why"] or None)
    records, why = records_for(m, call)
    out["records"] = "service_install" if records is not None else f"installed.json only ({why})"
    from . import upgrade
    rows = service_rows(ins.read(m.data), v["pin"], records, v["pin"].get("prints") if v["ok"] and upgrade.on_google(m) else None)
    from .launch import builds_here
    # a downloaded copy holds one version's code, so its services move together (Update all)
    is_zip = ins.version_tool().zip_release(repo) is not None
    ours = set() if is_zip else {s.name for s in m.local_services() if builds_here(m, s)}
    for r in rows:      # S5: what `arann upgrade --service` can move on its own (the archive's own local code)
        r["movable"] = r["name"] in ours and r["where"] == "local"
        if r["behind"] and r["where"] == "local" and r["source"].startswith("binary:") and is_zip:
            r.update(behind=False, kept_program=True)     # a downloaded copy cannot fetch it: kept on the one it runs
    out["services"] = rows
    out["behind"] = [r["name"] for r in rows if r["behind"]] if v["ok"] else []
    return out


def kept_file(data: Path) -> Path:
    return Path(data) / "upgrade" / "release-record.json"


def keep_release(data: Path, rec: Mapping) -> None:
    p = kept_file(data)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({k: rec[k] for k in ("schema", "product", "line", "version", "tag", "suite_pin")
                               if k in rec}, sort_keys=True) + "\n")
    os.replace(tmp, p)


def kept_release(data: Path, repo: Path = REPO_ROOT, *, pins: Optional[list] = None,
                 line: Optional[str] = None) -> Optional[dict]:
    """The highest release a check verified, verified AGAIN now: its pin, or None. The file alone proves nothing."""
    try:
        rec = parse(kept_file(data).read_bytes())
        v = verify(rec, repo, pins=pins, line=line or follows(data))
    except Exception:  # noqa: BLE001 — absent, malformed, crafted
        return None
    return {**v["pin"], "_signed": True, "_signature": v["signature"], "_tag": rec["tag"]} if v["ok"] else None


def dry_run_record(envelope: Mapping, *, line: str = "nightly", product: Optional[str] = None) -> dict:
    """A feed record for a signed suite pin envelope: what a dry run writes until P5 publishes the real one."""
    pin = envelope["pin"]
    return {"schema": SCHEMA, "product": product or pin["product"], "line": line, "version": pin["version"],
            "tag": f"v{pin['version']}", "suite_pin": dict(envelope)}

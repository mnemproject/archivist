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


class FeedError(RuntimeError):
    pass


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


def fetch(url: str, timeout: float = 20.0) -> bytes:  # pragma: no cover — exercised through file:// in tests
    if _check_scheme(url) == "file":
        p = Path(urlsplit(url).path)
        if p.stat().st_size > MAX_BYTES:
            raise FeedError(f"{url}: larger than {MAX_BYTES} bytes")
        return p.read_bytes()
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:      # noqa: S310 — https only (checked above)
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
    art_url = f"{url[:-len('/latest.json')]}/{at:%Y-%m}/{at:%d}/{PIN_ASSET}"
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
            "tag": f"v{version}", "suite_pin": env,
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
    return parse(raw)


def _tag_commit(repo: Path, tag: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    return p.stdout.strip() or None


def verify(rec: Mapping, repo: Path = REPO_ROOT, *, pins: Optional[list] = None,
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


def service_rows(installed_body: Mapping, pin: Mapping, records: Optional[Mapping] = None) -> list:
    """One row per installed service: what it runs (`running`, and from which `basis`), what the release runs
    (`target`), and whether it is `behind`. A `service_install` record and the machine's cache that disagree are
    flagged (`disagrees`): the record is what the running service last CONFIRMED."""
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
        if not t:
            behind, to = False, None
        elif "digest" in t:
            behind, to = bool(t["digest"]) and running.get("digest") != t["digest"], pin.get("version")
        elif src == "archivist":
            behind = running.get("commit") != t["commit"] and ins._older(running.get("version"), t["version"])
            to = t["version"]
        else:
            behind, to = bool(t.get("commit")) and e.get("commit") != t.get("commit"), pin.get("version")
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
                 "error": None, "services": [], "behind": [], "records": None}
    try:
        rec = load(url, read)
    except FileNotFoundError:
        out["error"] = "no feed at this address yet"
        return out
    except Exception as e:  # noqa: BLE001 — unreachable, 404 (P5 not published), malformed
        out["error"] = str(e)[:300] or type(e).__name__
        return out
    out.update(version=rec["version"], line=rec.get("line"))
    v = verify(rec, repo, pins=pins, tag_commit=tag_commit)
    out.update(ok=v["ok"], signed=v["signed"], signature=v["signature"], error=v["why"] or None)
    records, why = records_for(m, call)
    out["records"] = "service_install" if records is not None else f"installed.json only ({why})"
    rows = service_rows(ins.read(m.data), v["pin"], records)
    from .launch import builds_here
    ours = {s.name for s in m.local_services() if builds_here(m, s)}
    for r in rows:      # S5: what `arann upgrade --service` can move on its own (the archive's own local code)
        r["movable"] = r["name"] in ours and r["where"] == "local"
    out["services"] = rows
    out["behind"] = [r["name"] for r in rows if r["behind"]] if v["ok"] else []
    return out


def dry_run_record(envelope: Mapping, *, line: str = "nightly", product: Optional[str] = None) -> dict:
    """A feed record for a signed suite pin envelope: what a dry run writes until P5 publishes the real one."""
    pin = envelope["pin"]
    return {"schema": SCHEMA, "product": product or pin["product"], "line": line, "version": pin["version"],
            "tag": f"v{pin['version']}", "suite_pin": dict(envelope)}

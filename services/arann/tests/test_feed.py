"""The release feed (auto-update plan S4): read, verified against a pinned key AND this checkout's tag, then each
service diffed against what it runs (its service_install record, else installed.json)."""
import base64
import json
import os
import sys

import pytest

from arann import feed
from arann import installed as ins
from arann import upgrade as up
from arann.manifest import REPO_ROOT, parse

SEED = bytes(range(32))
NEW = "e" * 40


def _keys():
    SP = ins.suite_pin()
    ed, ser = SP._ed25519()
    pub = ed.Ed25519PrivateKey.from_private_bytes(SEED).public_key().public_bytes(ser.Encoding.Raw,
                                                                                    ser.PublicFormat.Raw)
    return [{"name": "throwaway", "key_id": SP.key_id(pub), "public": base64.b64encode(pub).decode()}]


def _env(version="0.99.0", commit=NEW, product=None):
    SP = ins.suite_pin()
    product = product or ins.version_tool()._product(REPO_ROOT)
    pin = SP.build(product=product, version=version, commit=commit, breaking=False, chain_write=[], migrations=[])
    return SP.sign(pin, SEED)


def _m(tmp_path):
    raw = {"apiVersion": "arann/v1", "kind": "Deployment", "spec": {"project": "p", "services": [
        {"name": "index", "run": {"process": [sys.executable]}, "health": {"http": "http://127.0.0.1:1/health"}},
        {"name": "intake", "run": {"process": [sys.executable]}, "health": {"http": "http://127.0.0.1:2/healthz"}},
    ]}}
    m = parse(raw, deployment="home", data=tmp_path / "data", tools_dir=tmp_path / "tools")
    for n in ("index", "intake"):
        ins.record(m.data, "home", {n: {"where": "local", "source": "archivist", "version": "0.98.0",
                                        "commit": "a" * 40}}, by="arann up")
    return m


def test_a_record_is_parsed_strictly():
    rec = feed.dry_run_record(_env())
    assert feed.parse(json.dumps(rec).encode()) == rec and rec["tag"] == "v0.99.0"
    for broken in (b"nope", json.dumps({**rec, "schema": "x"}).encode(),
                   json.dumps({k: v for k, v in rec.items() if k != "suite_pin"}).encode(),
                   json.dumps({**rec, "version": ""}).encode()):
        with pytest.raises(feed.FeedError):
            feed.parse(broken)


def test_verified_only_under_a_pinned_key_and_this_checkouts_tag():
    rec = feed.dry_run_record(_env())
    at = lambda repo, tag: NEW                                                   # noqa: E731
    assert feed.verify(rec, pins=_keys(), tag_commit=at)["ok"]
    v = feed.verify(rec, tag_commit=at)                    # ops/release-pins.json does not pin the throwaway key
    assert not v["ok"] and "does not pin" in v["signature"]
    assert "not in this checkout" in feed.verify(rec, pins=_keys(), tag_commit=lambda r, t: None)["why"]
    assert "not moved to" in feed.verify(rec, pins=_keys(), tag_commit=lambda r, t: "f" * 40)["why"]
    other = feed.dry_run_record(_env(product="someone-else"))
    assert not feed.verify(other, pins=_keys(), tag_commit=at)["ok"]
    replay = {**rec, "version": "1.0.0", "tag": "v1.0.0"}       # a genuine pin of another release, re-labelled
    assert not feed.verify(replay, pins=_keys(), tag_commit=at)["ok"]
    retag = {**rec, "tag": "v0.98.0"}
    assert "is not its version" in feed.verify(retag, pins=_keys(), tag_commit=at)["why"]


def test_rows_prefer_the_confirmed_record_and_flag_a_disagreement(tmp_path):
    m = _m(tmp_path)
    pin = _env()["pin"]
    rows = {r["name"]: r for r in feed.service_rows(ins.read(m.data), pin)}
    assert rows["index"]["behind"] and rows["index"]["target"] == "0.99.0" and rows["index"]["basis"] == "installed.json"
    recs = {"index": {"service": "index", "version": "0.99.0", "commit": NEW}}
    rows = {r["name"]: r for r in feed.service_rows(ins.read(m.data), pin, recs)}
    assert not rows["index"]["behind"] and rows["index"]["basis"] == "service_install" and rows["index"]["disagrees"]
    assert rows["intake"]["behind"] and not rows["intake"]["disagrees"]


def test_check_lists_nothing_to_move_unless_verified(tmp_path):
    m = _m(tmp_path)
    f = tmp_path / "latest.json"
    f.write_text(json.dumps(feed.dry_run_record(_env())))
    env = {feed.ENV: f.as_uri()}
    out = feed.check(m, env=env, pins=_keys(), tag_commit=lambda r, t: NEW)
    assert out["ok"] and out["behind"] == ["index", "intake"] and out["version"] == "0.99.0"
    assert out["records"].startswith("installed.json only")
    bad = feed.check(m, env=env, tag_commit=lambda r, t: NEW)                 # the real pins: not this key
    assert not bad["ok"] and bad["behind"] == [] and len(bad["services"]) == 2
    gone = feed.check(m, env={feed.ENV: (tmp_path / "none.json").as_uri()})
    assert gone["error"] == "no feed at this address yet" and gone["services"] == []


def test_records_come_from_the_book_when_the_toolbox_answers(tmp_path):
    m = _m(tmp_path)
    f = tmp_path / "latest.json"
    f.write_text(json.dumps(feed.dry_run_record(_env())))

    def call(tool, params):
        assert (tool, params) == ("list_service_installs", {"deployment": "home"})
        return {"status": "done", "records": [{"service": "index", "version": "0.99.0", "commit": NEW}]}
    out = feed.check(m, env={feed.ENV: f.as_uri()}, pins=_keys(), tag_commit=lambda r, t: NEW, call=call)
    assert out["records"] == "service_install" and out["behind"] == ["intake"]


def test_the_feed_setting_and_its_override(tmp_path):
    d = tmp_path / "data"
    assert feed.feed_url(d, env={}) == "https://get.mnem.com/archivist/nightly/latest.json"
    feed.set_url(d, "file:///x/latest.json")
    assert feed.feed_url(d, env={}) == "file:///x/latest.json"
    assert feed.feed_url(d, env={feed.ENV: "file:///y"}) == "file:///y"
    with pytest.raises(feed.FeedError):
        feed.set_url(d, "http://plain.example/latest.json")
    feed.set_url(d, None)
    assert feed.feed_url(d, env={}).startswith("https://get.mnem.com/")


def test_upgrade_check_records_the_feed_and_never_fails_on_it(tmp_path, monkeypatch):
    m = _m(tmp_path)
    monkeypatch.setattr(up, "fetch_tags", lambda run: None)
    body = up.check(m, fetch=False)
    assert body["feed"]["error"] == "no feed at this address yet"           # conftest: a missing file:// feed

    def boom(url):
        raise RuntimeError("network down")
    body = up.check(m, fetch=False, feed_read=boom)
    assert "network down" in body["feed"]["error"] and body["schema"] == up.CHECK_SCHEMA
    assert up.read_check(m.data)["feed"]["error"]


def test_the_daily_tick_files_what_waited_for_a_signature(tmp_path):
    m = _m(tmp_path)
    rec = {"deployment": "home", "service": "index", "where": "local", "source": "archivist", "version": "0.98.0",
           "commit": "a" * 40, "confirmed_by": "version_probe", "confirmed_at": "t", "by": "t"}
    ins._write_pending(m.data, [rec])
    seen = []
    note = up._file_pending(m, call=lambda tool, p: seen.append(p) or {"status": "done", "filed": p["records"]})
    assert "filed" in note and seen == [{"records": [rec]}] and ins.read_pending(m.data) == []
    assert up._file_pending(m, call=None) == ""


# ---- P5: get.mnem.com's YIP-0036 release record, whose release.json artifact is the suite pin ------------------

def _published(tmp_path, env_bytes, *, released_at="2026-12-12T21:30:05Z", name="release.json", sha=None, size=None,
               extra_arts=()):
    """A line folder as getmnem serves it: <line>/latest.json (the record) and <line>/<YYYY-MM>/<DD>/<file>."""
    import hashlib
    line = tmp_path / "archivist" / "nightly"
    day = line / released_at[:7] / released_at[8:10]
    day.mkdir(parents=True)
    (day / name).write_bytes(env_bytes)
    art = {"name": name, "kuri": "blake3://" + "0" * 64, "size": size if size is not None else len(env_bytes),
           "sha256": sha or hashlib.sha256(env_bytes).hexdigest()}
    rec = {"ytype": "/ytypes/release/", "product": "archivist", "channel": "nightly", "version": "2026.12.12-1",
           "released_at": released_at, "kuri": "blake3://" + "1" * 64,
           "artifacts": [{"name": "mnem-archivist-snapshot.zip", "kuri": "blake3://" + "2" * 64, "size": 9,
                          "sha256": "3" * 64}, art, *extra_arts]}
    (line / "latest.json").write_text(json.dumps(rec))
    return (line / "latest.json").as_uri()


def _envbytes(**kw):
    return json.dumps(_env(**kw), indent=1, sort_keys=True).encode()


def test_a_release_record_is_read_through_its_release_json_artifact(tmp_path):
    url = _published(tmp_path, _envbytes())
    rec = feed.load(url)
    assert rec["version"] == "0.99.0" and rec["tag"] == "v0.99.0" and rec["line"] == "nightly"
    assert rec["record"]["product"] == "archivist" and rec["record"]["version"] == "2026.12.12-1"
    assert feed.verify(rec, pins=_keys(), tag_commit=lambda r, t: NEW)["ok"]


def test_check_reads_the_published_line_end_to_end(tmp_path):
    m = _m(tmp_path)
    url = _published(tmp_path, _envbytes())
    out = feed.check(m, env={feed.ENV: url}, pins=_keys(), tag_commit=lambda r, t: NEW)
    assert out["ok"] and out["version"] == "0.99.0" and out["behind"] == ["index", "intake"]
    assert not feed.check(m, env={feed.ENV: url}, tag_commit=lambda r, t: NEW)["ok"]    # real pins: refused


@pytest.mark.parametrize("over,why", [
    ({"sha": "f" * 64}, "not the one the record names"),
    ({"size": 3}, "not the one the record names"),
    ({"name": "other.json"}, "no release.json"),
    ({"extra_arts": [{"name": "release.json", "kuri": "blake3://" + "4" * 64, "size": 1, "sha256": "5" * 64}]},
     "more than one"),
    ({"released_at": "not a date"}, "not a date-time"),
])
def test_a_record_whose_pin_artifact_does_not_hold_up_is_refused(tmp_path, over, why):
    released = over.pop("released_at", "2026-12-12T21:30:05Z")
    if released == "not a date":
        url = _published(tmp_path, _envbytes())
        rec = json.loads(open(url[len("file://"):]).read())
        rec["released_at"] = released
        open(url[len("file://"):], "w").write(json.dumps(rec))
    else:
        url = _published(tmp_path, _envbytes(), released_at=released, **over)
    with pytest.raises(feed.FeedError, match=why):
        feed.load(url)


def test_the_artifact_is_found_by_the_records_utc_day(tmp_path):
    url = _published(tmp_path, _envbytes(), released_at="2026-12-12T21:30:05Z")
    rec = json.loads(open(url[len("file://"):]).read())
    rec["released_at"] = "2026-12-13T03:00:05+05:30"           # the same UTC day, written in IST
    open(url[len("file://"):], "w").write(json.dumps(rec))
    assert feed.load(url)["version"] == "0.99.0"


def test_the_inline_dry_run_shape_still_loads(tmp_path):
    f = tmp_path / "latest.json"
    f.write_text(json.dumps(feed.dry_run_record(_env())))
    assert feed.load(f.as_uri())["version"] == "0.99.0"


def test_verified_release_reads_the_published_shape_too(tmp_path, monkeypatch):
    m = _m(tmp_path)
    url = _published(tmp_path, _envbytes())
    monkeypatch.setenv(feed.ENV, url)
    v = up.verified_release(m, pins=_keys(), tag_commit=lambda r, t: NEW)
    assert v["ok"] and v["version"] == "0.99.0"


def test_a_record_whose_pin_file_is_missing_says_so(tmp_path):
    m = _m(tmp_path)
    url = _published(tmp_path, _envbytes())
    for f in (tmp_path / "archivist" / "nightly").rglob("release.json"):
        f.unlink()
    out = feed.check(m, env={feed.ENV: url}, pins=_keys(), tag_commit=lambda r, t: NEW)
    assert not out["ok"] and "is not there" in out["error"] and "no feed" not in out["error"]


def test_a_missing_pin_files_reason_survives_a_long_path(tmp_path):
    """Errors are cut to 300 characters: the reason comes first, so a long path never cuts it off."""
    m = _m(tmp_path)
    deep = tmp_path / ("x" * 60) / ("y" * 60) / ("z" * 60) / ("w" * 60)
    deep.mkdir(parents=True)
    url = _published(deep, _envbytes())
    for f in (deep / "archivist" / "nightly").rglob("release.json"):
        f.unlink()
    out = feed.check(m, env={feed.ENV: url}, pins=_keys(), tag_commit=lambda r, t: NEW)
    assert out["error"].startswith("the record's release.json is not there") and len(url) > 300

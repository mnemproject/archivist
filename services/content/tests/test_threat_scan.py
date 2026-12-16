"""The threat scan record (mnemdrive security S1): the verdict is derived, the disposition follows from it,
and a held file moves only to released or discarded."""
from __future__ import annotations

import pytest

from content import threat_scan as ts
from content.schema import YObjValidationError, validate_yobj_strict

NOW = 1_790_000_000
BOOK = "9688e3d0-1662-5fff-806c-81d5162c1fbb"
SHA = "a" * 64
ENGINE = {"name": "clamav", "version": "1.4.1", "db_version": "27470", "db_time": "2026-11-26T04:00:00Z",
          "heuristics": ["macros", "pdf-js", "encrypted"]}
CUSTODIAN = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
EICAR = {"name": "Win.Test.EICAR_HDB-1", "kind": "signature"}
MACRO = {"name": "Heuristics.OLE2.ContainsMacros", "kind": "heuristic"}


def _scan(**kw):
    args = dict(book_uuid=BOOK, path="/clips/a.mp4", sha256=SHA, size=1000, engine=ENGINE,
                coverage={"whole": True, "scanned_bytes": 1000}, verdict=ts.CLEAN, now=NOW, kuri="blake3:abcd1234")
    args.update(kw)
    return ts.build_threat_scan(**args)


def _held(**kw):
    args = dict(verdict=ts.INFECTED, findings=[EICAR], kuri=None)
    args.update(kw)
    return _scan(**args)


# ---- the rule ----

@pytest.mark.parametrize("findings,whole,want", [
    ([], True, ts.CLEAN),
    ([], False, ts.PARTIAL),
    ([MACRO], True, ts.SUSPICIOUS),
    ([{"name": "ffprobe: moov atom missing", "kind": "structural"}], False, ts.SUSPICIOUS),
    ([MACRO, EICAR], True, ts.INFECTED),
    ([EICAR], False, ts.INFECTED),
])
def test_A_VERDICT_IS_DERIVED_FROM_FINDINGS_AND_COVERAGE(findings, whole, want):
    assert ts.classify(findings, whole=whole) == want


@pytest.mark.parametrize("verdict,disposition", [
    (ts.CLEAN, ts.ADMITTED), (ts.PARTIAL, ts.ADMITTED),
    (ts.SUSPICIOUS, ts.HELD), (ts.INFECTED, ts.HELD), (ts.ERROR, ts.HELD),
])
def test_B_POLICY_HOLDS_EVERYTHING_BUT_CLEAN_AND_PARTIAL(verdict, disposition):
    assert ts.disposition_for(verdict) == disposition
    assert ts.admits(verdict) is (disposition == ts.ADMITTED)


def test_C_UNKNOWN_VERDICT_IS_REFUSED():
    with pytest.raises(ts.ScanError):
        ts.disposition_for("probably-fine")


# ---- the record ----

def test_D_CLEAN_RECORD_VALIDATES_AND_NAMES_ITS_KURI():
    rec = _scan()
    validate_yobj_strict(rec, load=ts.resolver())
    assert (rec["verdict"], rec["disposition"], rec["kuri"]) == (ts.CLEAN, ts.ADMITTED, "blake3:abcd1234")
    assert rec["scanned_at"] == "2026-09-21T14:13:20Z"


def test_E_A_RESCAN_IS_A_NEW_VERSION_OF_THE_SAME_RECORD():
    a = _scan()
    b = _scan(trigger=ts.RESCAN, now=NOW + 86400, in_book=True)
    assert a["uuid"] == b["uuid"]
    assert _scan(path="/clips/b.mp4")["uuid"] != a["uuid"]
    assert _scan(book_uuid="00000000-0000-5000-8000-000000000000")["uuid"] != a["uuid"]


def test_F_A_VERDICT_THAT_DISAGREES_WITH_THE_RULE_IS_REFUSED():
    with pytest.raises(ts.ScanError, match="come to 'infected'"):
        _scan(findings=[EICAR])                          # says clean, found a signature
    with pytest.raises(ts.ScanError, match="come to 'partial'"):
        _scan(coverage={"whole": False, "scanned_bytes": 100, "slices": [[0, 100]]})


def test_G_PARTIAL_RECORDS_ITS_SLICES():
    rec = _scan(size=10_000, verdict=ts.PARTIAL,
                coverage={"whole": False, "scanned_bytes": 200, "slices": [[0, 100], [9_900, 10_000]],
                          "structural": "ffprobe: ok"})
    assert rec["disposition"] == ts.ADMITTED
    assert rec["coverage"]["slices"] == [[0, 100], [9_900, 10_000]]


@pytest.mark.parametrize("coverage", [
    {"whole": True, "scanned_bytes": 999},                                   # whole but short
    {"whole": False, "scanned_bytes": 200, "slices": [[0, 100]]},            # slices don't add up
    {"whole": False, "scanned_bytes": 200, "slices": [[100, 200], [0, 100]]},  # out of order
    {"whole": False, "scanned_bytes": 200, "slices": [[0, 100], [950, 1050]]},  # past the end
    {"whole": True, "scanned_bytes": 1000, "slices": [[0, 1000]]},           # whole has no slices
    {"whole": "yes", "scanned_bytes": 1000},
    {"whole": True, "scanned_bytes": 1000, "extra": 1},
])
def test_H_COVERAGE_MUST_BE_CONSISTENT(coverage):
    with pytest.raises(ts.ScanError):
        _scan(coverage=coverage, verdict=ts.CLEAN if coverage.get("whole") is True else ts.PARTIAL)


def test_I_ADMITTED_NEEDS_A_KURI_AND_HELD_HAS_NONE():
    with pytest.raises(ts.ScanError, match="names its kuri"):
        _scan(kuri=None)
    with pytest.raises(ts.ScanError, match="no kuri"):
        _held(kuri="blake3:abcd1234")
    assert "kuri" not in _held()


def test_J_ERROR_SAYS_WHAT_STOPPED_IT_AND_IS_HELD():
    with pytest.raises(ts.ScanError, match="detail"):
        _scan(verdict=ts.ERROR, kuri=None, coverage={"whole": False, "scanned_bytes": 0})
    rec = _scan(verdict=ts.ERROR, kuri=None, coverage={"whole": False, "scanned_bytes": 0},
                detail="signatures are 4 days old\n")
    assert (rec["disposition"], rec["detail"]) == (ts.HELD, "signatures are 4 days old")


@pytest.mark.parametrize("bad", [
    dict(sha256="A" * 64), dict(sha256="a" * 63), dict(size=-1), dict(size=True),
    dict(trigger="cron"), dict(path="clips/a.mp4"), dict(path="/clips/../a.mp4"), dict(path="/clips/"),
    dict(path="/.scans/clips/a.mp4"), dict(engine={"name": "clamav"}),
    dict(engine={**ENGINE, "db_time": "yesterday"}), dict(findings=[{"name": "x", "kind": "vibes"}]),
    dict(findings=[{"name": "x\ny", "kind": "heuristic"}], verdict=ts.SUSPICIOUS, kuri=None),
    dict(kuri="has spaces in it"),
])
def test_K_MALFORMED_INPUT_IS_REFUSED(bad):
    with pytest.raises(ts.ScanError):
        _scan(**bad)


def test_L_A_STRAY_TOP_LEVEL_FIELD_IS_REFUSED_BY_THE_SCHEMA():
    rec = dict(_scan(), signature_names_for_uploader=["x"])
    with pytest.raises(YObjValidationError):
        validate_yobj_strict(rec, load=ts.resolver())


# ---- paths ----

def test_M_SCAN_PATH_SITS_UNDER_DOT_SCANS():
    assert ts.scan_path("/yhcdrl/2026/11/25/minting-videos/C0001.MP4") == \
        "/.scans/yhcdrl/2026/11/25/minting-videos/C0001.MP4.yobj"
    assert ts.scan_path("//a//b.pdf") == "/.scans/a/b.pdf.yobj"


# ---- the custodian's decisions ----

def test_N_RELEASE_KEEPS_THE_VERDICT_AND_NAMES_WHO_DECIDED():
    rec = ts.release(_held(), now=NOW + 60, decided_by=CUSTODIAN, kuri="blake3:feed5678", sha256=SHA)
    assert (rec["verdict"], rec["disposition"], rec["kuri"], rec["decided_by"]) == \
        (ts.INFECTED, ts.RELEASED, "blake3:feed5678", CUSTODIAN)
    validate_yobj_strict(rec, load=ts.resolver())


def test_O_DISCARD_KEEPS_THE_EVIDENCE_WITHOUT_A_KURI():
    rec = ts.discard(_held(findings=[MACRO], verdict=ts.SUSPICIOUS), now=NOW + 60, decided_by=CUSTODIAN)
    assert (rec["disposition"], "kuri" in rec, rec["findings"]) == (ts.DISCARDED, False, [MACRO])


def test_P_ONLY_A_HELD_FILE_CAN_BE_DECIDED():
    for rec in (_scan(), ts.discard(_held(), now=NOW, decided_by=CUSTODIAN)):
        with pytest.raises(ts.ScanError, match="only a held file"):
            ts.release(rec, now=NOW, decided_by=CUSTODIAN, kuri="blake3:feed5678", sha256=SHA)
        with pytest.raises(ts.ScanError, match="only a held file"):
            ts.discard(rec, now=NOW, decided_by=CUSTODIAN)
    with pytest.raises(ts.ScanError, match="chain address"):
        ts.discard(_held(), now=NOW, decided_by="keeper@example.org")
    with pytest.raises(ts.ScanError):
        ts.release({"ytype": "/ytypes/drive_link/"}, now=NOW, decided_by=CUSTODIAN, kuri="blake3:feed5678",
                   sha256=SHA)


# ---- what the uploader learns ----

def test_Q_UPLOADER_LEARNS_HELD_OR_NOTHING_NEVER_THE_SIGNATURE():
    assert ts.uploader_message(_scan()) is None
    assert ts.uploader_message(ts.PARTIAL) is None
    msg = ts.uploader_message(_held())
    assert msg == ts.HELD_MESSAGE and "EICAR" not in msg and "clamav" not in msg.lower()


def test_R_SHA256_IS_REQUIRED_IN_THE_BOOK_AND_OPTIONAL_WHILE_HELD():
    with pytest.raises(ts.ScanError, match="sha256"):
        _scan(sha256=None)
    held = _held(sha256=None, size=10_000, coverage={"whole": False, "scanned_bytes": 200,
                                                     "slices": [[0, 100], [9_900, 10_000]]})
    assert "sha256" not in held
    validate_yobj_strict(held, load=ts.resolver())
    with pytest.raises(ts.ScanError, match="sha256"):
        ts.release(held, now=NOW, decided_by=CUSTODIAN, kuri="blake3:feed5678", sha256="nope")
    assert ts.release(held, now=NOW, decided_by=CUSTODIAN, kuri="blake3:feed5678", sha256=SHA)["sha256"] == SHA
    with pytest.raises(ts.ScanError, match="the one that was scanned"):
        ts.release(_held(), now=NOW, decided_by=CUSTODIAN, kuri="blake3:feed5678", sha256="b" * 64)


def test_S_HELD_OBJECT_ONLY_ON_A_HELD_RECORD():
    assert _held(held_object="held/jti/abc")["held_object"] == "held/jti/abc"
    with pytest.raises(ts.ScanError, match="held_object"):
        _scan(held_object="held/jti/abc")                       # an admitted file has no quarantined draft
    with pytest.raises(ts.ScanError, match="held_object"):
        _held(held_object="has spaces")


# ---- later scans of a file in the book (S6) ----

def test_T_A_LATER_FINDING_FLAGS_THE_FILE_AND_LEAVES_IT_IN_PLACE():
    first = _scan()
    later = ts.rescanned(first, engine={**ENGINE, "db_version": "27471"}, coverage=first["coverage"],
                         verdict=ts.INFECTED, findings=[EICAR], now=NOW + 86400)
    assert (later["disposition"], later["kuri"], later["sha256"], later["trigger"]) == \
        (ts.FLAGGED, first["kuri"], first["sha256"], ts.RESCAN)
    assert later["uuid"] == first["uuid"] and later["engine"]["db_version"] == "27471"
    validate_yobj_strict(later, load=ts.resolver())
    again = ts.rescanned(later, engine=ENGINE, coverage=first["coverage"], verdict=ts.CLEAN, now=NOW + 2 * 86400,
                         trigger=ts.MANUAL)
    assert again["disposition"] == ts.ADMITTED and again["trigger"] == ts.MANUAL     # a signature withdrawn


@pytest.mark.parametrize("disposition", [ts.HELD, ts.RELEASED, ts.DISCARDED])
def test_U_ONLY_ADMITTED_OR_FLAGGED_FILES_ARE_SCANNED_AGAIN(disposition):
    rec = dict(_scan(), disposition=disposition)
    with pytest.raises(ts.ScanError, match="only a file admitted or flagged"):
        ts.rescanned(rec, engine=ENGINE, coverage=rec["coverage"], verdict=ts.CLEAN, now=NOW)


def test_V_A_LATER_SCAN_THAT_COULD_NOT_RUN_IS_NOT_A_RECORD_AND_TRIGGERS_ARE_KEPT_APART():
    first = _scan()
    with pytest.raises(ts.ScanError, match="not recorded"):
        ts.rescanned(first, engine=ENGINE, coverage={"whole": False, "scanned_bytes": 0}, verdict=ts.ERROR,
                     now=NOW)
    with pytest.raises(ts.ScanError, match="rescan or a manual scan"):
        _scan(in_book=True)                                   # an upload is not a later scan
    with pytest.raises(ts.ScanError, match="in_book=True"):
        _scan(trigger=ts.RESCAN)                              # a later scan says it is one

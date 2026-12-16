"""`service_install` (auto-update plan S3): one record per (deployment, service), filed only from what the running
service confirmed, superseding on re-file, all of one update in one anchor."""
import pytest

from _invkit import ChainedMnembook, make_book

from physical.service_install import (SERVICE_INSTALL_LOCAL_TYPE, build_service_install, install_uuid,
                                      latest_by_service)

NOW, LATER = "2026-12-11T10:00:00+00:00", "2026-12-11T11:00:00+00:00"
CORE = {"version": "0.17.1", "sha256": "ab" * 32}


def _rec(service="index", version="0.5.0", commit="c" * 40, at=NOW, **kw):
    return build_service_install(deployment="home", service=service, where="local", source="archivist",
                                 version=version, commit=commit, confirmed_by="version_probe", confirmed_at=at,
                                 by="arann upgrade", mnem_core=CORE, **kw)


def test_a_record_says_only_what_a_probe_saw():
    r = _rec(previous_version="0.4.0")
    assert r["uuid"] == install_uuid("home", "index") != install_uuid("home", "intake")
    assert r["mnem_core"] == CORE and r["previous_version"] == "0.4.0"
    good = dict(deployment="home", service="index", where="local", source="archivist", version="0.5.0",
                commit="c" * 40, confirmed_by="version_probe", confirmed_at=NOW, by="arann upgrade")
    assert build_service_install(**good)["version"] == "0.5.0"
    for bad in ({"version": "unknown"}, {"version": ""}, {"commit": ""}, {"confirmed_by": "intended"},
                {"where": "moon"}, {"service": "Index"}, {"deployment": "a b"}, {"by": ""}, {"source": ""}):
        with pytest.raises(ValueError):
            build_service_install(**{**good, **bad})
    with pytest.raises(ValueError):
        build_service_install(deployment="home", service="index", where="local", source="archivist",
                              version="1", commit="c", confirmed_by="version_probe", confirmed_at=NOW, by="x",
                              mnem_core={"version": "0.17.1", "sha256": "not-hex"})


def test_every_property_is_in_the_type():
    props = set(SERVICE_INSTALL_LOCAL_TYPE["schema"]["properties"])
    r = _rec(previous_version="0.4.0")
    own = set(r) - {"ytype", "ytype_label", "name", "label", "description", "uuid", "graph"}
    assert own <= props and set(SERVICE_INSTALL_LOCAL_TYPE["schema"]["required"]) <= own


def test_filing_supersedes_per_service_and_lists_latest(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.ensure_service_install_type(signer="c", committed_at=NOW)
    inv.file_service_install(_rec(), signer="c", committed_at=NOW)
    inv.file_service_install(_rec("intake"), signer="c", committed_at=NOW)
    inv.file_service_install(_rec(version="0.6.0", commit="d" * 40, at=LATER, previous_version="0.5.0"),
                             signer="c", committed_at=LATER)
    rows = inv.list_service_install()
    assert len(rows) == 2
    latest = latest_by_service(rows, "home")
    assert latest["index"]["version"] == "0.6.0" and latest["index"]["previous_version"] == "0.5.0"
    assert latest["intake"]["version"] == "0.5.0"
    assert latest_by_service(rows, "other") == {}


def test_ensure_type_is_a_no_op_once_current(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    assert inv.ensure_service_install_type(signer="c", committed_at=NOW)
    assert inv.ensure_service_install_type(signer="c", committed_at=NOW) is None

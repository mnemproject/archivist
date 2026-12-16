"""`file_service_installs` / `list_service_installs` (auto-update plan S3): the records are rebuilt from their fields,
every record of one call lands in ONE anchor, and a bad record files nothing."""
from custodian_toolbox import registry
from custodian_toolbox.tools import service_installs as si

NOW = "2026-12-11T10:00:00+00:00"


class Inv:
    def __init__(self):
        self.filed, self.anchors, self.ensured = [], [], []

    def ensure_service_install_type(self, *, signer, committed_at, anchor=True):
        self.ensured.append(anchor)

    def file_service_install(self, yobj, *, signer, committed_at, anchor=True):
        assert anchor is False, "every record stages into the one anchor"
        self.filed.append(yobj)
        return f"kuri-{len(self.filed)}", f"service_install/{yobj['uuid']}.yobj"

    def anchor(self, *, signer, committed_at):
        self.anchors.append(committed_at)

    def list_service_install(self):
        return list(self.filed)


def _r(service="index", **kw):
    return {"deployment": "home", "service": service, "where": "local", "source": "archivist", "version": "0.5.0",
            "commit": "c" * 40, "confirmed_by": "version_probe", "confirmed_at": NOW, "by": "arann upgrade", **kw}


def test_registered_and_local():
    assert {"file_service_installs", "list_service_installs"} <= set(registry.TOOLS)


def test_one_call_one_anchor():
    inv = Inv()
    out = si.file_service_installs(inventory=inv, signer="s", records=[_r(), _r("intake")], committed_at=NOW)
    assert out["status"] == "done" and [f["service"] for f in out["filed"]] == ["index", "intake"]
    assert inv.ensured == [False] and inv.anchors == [NOW] and len(inv.filed) == 2


def test_a_bad_record_files_nothing():
    for records, why in (([], "no records"), ([_r(version="unknown")], "version"), ([_r(secret="x")], "unknown"),
                         ([_r(), _r()], "twice"), (["x"], "not an object"), ([_r()] * 65, "more than")):
        inv = Inv()
        out = si.file_service_installs(inventory=inv, signer="s", records=records)
        assert out["status"] == "refused" and why in out["reason"], (why, out)
        assert inv.filed == [] and inv.anchors == []


def test_list_latest_for_one_deployment():
    inv = Inv()
    si.file_service_installs(inventory=inv, signer="s", records=[_r(), _r("intake")], committed_at=NOW)
    later = "2026-12-11T11:00:00+00:00"
    si.file_service_installs(inventory=inv, signer="s", records=[_r(version="0.6.0", confirmed_at=later)])
    rows = si.list_service_installs(inventory=inv, deployment="home")["records"]
    assert [(r["service"], r["version"]) for r in rows] == [("index", "0.6.0"), ("intake", "0.5.0")]
    assert len(si.list_service_installs(inventory=inv)["records"]) == 3

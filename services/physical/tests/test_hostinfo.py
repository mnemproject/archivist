"""Device auto-fill from the running host — so the operator panel can answer "what is where" without the
operator hand-typing machine details. host_facts() yields schema-valid build_device kwargs."""
from content.device import build_device
from content.schema import validate_yobj

from physical.hostinfo import host_facts


def test_host_facts_has_hostname_and_os():
    f = host_facts()
    assert f["device_kind"] == "compute_host"
    assert f.get("hostname") and f.get("os")               # at minimum, this machine's name + OS


def test_build_device_from_host_facts_is_schema_valid():
    d = build_device(**host_facts(), name="this-box", within="home")
    validate_yobj(d)                                       # auto-filled device is a valid /ytypes/device/
    assert d["ytype"] == "/ytypes/device/" and d.get("hostname")
    assert any(e["predicate"] == "spatial:within" for e in d["graph"])   # placed in a location

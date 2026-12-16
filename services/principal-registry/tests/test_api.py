from fastapi.testclient import TestClient

from principal_registry.api import create_app
from principal_registry.registry import PrincipalRegistry


def client():
    return TestClient(create_app(PrincipalRegistry()))


def register_p1(c):
    return c.post("/principals", json={"principal_id": "P1", "keys": [
        {"address": "5ctl", "role": "control"},
        {"address": "5op", "role": "operational"},
    ]})


def test_register_then_lookup_and_control_keys():
    c = client()
    assert register_p1(c).status_code == 200
    assert c.get("/addresses/5ctl").json()["principal_id"] == "P1"
    assert c.get("/addresses/5ctl").json()["role"] == "control"
    assert c.get("/principals/P1/control-keys").json()["control_keys"] == ["5ctl"]


def test_unknown_address_404():
    c = client()
    assert c.get("/addresses/5nope").status_code == 404


def test_uniqueness_conflict_409():
    c = client()
    register_p1(c)
    r = c.post("/principals", json={"principal_id": "P2", "keys": [{"address": "5ctl", "role": "control"}]})
    assert r.status_code == 409


def test_authorizes_endpoint():
    c = client()
    c.post("/principals", json={"principal_id": "Pdave", "keys": [
        {"address": "5Dave", "role": "operational"},
        {"address": "5DaveCtl", "role": "control"},
    ]})
    assert c.get("/authorizes", params={"control_key": "5DaveCtl", "target": "5Dave"}).json()["authorized"] is True
    assert c.get("/authorizes", params={"control_key": "5Dave", "target": "5Dave"}).json()["authorized"] is False


def test_add_key():
    c = client()
    register_p1(c)
    assert c.post("/principals/P1/keys", json={"address": "5ctl2", "role": "control"}).status_code == 200
    assert c.get("/principals/P1/control-keys").json()["control_keys"] == ["5ctl", "5ctl2"]


def test_add_key_conflict_409():
    c = client()
    register_p1(c)
    assert c.post("/principals/P1/keys", json={"address": "5op", "role": "control"}).status_code == 409


def test_revoke_frees_address():
    c = client()
    register_p1(c)
    assert c.post("/principals/P1/revoke").json()["revoked"] is True
    assert c.get("/addresses/5ctl").status_code == 404


def test_invalid_role_422():
    c = client()
    r = c.post("/principals", json={"principal_id": "P1", "keys": [{"address": "5x", "role": "wizard"}]})
    assert r.status_code == 422


def test_healthz():
    assert client().get("/healthz").json()["status"] == "ok"

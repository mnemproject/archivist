"""B1d: the autoapprover's grant_read / grant_write (a standing rule, no human) seats an AGENT the directory lists
only where its person and every agent it reports to already are — when the directory is configured
(`AUTOAPPROVER_PLACEMENT_DEPLOYMENT`, as A3 placement). Configured but unreadable routes; unset is as before."""
import hashlib
import json

from _binding_fakes import BOUND_TO_REQUESTER
from autoapprover.execute import ExecStatus, Executor
from autoapprover.state import InMemoryStateBook
from custodian_toolbox import ToolContext
from custodian_toolbox.tools import machines
from physical.requests import build_request
from test_delivery import _Deliverer, _Granter, _RequestBook, _Submitter

CA = "2026-12-07T10:00:00Z"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def addr(n: int) -> str:
    """A real ss58 address (prefix 42, valid checksum) — the seat check refuses any other spelling."""
    body = bytes([42]) + hashlib.sha256(f"b1d-aa-{n}".encode()).digest()
    raw = body + hashlib.blake2b(b"SS58PRE" + body, digest_size=64).digest()[:2]
    v, out = int.from_bytes(raw, "big"), ""
    while v:
        v, r = divmod(v, 58)
        out = _B58[r] + out
    return out


PERSON, AGENT, MACHINE = addr(1), addr(2), addr(3)
ENV = {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": json.dumps({"directory_databook": {"uuid": "bk-dir", "channel": 9}})}


class _Chain:
    def __init__(self, actants=(), listeners=()):
        self.actants, self.listeners = list(actants), list(listeners)

    def channel_for_book(self, book):
        return 77

    def channel_actants(self, ch):
        return list(self.actants)

    def is_listener(self, ch, a):
        return a in self.listeners


class _Dir:
    RECS = ({"ytype": "/ytypes/machine/", "person": PERSON, "machine": "m", "status": "active",
             "addresses": [{"address": MACHINE, "status": "active", "added_at": CA}]},
            {"ytype": "/ytypes/agent_identity/", "person": PERSON, "machine": "m", "agent": "a", "address": AGENT,
             "responsible": PERSON, "status": "active"})

    def list_records(self, folder, *, where=None):
        if folder != "actants":           # the records live in ONE family; the reader walks both (PR A)
            return []
        return [dict(r) for r in self.RECS if where is None or where(r)]

    def has_path(self, p):
        return False


def executor(chain, env, monkeypatch):
    monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: _Dir())
    granter = _Granter()
    _cid, bk = granter.create_book("5Custodian")
    granter.created[bk] = 77                                        # the channel the chain maps it to
    stack = type("S", (), {"mnembook": chain})()
    ex = Executor(bind_requester=BOUND_TO_REQUESTER, submitter=_Submitter(), granter=granter,
                  state=InMemoryStateBook(), configurator_addr="5Custodian", deliverer=_Deliverer(ok=True),
                  toolbox_ctx=ToolContext(stack=stack, signer=object()), placement_env=env,
                  request_book=_RequestBook())
    return ex, bk


def test_a_standing_rule_never_seats_an_agent_above_its_person(monkeypatch):
    ex, bk = executor(_Chain(listeners=[MACHINE]), ENV, monkeypatch)
    r = ex.execute(build_request("grant_write", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "holds no writer seat" in r.reason
    r = ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.DELIVERED


def test_M1_the_root_seat_never_counts_for_the_agent(monkeypatch):
    """M1 (O16): "its person sits there" is an ACTIVE machine address of the person, never the root."""
    ex, bk = executor(_Chain(actants=[PERSON], listeners=[PERSON]), ENV, monkeypatch)
    r = ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "holds no reader seat" in r.reason


def test_a_person_is_seated_as_before(monkeypatch):
    ex, bk = executor(_Chain(), ENV, monkeypatch)
    assert ex.execute(build_request("grant_write", bk, PERSON, created_at=CA), at=CA).status is ExecStatus.DELIVERED


def test_unset_is_as_before_and_malformed_routes(monkeypatch):
    ex, bk = executor(_Chain(), None, monkeypatch)
    assert ex.execute(build_request("grant_write", bk, AGENT, created_at=CA), at=CA).status is ExecStatus.DELIVERED
    ex, bk = executor(_Chain(), {"AUTOAPPROVER_PLACEMENT_DEPLOYMENT": "{not json"}, monkeypatch)
    assert ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA).status is ExecStatus.ROUTE


# ---- review fixes (#1228) -----------------------------------------------------------------------------------------

def test_R2_arann_shaped_env_reads_the_directory_file_for_the_seat_only(monkeypatch, tmp_path):
    from autoapprover.execute import placement_deployment, seat_deployment
    f = tmp_path / "directory.json"
    env = {"AUTOAPPROVER_SEAT_DIRECTORY_FILE": str(f)}
    assert seat_deployment(env) is None                             # no directory made yet
    ex, bk = executor(_Chain(), env, monkeypatch)
    assert ex.execute(build_request("grant_write", bk, AGENT, created_at=CA), at=CA).status is ExecStatus.DELIVERED
    f.write_text(json.dumps({"uuid": "bk-dir", "channel": 9}))
    assert placement_deployment(env) is None                        # A3 placement is not switched on by it
    ex, bk = executor(_Chain(listeners=[MACHINE]), env, monkeypatch)
    r = ex.execute(build_request("grant_write", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "holds no writer seat" in r.reason
    f.write_text("{not json")
    assert ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA).status is ExecStatus.ROUTE
    f.write_text(json.dumps({"uuid": "bk-dir"}))                    # valid JSON, no channel
    r = ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "must name" in r.reason


def test_R2_arann_launches_its_processor_with_the_directory_file():
    import pathlib
    y = (pathlib.Path(__file__).resolve().parents[2] / "arann" / "arann" / "local.yaml").read_text()
    assert 'AUTOAPPROVER_SEAT_DIRECTORY_FILE: "{data}/toolbox/directory.json"' in y
    assert 'TOOLBOX_STATE_DIR: "{data}/toolbox"' in y               # where Admissions writes directory.json


def test_R4_the_check_reads_the_channel_the_seat_lands_on(monkeypatch):
    ex, bk = executor(_Chain(actants=[PERSON], listeners=[PERSON, MACHINE]), ENV, monkeypatch)
    ex._granter._channel_for = lambda ref: 78                       # the granter's map disagrees with the chain (77)
    r = ex.execute(build_request("grant_read", bk, PERSON, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "is not the one the chain maps it to" in r.reason
    ex._granter._channel_for = lambda ref: 77
    assert ex.execute(build_request("grant_read", bk, AGENT, created_at=CA), at=CA).status is ExecStatus.DELIVERED


# ---- review 2 fixes (#1228) ---------------------------------------------------------------------------------------

def test_R2A_a_padded_requester_is_refused_not_read_as_a_person(monkeypatch):
    """The chain's encoder strips trailing whitespace (the agent's own account); the directory would not list it."""
    for pad in (" ", "\n", "\t", "\r\n"):
        ex, bk = executor(_Chain(), ENV, monkeypatch)
        r = ex.execute(build_request("grant_write", bk, AGENT + pad, created_at=CA), at=CA)
        assert r.status is ExecStatus.ROUTE and "not spelled as an address" in r.reason, (pad, r.reason)


def test_R2D_a_hosted_tenant_turns_the_seat_check_on_without_placement(monkeypatch):
    from autoapprover.execute import placement_deployment, seat_deployment
    env = {"AUTOAPPROVER_SEAT_DEPLOYMENT": json.dumps({"directory_databook": {"uuid": "bk-dir", "channel": 9}})}
    assert placement_deployment(env) is None and seat_deployment(env)["directory_databook"]["uuid"] == "bk-dir"
    ex, bk = executor(_Chain(listeners=[MACHINE]), env, monkeypatch)
    r = ex.execute(build_request("grant_write", bk, AGENT, created_at=CA), at=CA)
    assert r.status is ExecStatus.ROUTE and "holds no writer seat" in r.reason
    ex, bk = executor(_Chain(), {"AUTOAPPROVER_SEAT_DEPLOYMENT": "{nope"}, monkeypatch)
    assert ex.execute(build_request("grant_read", bk, PERSON, created_at=CA), at=CA).status is ExecStatus.ROUTE


def test_R2F_only_a_missing_file_is_no_directory(monkeypatch, tmp_path):
    import errno
    import os
    from autoapprover.execute import seat_deployment
    f = tmp_path / "directory.json"
    env = {"AUTOAPPROVER_SEAT_DIRECTORY_FILE": str(f)}
    assert seat_deployment(env) is None
    real = os.stat

    def denied(p, *a, **k):
        if str(p) == str(f):
            raise PermissionError(errno.EACCES, "denied")
        return real(p, *a, **k)
    monkeypatch.setattr(os, "stat", denied)
    try:
        seat_deployment(env)
        raise AssertionError("an unreadable directory file must not read as no directory")
    except ValueError as exc:
        assert "could not be read" in str(exc)


def test_R2B_a_directory_made_after_boot_is_read_from_the_keyring_file(monkeypatch, tmp_path):
    """The processor's keyring was loaded before `setup_directory` minted the directory's key: on a miss the check
    takes that one key from the keyring file, so a person's grant goes through without a restart."""
    import os
    from content.keyring import KeyRing
    kr = tmp_path / "home-processor-keyring.json"
    KeyRing(keys={"bk-other": os.urandom(32)}).save(str(kr))
    booted = KeyRing.load(str(kr))                                  # the processor boots
    later = KeyRing.load(str(kr)); later.set("bk-dir", os.urandom(32)); later.save(str(kr), merge=True)
    opened = []

    def directory_book(stack, deployment, **_k):
        opened.append(stack.keyring.key_for("bk-dir"))             # raises KeyError without the fix
        return _Dir()
    ex, bk = executor(_Chain(actants=[PERSON], listeners=[PERSON]), ENV, monkeypatch)
    monkeypatch.setattr(machines, "directory_book", directory_book)
    ex._toolbox_ctx.stack.keyring = booted
    ex._keyring_path = str(kr)
    assert ex.execute(build_request("grant_read", bk, PERSON, created_at=CA), at=CA).status is ExecStatus.DELIVERED
    assert opened and booted.has("bk-dir")

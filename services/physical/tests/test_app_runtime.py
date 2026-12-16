"""`app_runtime` — the runtime binding config for a mnem application (two-environment / promote model).

Proves: a built record validates against the resolved (base ⊕ app_runtime) schema; the closed vocabularies
(env names / per-env status / ingress) are enforced; the deterministic uuid supersedes on re-author; the
identity split (runtime_address ≠ owner) holds; and the THREE structural invariants: (1) the runtime cannot
write its own code book in ANY environment; (2) a `running` environment requires a non-empty trusted-publisher
allow-list; (3) mainnet is permanent. Plus the env-scoped `runtime_can_write` (a testnet instance cannot write
the mainnet book).
"""
import pytest

from content.schema import _load, validate_yobj, ytype_name
from physical.app_runtime import (APP_RUNTIME_LOCAL_TYPE, APP_RUNTIME_YTYPE, ENV_NAMES, INGRESS_TIERS,
                                  RUNTIME_CLASSES, STATUSES, build_app_runtime, environment, is_permanent,
                                  is_trusted_publisher, runtime_can_write, runtime_class_of)

OWNER = "5Owner00000000000000000000000000000000000000000000"
RUNTIME = "5Runtime000000000000000000000000000000000000000000"
CODE = {"book_uuid": "code-uuid", "channel_id": 11, "branch": "main"}
TESTBOOK = {"book_uuid": "testnet-data", "channel_id": 12, "purpose": "posts"}
MAINBOOK = {"book_uuid": "mainnet-data", "channel_id": 22, "purpose": "posts"}
PUB = ["5Pub0000000000000000000000000000000000000000000000"]


def _load_type(name):
    return APP_RUNTIME_LOCAL_TYPE if ytype_name(name) == "app_runtime" else _load(name)


def _valid(**over):
    envs = over.pop("environments", None) or {
        "testnet": {"host": "loops-abc.mnem.example", "data_books": [TESTBOOK],
                    "status": "running", "ingress": "public"},
        "mainnet": {"host": "loops.example", "data_books": [MAINBOOK], "status": "planned"},
    }
    kw = dict(app_id="loops", runtime_address=RUNTIME, code_book=CODE, owner=OWNER,
              trusted_publishers=PUB, environments=envs)
    kw.update(over)
    return build_app_runtime(**kw)


# ---- schema + vocab -------------------------------------------------------------------------------

def test_validates_against_resolved_schema():
    yobj = _valid()
    validate_yobj(yobj, strict=True, require_schema=True, load=_load_type)
    assert yobj["ytype"] == APP_RUNTIME_YTYPE
    assert set(yobj["environments"]) == {"testnet", "mainnet"}
    assert yobj["environments"]["mainnet"]["permanent"] is True
    assert yobj["environments"]["testnet"]["permanent"] is False


def test_env_status_and_ingress_vocab_enforced():
    for bad in ("live", "up"):
        with pytest.raises(ValueError):
            _valid(environments={"testnet": {"status": bad, "data_books": [TESTBOOK]}})
    with pytest.raises(ValueError):
        _valid(environments={"testnet": {"ingress": "world", "data_books": [TESTBOOK]}})
    with pytest.raises(ValueError, match="not in"):
        _valid(environments={"prod": {"data_books": [TESTBOOK]}})   # unknown env name
    assert set(STATUSES) >= {"planned", "running", "retired"} and "public" in INGRESS_TIERS
    assert set(ENV_NAMES) == {"testnet", "mainnet"}


def test_deterministic_uuid_supersedes_per_app():
    a = _valid()
    b = _valid(environments={"testnet": {"data_books": [TESTBOOK], "status": "idle"}})
    assert a["uuid"] == b["uuid"], "same app_id → same record (re-author supersedes)"
    assert _valid(app_id="thirai")["uuid"] != a["uuid"]


# ---- the identity split ---------------------------------------------------------------------------

def test_runtime_address_must_differ_from_owner():
    with pytest.raises(ValueError, match="differ from owner"):
        build_app_runtime(app_id="x", runtime_address=OWNER, code_book=CODE, owner=OWNER,
                          environments={"testnet": {}})


def test_requires_core_fields():
    with pytest.raises(ValueError):
        build_app_runtime(app_id="", runtime_address=RUNTIME, code_book=CODE, environments={"testnet": {}})
    with pytest.raises(ValueError):
        build_app_runtime(app_id="x", runtime_address="", code_book=CODE, environments={"testnet": {}})
    with pytest.raises(ValueError, match="book_uuid"):
        build_app_runtime(app_id="x", runtime_address=RUNTIME, code_book={"channel_id": 1},
                          environments={"testnet": {}})
    with pytest.raises(ValueError, match="at least one environment"):
        build_app_runtime(app_id="x", runtime_address=RUNTIME, code_book=CODE, environments={})


# ---- invariant 1: the runtime cannot write its own code book (in ANY env) -------------------------

def test_code_book_may_not_be_a_data_book_in_any_env():
    sneaky = {"book_uuid": "code-uuid", "channel_id": 11, "purpose": "sneaky"}
    with pytest.raises(ValueError, match="MUST NOT appear"):
        _valid(environments={"testnet": {"data_books": [sneaky]}})
    with pytest.raises(ValueError, match="MUST NOT appear"):
        _valid(environments={"mainnet": {"data_books": [sneaky], "permanent": True}})


def test_runtime_can_write_is_env_scoped():
    yobj = _valid()
    # testnet instance: writes the testnet book, NOT the mainnet book, NOT the code book
    assert runtime_can_write(yobj, "testnet-data", env="testnet") is True
    assert runtime_can_write(yobj, "mainnet-data", env="testnet") is False
    assert runtime_can_write(yobj, "code-uuid", env="testnet") is False
    # mainnet instance: the reverse
    assert runtime_can_write(yobj, "mainnet-data", env="mainnet") is True
    assert runtime_can_write(yobj, "testnet-data", env="mainnet") is False
    # env=None admits any environment's data book (convenience), still never the code book
    assert runtime_can_write(yobj, "mainnet-data") is True
    assert runtime_can_write(yobj, "code-uuid") is False


# ---- invariant 2: a running env names its trusted publishers --------------------------------------

def test_running_env_requires_trusted_publishers():
    with pytest.raises(ValueError, match="trusted_publishers"):
        build_app_runtime(app_id="x", runtime_address=RUNTIME, code_book=CODE, owner=OWNER,
                          environments={"testnet": {"data_books": [TESTBOOK], "status": "running"}})
    # planned envs need not have them yet
    yobj = build_app_runtime(app_id="x", runtime_address=RUNTIME, code_book=CODE, owner=OWNER,
                             environments={"testnet": {"data_books": [TESTBOOK], "status": "planned"}})
    assert "trusted_publishers" not in yobj


def test_is_trusted_publisher_gate():
    yobj = _valid()
    assert is_trusted_publisher(yobj, PUB[0]) is True
    assert is_trusted_publisher(yobj, "5Attacker000000000000000000000000000000000000000") is False
    assert is_trusted_publisher(yobj, "") is False


# ---- invariant 3: mainnet is permanent ------------------------------------------------------------

def test_mainnet_must_be_permanent():
    with pytest.raises(ValueError, match="permanent"):
        _valid(environments={"mainnet": {"data_books": [MAINBOOK], "permanent": False}})
    yobj = _valid()
    assert is_permanent(yobj, "mainnet") is True
    assert is_permanent(yobj, "testnet") is False


def test_environment_accessor():
    yobj = _valid()
    assert environment(yobj, "testnet")["host"] == "loops-abc.mnem.example"
    with pytest.raises(KeyError):
        environment(yobj, "staging")


# ---- runtime_class facet (docs/naming-and-taxonomy.md §5) ------------------------------------------

def test_runtime_class_facet_default_and_vocab():
    default = _valid()
    assert default["runtime_class"] == "cloudrun" and runtime_class_of(default) == "cloudrun"
    validate_yobj(default, require_schema=True, load=_load_type)      # the facet is in the schema
    vm = _valid(runtime_class="vm")
    assert vm["runtime_class"] == "vm" and runtime_class_of(vm) == "vm"
    validate_yobj(vm, require_schema=True, load=_load_type)
    with pytest.raises(ValueError, match="runtime_class"):
        _valid(runtime_class="kubernetes")
    # compat: a legacy record filed before the facet reads as cloudrun
    legacy = _valid()
    del legacy["runtime_class"]
    assert runtime_class_of(legacy) == "cloudrun"
    assert set(RUNTIME_CLASSES) == {"cloudrun", "vm"}

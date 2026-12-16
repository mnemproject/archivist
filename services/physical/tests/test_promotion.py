"""Promotion (§7): testnet → mainnet fills the mainnet env on a PERMANENT host, enforcing data isolation +
the supply-chain gate. Setting the domain is the seal — no host, no promotion."""
import pytest

from physical.app_runtime import build_app_runtime, environment, is_permanent
from physical.promotion import promote_to_mainnet

RUNTIME = "5Runtime000000000000000000000000000000000000000000"
OWNER = "5Owner00000000000000000000000000000000000000000000"
PUB = "5Publisher00000000000000000000000000000000000000000"
CODE = {"book_uuid": "code-uuid", "channel_id": 11, "branch": "main"}
TESTNET_DATA = [{"book_uuid": "testnet-data", "channel_id": 12, "purpose": "posts"}]
MAINNET_DATA = [{"book_uuid": "mainnet-data", "channel_id": 22, "purpose": "posts"}]


def _testnet_only(*, trusted=(PUB,)):
    return build_app_runtime(
        "loops", RUNTIME, CODE, owner=OWNER, trusted_publishers=list(trusted),
        environments={"testnet": {"data_books": TESTNET_DATA, "status": "running", "ingress": "public",
                                  "host": "loops-testnet.example.net"}})


def test_promotion_fills_a_permanent_running_mainnet():
    promoted = promote_to_mainnet(_testnet_only(), host="loops.example.com", data_books=MAINNET_DATA)
    mn = environment(promoted, "mainnet")
    assert mn["host"] == "loops.example.com" and mn["status"] == "running"
    assert is_permanent(promoted, "mainnet")
    assert mn["data_books"][0]["book_uuid"] == "mainnet-data"


def test_promotion_preserves_testnet_unchanged():
    promoted = promote_to_mainnet(_testnet_only(), host="loops.example.com", data_books=MAINNET_DATA)
    tn = environment(promoted, "testnet")
    assert tn["host"] == "loops-testnet.example.net" and tn["status"] == "running"
    assert tn["data_books"][0]["book_uuid"] == "testnet-data"


def test_no_host_is_refused():
    with pytest.raises(ValueError, match="host"):
        promote_to_mainnet(_testnet_only(), host="", data_books=MAINNET_DATA)


def test_promotion_without_trusted_publishers_refused():
    with pytest.raises(ValueError, match="trusted_publishers"):
        # a testnet with no publishers can't be 'running' at build; author it planned, then attempt promote
        cfg = build_app_runtime("loops", RUNTIME, CODE, owner=OWNER,
                                environments={"testnet": {"data_books": TESTNET_DATA, "status": "planned"}})
        promote_to_mainnet(cfg, host="loops.example.com", data_books=MAINNET_DATA)


def test_mainnet_cannot_reuse_a_testnet_data_book():
    with pytest.raises(ValueError, match="isolation"):
        promote_to_mainnet(_testnet_only(), host="loops.example.com", data_books=TESTNET_DATA)


def test_mainnet_cannot_write_the_code_book():
    # invariant 1 re-checked through build_app_runtime on the promoted config
    with pytest.raises(ValueError, match="code_book"):
        promote_to_mainnet(_testnet_only(), host="loops.example.com",
                           data_books=[{"book_uuid": "code-uuid", "channel_id": 11}])


def test_empty_data_books_refused():
    with pytest.raises(ValueError, match="data_book"):
        promote_to_mainnet(_testnet_only(), host="loops.example.com", data_books=[])

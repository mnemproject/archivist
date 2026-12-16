"""The app_runtime FILER on PrincipalBook — the custodian persists an app's runtime binding (code + data
books + environments) in its own book, and re-authoring it (e.g. a promotion) SUPERSEDES. Mirrors the
channel_config / bootstrap_template record pattern; the rebuilder + install/promote flows read these back."""
from _invkit import ChainedMnembook, make_book, sharded

from physical.app_runtime import build_app_runtime
from physical.promotion import promote_to_mainnet

NOW = "2026-07-07T12:00:00Z"
RUNTIME = "5Runtime000000000000000000000000000000000000000000"
OWNER = "5Owner00000000000000000000000000000000000000000000"
PUB = "5Publisher00000000000000000000000000000000000000000"
CODE = {"book_uuid": "code-uuid", "channel_id": 11, "branch": "main"}
DATA = [{"book_uuid": "data-uuid", "channel_id": 12, "purpose": "notes"}]


def _inv(tmp_path):
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv.define_app_runtime_type(signer="cust", committed_at=NOW)
    return inv


def _cfg():
    return build_app_runtime(
        "notes", RUNTIME, CODE, owner=OWNER, trusted_publishers=[PUB],
        environments={"testnet": {"data_books": DATA, "status": "running", "ingress": "public",
                                  "host": "notes-testnet.example.net"}})


def test_app_runtime_record_round_trips(tmp_path):
    inv = _inv(tmp_path)
    _k, path = inv.file_app_runtime(_cfg(), signer="cust", committed_at=NOW)
    assert path == sharded("app_runtime", _cfg()["uuid"])
    (got,) = inv.list_app_runtimes()
    assert got["app_id"] == "notes" and got["runtime_address"] == RUNTIME
    assert got["environments"]["testnet"]["data_books"][0]["book_uuid"] == "data-uuid"


def test_promotion_supersedes_the_same_record(tmp_path):
    inv = _inv(tmp_path)
    inv.file_app_runtime(_cfg(), signer="cust", committed_at=NOW)
    promoted = promote_to_mainnet(_cfg(), host="notes.example.com",
                                  data_books=[{"book_uuid": "mainnet-notes", "channel_id": 22}])
    assert promoted["uuid"] == _cfg()["uuid"]     # deterministic on app_id → supersede, not a second record
    inv.file_app_runtime(promoted, signer="cust", committed_at=NOW)
    (got,) = inv.list_app_runtimes()
    assert "mainnet" in got["environments"] and got["environments"]["mainnet"]["permanent"] is True
    assert got["environments"]["mainnet"]["host"] == "notes.example.com"


def test_app_runtime_folder_is_non_infra(tmp_path):
    # the record lives ALONGSIDE the 7 infra folders, not inside them
    from physical.inventory import NON_INFRA_TOP
    assert "app_runtime" in NON_INFRA_TOP

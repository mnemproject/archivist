"""B3: bind a channel to its REAL bookUUID on-chain (`channel_book_uuid_set`) so a portable
`mnem://<chain>/<bookUUID>/…` identity resolves `bookUUID → channel` (and back). The pallet + the client
reads (`channel_for_book` / `book_uuid_of`) already exist; this exercises the client WRITE against the
fake — bind-once in both directions, channel-must-exist, and a clean round-trip with `content.book_id`."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from mnembook.client import ChainError, MnembookClient  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

from content.book_id import book_uuid  # noqa: E402


def _client_with_channel(cid=1):
    chain = MetariumFake()
    chain.actants[cid] = set()                              # the channel exists
    return chain, MnembookClient(chain)


def test_set_book_uuid_binds_both_directions_and_round_trips():
    chain, client = _client_with_channel(7)
    bk = book_uuid("0xGENESIS", 7)                          # the book's REAL uuid (not the label)
    assert client.channel_for_book(bk) is None              # unbound → None
    assert client.book_uuid_of(7) is None
    client.set_book_uuid(7, bk, signer="alice")
    assert client.channel_for_book(bk) == 7                 # forward: bookUUID → channel
    assert client.book_uuid_of(7) == bk                     # reverse: channel → bookUUID


def test_set_book_uuid_is_bind_once_per_channel():
    chain, client = _client_with_channel(7)
    client.set_book_uuid(7, book_uuid("0xG", 7), signer="alice")
    with pytest.raises(ChainError):                         # ChannelBookUuidAlreadySet
        client.set_book_uuid(7, book_uuid("0xG", 7), signer="alice")


def test_set_book_uuid_is_bind_once_per_book_uuid():
    chain = MetariumFake()
    chain.actants[1] = chain.actants[2] = set()             # two channels
    client = MnembookClient(chain)
    bk = book_uuid("0xG", 1)
    client.set_book_uuid(1, bk, signer="alice")
    with pytest.raises(ChainError):                         # BookUuidAlreadyBound — no aliasing one book to two
        client.set_book_uuid(2, bk, signer="alice")


def test_set_book_uuid_rejects_nonexistent_channel():
    client = MnembookClient(MetariumFake())
    with pytest.raises(ChainError):                         # ChannelNotFound
        client.set_book_uuid(999, book_uuid("0xG", 999), signer="alice")


def test_genesis_hash_passthrough():
    assert MnembookClient(MetariumFake()).genesis_hash() == "0xGENESIS_FAKE"


def test_create_book_binds_the_real_uuid_and_resolves(tmp_path):
    """The operator seam: create_book makes the channel, derives the REAL uuid from the genesis hash, binds
    it, and the on-chain map then resolves bookUUID → channel (and back)."""
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack

    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    cid, bk = stack.create_book("op", signer="op")
    assert bk == book_uuid("0xGENESIS_FAKE", cid)           # the derived, label-free UUID
    assert stack.mnembook.channel_for_book(bk) == cid       # resolves on-chain
    assert stack.mnembook.book_uuid_of(cid) == bk


def test_create_book_can_skip_binding_for_a_pre_upgrade_chain(tmp_path):
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack

    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c2"), index_db_path=str(tmp_path / "i2.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    cid, bk = stack.create_book("op", signer="op", bind_uuid=False)
    assert stack.mnembook.channel_for_book(bk) is None      # channel made, but not bound

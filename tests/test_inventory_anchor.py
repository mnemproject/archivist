"""A1: the inventory book must ANCHOR its root on-chain (custodian_metadata), so a cold-start / cross-machine
reader resolves PrincipalChannelOf → channel → custodian_metadata → root_kuri and can rebuild the inventory.
The bug the cloud run found: put_asset filed leaf arikuris + cascaded a new root LOCALLY but never set
custodian_metadata (channel-1 was None) — the book was unanchored. `PrincipalBook.anchor` is the batch
commit+anchor (file N, anchor once) the inventory was missing."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.storage import build_storage  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402

AT = "2026-06-29T00:00:00Z"


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                         inventory_channel_id=1, inventory_book_uuid="INV")
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[1] = {"op"}                                   # channel 1 exists; op may write + lock
    return chain, stack


def test_put_asset_alone_does_not_anchor(tmp_path):
    """Reproduce the gap: filing leaves cascades a root locally but leaves custodian_metadata None."""
    _chain, stack = _stack(tmp_path)
    stack.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    assert stack.inventory.root_kuri is not None                # a local root exists...
    assert stack.mnembook.channel_custodian_metadata(1) is None  # ...but nothing is anchored on-chain


def test_anchor_sets_custodian_metadata_to_the_book_root(tmp_path):
    _chain, stack = _stack(tmp_path)
    stack.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    stack.inventory.put_asset("disk-2", build_storage("harddisk", serial_number="SN2"), signer="op")
    commit_kuri = stack.inventory.anchor(signer="op", committed_at=AT)
    assert commit_kuri and commit_kuri.startswith("blake3://")
    # THE assertion this whole fix exists for: the channel's anchored root == the book's root
    assert stack.mnembook.channel_custodian_metadata(1) == stack.inventory.root_kuri
    assert stack.mnembook.channel_commit_head(1) == commit_kuri  # the commit chain head is set


def test_anchor_is_a_noop_when_nothing_changed(tmp_path):
    _chain, stack = _stack(tmp_path)
    stack.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    first = stack.inventory.anchor(signer="op", committed_at=AT)
    assert first is not None
    assert stack.inventory.anchor(signer="op", committed_at=AT) is None   # already anchored, no pending


def test_a_second_batch_anchors_again_and_chains(tmp_path):
    _chain, stack = _stack(tmp_path)
    stack.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    c1 = stack.inventory.anchor(signer="op", committed_at=AT)
    stack.inventory.put_asset("disk-2", build_storage("harddisk", serial_number="SN2"), signer="op")
    c2 = stack.inventory.anchor(signer="op", committed_at=AT)
    assert c2 and c2 != c1
    assert stack.mnembook.channel_custodian_metadata(1) == stack.inventory.root_kuri
    # the commit chain links c2 -> c1
    import json
    commit = json.loads(stack.inventory._tree.store.get(c2).decode("utf-8"))
    assert commit["previous_commit_kuri"] == c1 and commit["seq"] == 1


# --- A2: aggressive filing — provisioning lands in the book AND anchors ---
def test_record_growth_files_infra_and_anchors(tmp_path):
    """The run's gap: it provisioned a cloud VM/bucket/validator and updated only the LOCAL panel — the
    on-chain book still said single-node/single-copy. record_growth files the growth in the book + anchors,
    so the book (source of truth) reflects reality."""
    from content.device import build_device
    from content.service import build_service
    from physical.bootstrap import record_growth

    _chain, stack = _stack(tmp_path)
    stack.inventory.put_asset("disk-local", build_storage("harddisk", serial_number="L1"), signer="op")
    stack.inventory.anchor(signer="op", committed_at=AT)        # the initial single-node state, anchored

    r = record_growth(
        stack.inventory, signer="op", committed_at=AT,
        devices=[("berlin-vm", build_device("compute_host", name="berlin-vm", hostname="berlin"))],
        storage=[("gcs-bucket", build_storage("cloud_object_store", name="berlin-content", provider="gcp"))],
        services=[("validator-cloud", build_service("validator", name="validator-cloud", runs_on="berlin-vm"))])
    assert r["anchor_commit"] and {"berlin-vm", "gcs-bucket", "validator-cloud"} <= set(r["filed"])
    # the growth is now ON-CHAIN (anchored), not just in a local panel
    assert stack.mnembook.channel_custodian_metadata(1) == stack.inventory.root_kuri
    assert stack.inventory.get_asset("validator-cloud")["name"] == "validator-cloud"   # round-trips


def test_fresh_process_growth_does_not_orphan_prior_records(tmp_path):
    """THE run's data-loss failure: process 1 bootstraps + anchors; process 2 (a FRESH build_stack, empty
    in-memory tree, SAME store+db+chain) records growth. Without freshen-before-write, anchor would cascade
    a root of ONLY the new records and orphan process 1's (the 'book lost 13 records' incident). The
    automatic _ensure_current (resume from the projection) loads the anchored root first, so all survive."""
    from content.device import build_device
    from physical.bootstrap import record_growth

    chain = MetariumFake()
    chain.actants[1] = {"op"}
    store, db = str(tmp_path / "c"), str(tmp_path / "i.db")

    def _new_stack():   # a brand-new process: fresh build_stack over the SAME store + db + chain
        cfg = default_config("local", storage_dir=store, index_db_path=db,
                             inventory_channel_id=1, inventory_book_uuid="INV")
        return build_stack(cfg, chain_client=chain, content_key=b"k" * 32)

    s1 = _new_stack()
    s1.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    s1.inventory.put_asset("disk-1", build_storage("harddisk", serial_number="SN1"), signer="op")
    s1.inventory.anchor(signer="op", committed_at=AT)

    s2 = _new_stack()   # FRESH process — empty tree until freshened
    record_growth(s2.inventory, signer="op", committed_at=AT,
                  devices=[("dev-2", build_device("compute_host", name="dev-2"))])
    book = s2.inventory.assets_by_folder()
    assert set(book["devices"]) == {"dev-1", "dev-2"}      # dev-1 NOT orphaned
    assert "disk-1" in book["storage"]                     # every prior record preserved
    assert s2.mnembook.channel_custodian_metadata(1) == s2.inventory.root_kuri


def test_fresh_process_recovers_from_chain_when_no_local_projection(tmp_path):
    """Cross-machine path: process 2 has NO shared index db (different machine) but the SAME content store +
    chain. _ensure_current falls back to the on-chain custodian_metadata to load the anchored root, so growth
    still appends rather than orphaning."""
    from content.device import build_device
    from physical.bootstrap import record_growth

    chain = MetariumFake()
    chain.actants[1] = {"op"}
    store = str(tmp_path / "c")   # shared content store (the blobs); db NOT shared

    s1 = build_stack(default_config("local", storage_dir=store, index_db_path=str(tmp_path / "i1.db"),
                                    inventory_channel_id=1, inventory_book_uuid="INV"),
                     chain_client=chain, content_key=b"k" * 32)
    s1.inventory.put_asset("dev-1", build_device("compute_host", name="dev-1"), signer="op")
    s1.inventory.anchor(signer="op", committed_at=AT)

    s2 = build_stack(default_config("local", storage_dir=store, index_db_path=str(tmp_path / "i2.db"),
                                    inventory_channel_id=1, inventory_book_uuid="INV"),
                     chain_client=chain, content_key=b"k" * 32)   # different db → resume() finds nothing
    record_growth(s2.inventory, signer="op", committed_at=AT,
                  devices=[("dev-2", build_device("compute_host", name="dev-2"))])
    assert set(s2.inventory.assets_by_folder()["devices"]) == {"dev-1", "dev-2"}   # recovered via chain root


def test_bootstrap_inventory_anchors_when_committed_at_given(tmp_path):
    from content.address import build_address
    from content.principal import build_principal
    from physical.bootstrap import bootstrap_inventory

    _chain, stack = _stack(tmp_path)
    OP = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    summary = bootstrap_inventory(
        stack.inventory, signer="op", committed_at=AT,
        principal=("op", build_principal("op", "person", {OP: "dead"}, algo="sr25519")),
        address=(OP, build_address(OP, key_class="control", name="operator-key")),
        inventory_disk=("inv-disk", {"storage_kind": "harddisk", "serial_number": "INV1", "stores": "INV"}))
    assert summary["anchor_commit"]
    assert stack.mnembook.channel_custodian_metadata(1) == stack.inventory.root_kuri

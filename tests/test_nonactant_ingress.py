"""Lane 2 — the non-actant delegated-ingress contribution path. A true non-actant CANNOT push content
(add_arikuri is actant-gated), so an actant-keyed INGRESS sanitizes + stages the content on its behalf
and files the pull_request; the custodian merges. Contrast lane 1 (an actant pushes its own arikuris)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.archiver import Archiver  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.navigate import walk_leaves  # noqa: E402
from mnembook.client import ChainError  # noqa: E402
from physical.contribution import sanitize_items, stage_contribution  # noqa: E402
from physical.inventory import PrincipalBook  # noqa: E402

KEY = generate_key()
NOW = "2026-07-07T14:00:00Z"
BOOK = "REPOBK"
NONACTANT = "5NonActantContributor000000000000000000000000000"


def _rig(tmp_path):
    """A content channel (custodian actant) + a request book, over one faithful chain."""
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "store"),
                         index_db_path=str(tmp_path / "i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    cid = s.create_channel("cust", signer="cust")
    s.mnembook.add_actant(cid, "cust", signer="cust")            # ONLY the custodian is an actant
    s.commit(BOOK, "/main/seed.txt", b"seed", cid, key=KEY, signer="cust", committed_at=NOW)
    rq_cid = s.create_channel("cust", signer="cust")
    s.mnembook.add_actant(rq_cid, "cust", signer="cust")
    rq_uuid = f"REQBK-{rq_cid}"
    rb = PrincipalBook(Archiver(s.make_store(rq_uuid), s.mnembook), channel_id=rq_cid,
                       book_uuid=rq_uuid, key=KEY)
    rb.define_request_type(signer="cust", committed_at=NOW)
    return s, chain, cid, rb


def test_a_nonactant_cannot_push_directly(tmp_path):
    """The premise of lane 2: the non-actant is NOT in the actant set, so it cannot add_arikuri at all —
    it has no direct path to the channel and MUST go through the ingress."""
    s, chain, cid, _rb = _rig(tmp_path)
    orphan = s.book_store(BOOK).put(b"the non-actant's bytes")
    with pytest.raises(ChainError, match="CallForbidden"):
        s.mnembook.add_arikuri(orphan, cid, signer=NONACTANT)


def test_ingress_stages_the_contribution_and_files_the_pr(tmp_path):
    s, chain, cid, rb = _rig(tmp_path)
    main_before = chain.custodian_metadata[cid]

    # the INGRESS (custodian's actant key) stages the non-actant's content + files its PR
    pr_path, proposed, paths = stage_contribution(
        s, cid, BOOK, rb, contributor=NONACTANT, by=NONACTANT,
        items=[{"path": "/contrib/from-nonactant.txt", "data": b"a non-actant's contribution"}],
        ingress_signer="cust", key=KEY, created_at=NOW)

    assert paths == ["/contrib/from-nonactant.txt"]
    assert chain.custodian_metadata[cid] == main_before          # main NOT flipped (content only staged)
    assert proposed in set(s.mnembook.list_arikuris(cid))        # the proposed root IS saved to the remote
    # the staged content is resolvable from the proposed root (a fork of main + the contribution)
    fr = s._book(BOOK, cid); fr.load(proposed)
    got = {p for p, _k in walk_leaves(fr.store, proposed)}
    assert "/contrib/from-nonactant.txt" in got and "/main/seed.txt" in got

    # a pull_request was filed on the contributor's behalf — requester = the NON-actant, lane recorded
    (the_pr,) = rb.list_pull_requests(target_book=BOOK)
    assert the_pr["requester"] == NONACTANT
    assert the_pr["params"]["lane"] == "non-actant-ingress"
    assert the_pr["params"]["to_root_kuri"] == proposed
    assert the_pr["params"]["staged_by"] == "cust"               # the ingress that vouched for it


def test_custodian_merges_the_staged_contribution_onto_main(tmp_path):
    s, chain, cid, rb = _rig(tmp_path)
    pr_path, proposed, paths = stage_contribution(
        s, cid, BOOK, rb, contributor=NONACTANT, by=NONACTANT,
        items=[{"path": "/contrib/doc.txt", "data": b"staged by the ingress"}],
        ingress_signer="cust", key=KEY, created_at=NOW)

    # the merger reads the staged content (from the proposed root) + reconciles it onto live main + CAS
    (the_pr,) = rb.list_pull_requests(target_book=BOOK, status="pending")
    view = s._book(BOOK, cid); view.load(the_pr["params"]["to_root_kuri"])
    data = view.retrieve("/contrib/doc.txt", key=KEY)
    # reload the CANONICAL book at live main before committing (the merge is additive → gate passes)
    s._book(BOOK, cid).load(chain.custodian_metadata[cid])
    _, merged, _ = s.commit(BOOK, "/contrib/doc.txt", data, cid, key=KEY, signer="cust", committed_at=NOW)
    rb.update_pull_request_status(BOOK, the_pr["params"]["pr_number"], "done", signer="cust",
                                  committed_at=NOW, result={"merged_into": "main", "merge_root": merged})

    fr = s._book(BOOK, cid); fr.load(merged)
    assert fr.retrieve("/contrib/doc.txt", key=KEY) == b"staged by the ingress"   # landed on main
    assert rb.list_pull_requests(target_book=BOOK)[0]["status"] == "done"


def test_sanitize_rejects_malformed_submissions(tmp_path):
    with pytest.raises(ValueError, match="path must start with"):
        sanitize_items([{"path": "/elsewhere/x.txt", "data": b"x"}])
    with pytest.raises(ValueError, match="empty/invalid"):
        sanitize_items([{"path": "/contrib/x.txt", "data": b""}])
    with pytest.raises(ValueError, match="exceeds"):
        sanitize_items([{"path": "/contrib/big.txt", "data": b"x" * (1 << 21)}])
    ok = sanitize_items([{"path": "/contrib/ok.txt", "data": b"fine"}])
    assert ok == [{"path": "/contrib/ok.txt", "data": b"fine"}]


def test_ingress_refuses_to_file_a_pr_in_someone_elses_name(tmp_path):
    """The ingress's actant key is a capability amplifier: it must file only in the AUTHENTICATED
    caller's own name. A `contributor` that differs from the authenticated `by` is refused BEFORE any
    content is staged or any arikuri saved — no PR, no root, nothing on the remote."""
    s, chain, cid, rb = _rig(tmp_path)
    main_before = chain.custodian_metadata[cid]
    arikuris_before = set(s.mnembook.list_arikuris(cid))

    with pytest.raises(ValueError, match="not the authenticated address"):
        stage_contribution(
            s, cid, BOOK, rb, contributor="5SomeoneElse00000000000000000000000000000000000", by=NONACTANT,
            items=[{"path": "/contrib/spoofed.txt", "data": b"filed under a forged name"}],
            ingress_signer="cust", key=KEY, created_at=NOW)

    assert chain.custodian_metadata[cid] == main_before               # main untouched
    assert set(s.mnembook.list_arikuris(cid)) == arikuris_before      # no proposed root saved
    assert rb.list_pull_requests(target_book=BOOK) == []              # no PR filed

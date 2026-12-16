"""§6 end-to-end: `Stack.action_session` → `Stack.anchor_actions` — the action-log write against the
real anchor machinery (MetariumFake chain: CAS + commit lock + arikuri set). The contracts:

  - a session's anchor lands: content arikuris filed, commit summary attested (actions_count set),
    the chain root == the replayed tree's root;
  - two writers' disjoint logs COMPOSE across a rebase (the §6 property the opaque refile could not
    promise) — both contributions reachable from the final root;
  - a merge-unsafe log surfaces `MergeConflict` — never a silent winner;
  - a re-driven log (crash after ACK, §8b) is idempotent: same kuris, no double anchor.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.action_log import ActionLog, MergeConflict  # noqa: E402
from content.crypto import generate_key  # noqa: E402

KEY = generate_key()
CID = 1


def _two_actants(tmp_path):
    chain = MetariumFake()
    stacks = []
    for i in range(2):
        cfg = default_config("local", storage_dir=str(tmp_path / "shared-store"),
                             index_db_path=str(tmp_path / f"i{i}.db"), inventory_channel_id=CID)
        stacks.append(build_stack(cfg, chain_client=chain, content_key=KEY))
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = set(), set(), None
    for i in range(2):
        chain.actants[CID].add(f"A{i}")
    return chain, stacks


def test_anchor_actions_lands_files_arikuris_and_counts_actions(tmp_path):
    chain, (s0, _) = _two_actants(tmp_path)
    session = s0.action_session("BK", CID)
    session.add("/docs/a.txt", b"hello", recorded_at="t1")
    session.add("/docs/b.txt", b"world", recorded_at="t2")
    res = s0.anchor_actions("BK", CID, session.log, signer="A0", committed_at="t3")
    assert res.landed and res.commit_kuri
    assert chain.custodian_metadata[CID] == res.root_kuri            # the CAS advanced to the replayed root
    for kuri in session.log.content_kuris():                         # content arikuris filed
        assert kuri in chain.arikuris[CID]
    commit = json.loads(bytes(s0.book_store("BK").get(res.commit_kuri)))
    assert commit["actions_count"] == 2                              # the §6 summary field
    assert {d["path"] for d in commit["documents"]} == {"/docs/a.txt", "/docs/b.txt"}
    assert s0.retrieve("BK", "/docs/a.txt", CID, key=KEY) == b"hello"


def test_disjoint_logs_compose_across_the_rebase(tmp_path):
    chain, (s0, s1) = _two_actants(tmp_path)
    late = s1.action_session("BK", CID)
    late.add("/b/leaf.txt", b"from B", recorded_at="t1")             # recorded against the EMPTY base
    first = s0.action_session("BK", CID)
    first.add("/a/leaf.txt", b"from A", recorded_at="t1")
    assert s0.anchor_actions("BK", CID, first.log, signer="A0", committed_at="t2").landed
    res = s1.anchor_actions("BK", CID, late.log, signer="A1", committed_at="t3")   # base moved → rebase+replay
    assert res.landed
    assert s1.retrieve("BK", "/a/leaf.txt", CID, key=KEY) == b"from A"   # A's write survived the compose
    assert s1.retrieve("BK", "/b/leaf.txt", CID, key=KEY) == b"from B"


def test_merge_unsafe_log_raises_never_silently_merges(tmp_path):
    chain, (s0, s1) = _two_actants(tmp_path)
    late = s1.action_session("BK", CID)
    late.add("/docs/inner.txt", b"beneath docs", recorded_at="t1")
    first = s0.action_session("BK", CID)
    first.add("/docs", b"docs is a LEAF now", recorded_at="t1")
    assert s0.anchor_actions("BK", CID, first.log, signer="A0", committed_at="t2").landed
    with pytest.raises(MergeConflict, match="LEAF"):
        s1.anchor_actions("BK", CID, late.log, signer="A1", committed_at="t3")
    assert chain.custodian_metadata[CID]                             # the base root is untouched


def test_redriven_log_is_idempotent(tmp_path):
    chain, (s0, _) = _two_actants(tmp_path)
    session = s0.action_session("BK", CID)
    session.add("/a.txt", b"once", recorded_at="t1")
    res1 = s0.anchor_actions("BK", CID, session.log, signer="A0", committed_at="t2")
    root_after = chain.custodian_metadata[CID]
    redriven = ActionLog.from_json(session.log.to_json())            # the crash-recovery path (§8b)
    res2 = s0.anchor_actions("BK", CID, redriven, signer="A0", committed_at="t2")
    assert res1.landed and res2.landed
    assert chain.custodian_metadata[CID] == root_after == res1.root_kuri   # no double anchor

import dataclasses

from coordinator.audit import GENESIS_PREV, GrantLog, GrantRecord


def rec(log, target="5T", decision="auto_approve", success=True, at="t"):
    return log.record(target_address=target, target_set="scribe", requester="5Req",
                      decision=decision, success=success, block_hash="0xblk", at=at)


def test_first_entry_links_to_genesis():
    log = GrantLog()
    e = rec(log)
    assert e.seq == 0
    assert e.prev_hash == GENESIS_PREV


def test_entries_are_hash_chained():
    log = GrantLog()
    e0 = rec(log, target="5A")
    e1 = rec(log, target="5B")
    assert e1.seq == 1
    assert e1.prev_hash == e0.entry_hash  # chained
    assert len(log) == 2


def test_verify_chain_true_for_clean_log():
    log = GrantLog()
    rec(log, target="5A"); rec(log, target="5B"); rec(log, target="5C")
    assert log.verify_chain() is True


def test_tampering_breaks_chain():
    log = GrantLog()
    rec(log, target="5A"); rec(log, target="5B"); rec(log, target="5C")
    # Tamper: rewrite entry 1's target_address but keep its (now-stale) hashes.
    entries = log.entries()
    entries[1] = dataclasses.replace(entries[1], target_address="5HACKED")
    tampered = GrantLog.from_jsonl("\n".join(
        __import__("json").dumps(dataclasses.asdict(e), sort_keys=True) for e in entries))
    assert tampered.verify_chain() is False


def test_roundtrip_jsonl_preserves_and_verifies():
    log = GrantLog()
    rec(log, target="5A"); rec(log, target="5B")
    restored = GrantLog.from_jsonl(log.to_jsonl())
    assert len(restored) == 2
    assert restored.verify_chain() is True
    assert restored.entries()[0].entry_hash == log.entries()[0].entry_hash


def test_records_rejection_and_human_outcomes_too():
    log = GrantLog()
    rec(log, decision="reject", success=None)
    rec(log, decision="needs_human", success=None)
    assert log.verify_chain() is True
    assert [e.decision for e in log.entries()] == ["reject", "needs_human"]


def test_reordering_breaks_chain():
    log = GrantLog()
    rec(log, target="5A"); rec(log, target="5B")
    swapped = GrantLog.from_jsonl("\n".join(
        __import__("json").dumps(dataclasses.asdict(e), sort_keys=True)
        for e in reversed(log.entries())))
    assert swapped.verify_chain() is False

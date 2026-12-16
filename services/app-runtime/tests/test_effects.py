"""The effect outbox (§6) — enqueue idempotent on effect_id, deliver at-least-once + idempotency-keyed."""
import pytest

from app_runtime.effects import (DELIVERED, FAILED, EffectTask, InMemoryEffectOutbox, SqliteEffectOutbox,
                                 deliver_pending)

OUTBOXES = [InMemoryEffectOutbox, lambda: SqliteEffectOutbox(":memory:")]


def _task(effect_id="e1", idem="op-1"):
    return EffectTask(effect_id=effect_id, kind="webhook", idempotency_key=idem,
                      payload={"url": "https://x"}, after_root_kuri="blake3://root")


@pytest.mark.parametrize("make", OUTBOXES)
def test_enqueue_idempotent_on_effect_id(make):
    o = make()
    o.enqueue(_task())
    o.enqueue(EffectTask(effect_id="e1", kind="webhook", idempotency_key="DIFFERENT", payload={}))
    assert len(o.pending()) == 1
    assert o.get("e1").idempotency_key == "op-1"        # first enqueue wins


@pytest.mark.parametrize("make", OUTBOXES)
def test_deliver_pending_delivers_and_is_rerun_safe(make):
    o = make()
    o.enqueue(_task("e1"))
    o.enqueue(_task("e2", "op-2"))
    fired = []
    res = deliver_pending(o, lambda t: fired.append(t.idempotency_key))
    assert res == {"delivered": 2, "failed": 0}
    assert sorted(fired) == ["op-1", "op-2"]
    assert o.get("e1").status == DELIVERED
    # re-run: delivered tasks are no longer pending → not fired again (at-least-once, no double)
    assert deliver_pending(o, lambda t: fired.append(t.idempotency_key)) == {"delivered": 0, "failed": 0}
    assert len(fired) == 2


@pytest.mark.parametrize("make", OUTBOXES)
def test_a_failing_effect_stays_retryable_and_does_not_block(make):
    o = make()
    o.enqueue(_task("bad"))
    o.enqueue(_task("good", "op-good"))

    def deliver(t):
        if t.effect_id == "bad":
            raise RuntimeError("receiver 500")
    res = deliver_pending(o, deliver)
    assert res == {"delivered": 1, "failed": 1}          # the good one still went through
    assert o.get("bad").status == FAILED and o.get("bad").attempts == 1
    assert "receiver 500" in o.get("bad").last_error
    # a failed task remains pending for the next drain (at-least-once)
    assert [t.effect_id for t in o.pending()] == ["bad"]
    deliver_pending(o, lambda t: None)                    # now it succeeds
    assert o.get("bad").status == DELIVERED

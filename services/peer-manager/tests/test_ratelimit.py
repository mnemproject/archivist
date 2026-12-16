import pytest

from peer_manager.ratelimit import RateLimiter


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_capacity_then_blocked():
    rl = RateLimiter(capacity=3, refill_per_sec=0, clock=Clock())
    assert [rl.allow("k") for _ in range(4)] == [True, True, True, False]


def test_refill_over_time():
    clk = Clock()
    rl = RateLimiter(capacity=1, refill_per_sec=1.0, clock=clk)
    assert rl.allow("k") is True
    assert rl.allow("k") is False  # empty
    clk.t += 1.0                   # one token refills
    assert rl.allow("k") is True


def test_per_key_independent():
    rl = RateLimiter(capacity=1, refill_per_sec=0, clock=Clock())
    assert rl.allow("a") is True
    assert rl.allow("b") is True   # separate bucket
    assert rl.allow("a") is False


def test_refill_is_capped_at_capacity():
    clk = Clock()
    rl = RateLimiter(capacity=2, refill_per_sec=1.0, clock=clk)
    clk.t += 100  # would refill 100 tokens, but capped at 2
    assert [rl.allow("k") for _ in range(3)] == [True, True, False]


def test_partial_refill():
    clk = Clock()
    rl = RateLimiter(capacity=1, refill_per_sec=2.0, clock=clk)
    assert rl.allow("k") is True
    clk.t += 0.4  # 0.8 tokens — not enough for a whole one
    assert rl.allow("k") is False
    clk.t += 0.2  # now 1.2 tokens
    assert rl.allow("k") is True


def test_bad_capacity_raises():
    with pytest.raises(ValueError):
        RateLimiter(capacity=0, refill_per_sec=1)

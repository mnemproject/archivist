from concurrent.futures import ThreadPoolExecutor

from content import tap_engine as te
from physical import tap_resources as tr


def test_memory_guard_waits_while_low_and_never_raises():
    levels = iter([0.05, 0.08, 0.30])
    slept, msgs, t = [], [], [0.0]
    g = tr.MemoryGuard(0.12, every=0, step=5, on_pause=msgs.append, probe=lambda: next(levels),
                       sleep=lambda s: slept.append(s), clock=lambda: t[0])
    g()
    assert slept == [5, 5] and msgs[0].startswith("paused") and msgs[-1].startswith("resumed")
    tr.MemoryGuard(probe=lambda: None)()                                   # unknown: never waits
    tr.MemoryGuard(probe=lambda: (_ for _ in ()).throw(OSError("x")))()    # a broken probe: never fails


def test_memory_guard_checks_at_most_every_interval():
    calls, t = [], [0.0]
    g = tr.MemoryGuard(0.1, every=2.0, probe=lambda: calls.append(1) or 0.5, clock=lambda: t[0])
    g(); g(); t[0] = 2.5; g()
    assert len(calls) == 2


def test_free_memory_fraction_is_a_fraction_or_none():
    f = tr.free_memory_fraction()
    assert f is None or 0.0 <= f <= 1.0


class _SyncEx:
    """An executor that runs each call at submit (so every future is already done): the queue then
    holds exactly what was read and not yet consumed — what the budget is about."""

    def __init__(self):
        self.submitted = 0

    def submit(self, fn, x):
        from concurrent.futures import Future
        self.submitted += 1
        f = Future()
        f.set_result(fn(x))
        return f


def test_prefetch_holds_about_the_budget_and_then_shrinks_its_window():
    ex, held = _SyncEx(), []
    consumed = 0
    for _x, _ in te._prefetch(ex, range(30), lambda x: b"x" * 100, 8, budget=250):
        consumed += 1
        held.append(ex.submitted - consumed)          # read, not yet handed to the consumer
    assert consumed == 30
    assert max(held) <= 2                             # ≤ budget (250 B) of 100-B objects, after the first
    assert ex.submitted == 30


def test_one_object_larger_than_the_budget_still_goes_through_one_at_a_time():
    ex = _SyncEx()
    out = [x for x, _ in te._prefetch(ex, range(5), lambda x: b"z" * 1000, 8, budget=250)]
    assert out == list(range(5))


def test_prefetch_without_a_budget_keeps_the_full_window():
    with ThreadPoolExecutor(4) as ex:
        assert [x for x, _ in te._prefetch(ex, range(10), lambda x: b"y" * 10**6, 4)] == list(range(10))


def test_prefetch_calls_throttle_before_each_read():
    n = []
    with ThreadPoolExecutor(2) as ex:
        list(te._prefetch(ex, range(5), lambda x: b"", 2, throttle=lambda: n.append(1)))
    assert len(n) == 5


def test_reads_in_flight_count_against_the_budget():
    """Slow reads: the budget must hold for what is IN FLIGHT too, not only what has finished (#930 review)."""
    import threading
    import time
    lock, live, peak = threading.Lock(), [0], [0]

    def read(x):
        with lock:
            live[0] += 40
            peak[0] = max(peak[0], live[0])
        time.sleep(0.05)
        return b"x" * 40

    with ThreadPoolExecutor(8) as ex:
        for _x, data in te._prefetch(ex, range(24), read, 8, budget=100):
            time.sleep(0.01)
            with lock:
                live[0] -= len(data)
    assert peak[0] <= 100 + 40, peak[0]              # about the budget, never 8 × the object


def test_one_big_object_narrows_the_window_only_for_a_while():
    ex, held = _SyncEx(), []
    sizes = [1000] + [10] * 40
    consumed = 0
    for _x, _ in te._prefetch(ex, range(len(sizes)), lambda i: b"z" * sizes[i], 8, budget=250):
        consumed += 1
        held.append(ex.submitted - consumed)
    assert max(held[20:]) >= 4, "the window re-opens once the big object has passed"


class _Guard:
    def __init__(self, lows):
        self.lows, self.waits = iter(lows), 0

    def low(self):
        return next(self.lows, False)

    def __call__(self):
        self.waits += 1


def test_low_memory_drains_the_queue_and_waits_only_when_it_is_empty():
    g = _Guard([False, True, True, True])
    ex = _SyncEx()
    seen = []
    for x, _ in te._prefetch(ex, range(6), lambda x: b"a", 4, budget=10**6, throttle=g):
        seen.append((x, ex.submitted))
    assert [x for x, _ in seen] == list(range(6))
    assert g.waits >= 1


def test_guard_treats_unknown_as_low_while_paused_and_gives_up_after_a_few():
    levels = iter([0.05, None, None, None])
    slept = []
    g = tr.MemoryGuard(0.12, every=0, step=5, probe=lambda: next(levels), sleep=slept.append, clock=lambda: 0.0,
                       unknown_limit=3)
    g()
    assert slept == [5, 5, 5]


def test_guard_relogs_a_long_pause():
    levels = iter([0.05] * 30 + [0.5])
    msgs = []
    g = tr.MemoryGuard(0.12, every=0, step=5, probe=lambda: next(levels), sleep=lambda s: None,
                       clock=lambda: 0.0, on_pause=msgs.append, relog=60)
    g()
    assert any(m.startswith("still paused") for m in msgs) and msgs[-1].startswith("resumed")


# ── follow-ups 2026-11-15: a TRUE byte cap from listing sizes; a checkpoint before each pause ──

class _Lazy:
    """A future that is still 'in flight' until the consumer asks for its result."""

    def __init__(self, fn, x):
        self.fn, self.x, self.r = fn, x, None

    def done(self):
        return False

    def exception(self):
        return None

    def result(self):
        if self.r is None:
            self.r = self.fn(self.x)
        return self.r


class _LazyEx:
    def __init__(self):
        self.inflight = []

    def submit(self, fn, x):
        f = _Lazy(fn, x)
        self.inflight.append(x)
        return f


def test_listing_sizes_make_a_true_byte_cap():
    sizes = {i: (10 if i < 5 else 200) for i in range(10)}      # small objects, then large ones
    ex, peaks, consumed = _LazyEx(), [], []
    for x, data in te._prefetch(ex, range(10), lambda i: b"x" * sizes[i], 8, budget=250,
                                size_of=sizes.get):
        consumed.append(x)
        outstanding = [i for i in ex.inflight if i not in consumed]
        peaks.append(sum(sizes[i] for i in outstanding))
    assert consumed == list(range(10))
    assert max(peaks) <= 250                                    # never 8 × 200 B in flight


def test_an_object_bigger_than_the_budget_still_runs_alone():
    ex, out, alone = _LazyEx(), [], []
    for x, _ in te._prefetch(ex, range(3), lambda i: b"y" * 999, 8, budget=250, size_of=lambda i: 999):
        out.append(x)
        alone.append(len([i for i in ex.inflight if i not in out]))
    assert out == [0, 1, 2] and max(alone) <= 1                 # never two 999-B reads at once


def test_an_unknown_size_among_sized_items_runs_alone():
    sizes = {0: 10, 1: 10, 2: None, 3: 200, 4: None, 5: 10}
    real = {i: (sizes[i] if sizes[i] is not None else 300) for i in sizes}
    ex, out, peaks = _LazyEx(), [], []
    for x, _ in te._prefetch(ex, range(6), lambda i: b"z" * real[i], 8, budget=250, size_of=sizes.get):
        out.append(x)
        peaks.append(sum(real[i] for i in ex.inflight if i not in out))
    assert out == list(range(6))
    assert max(peaks) <= 300, peaks                             # an unknown is charged the whole budget


def test_kuris_with_sizes_keeps_only_content_blobs():
    h = "ab12" + "c" * 60
    objs = [(f"p/blake3/ab/12/{h}", 42), ("p/other.json", 9)]
    assert te.kuris_with_sizes(objs, "p/") == [(f"blake3://{h}", 42)]


def test_guard_runs_the_pre_wait_hook_once_before_pausing():
    levels = iter([0.05, 0.05, 0.5])
    calls, slept = [], []
    g = tr.MemoryGuard(0.12, every=0, step=1, probe=lambda: next(levels), sleep=slept.append)
    g.before_wait = lambda: calls.append("checkpoint") or (slept and calls.append("late"))
    g()
    assert calls == ["checkpoint"] and slept                        # before the first sleep, once
    g2 = tr.MemoryGuard(0.12, every=0, step=1, probe=iter([0.05, 0.5]).__next__, sleep=lambda s: None)
    g2.before_wait = lambda: (_ for _ in ()).throw(OSError("disk gone"))
    g2()                                                            # a failing hook never fails the pause


def test_a_failing_pre_wait_checkpoint_stops_the_tap_unless_it_is_a_disk_error():
    import pytest

    class Fixity(Exception):
        pass

    def guard(hook):
        levels = iter([0.05, 0.5])
        g = tr.MemoryGuard(0.12, every=0, step=1, probe=lambda: next(levels), sleep=lambda s: None,
                           clock=lambda: 0.0, on_pause=msgs.append)
        g.before_wait = hook
        return g

    msgs = []
    with pytest.raises(Fixity):
        guard(lambda: (_ for _ in ()).throw(Fixity("did not read back intact")))()
    msgs.clear()
    guard(lambda: (_ for _ in ()).throw(OSError("disk gone")))()
    assert any("checkpoint before the pause failed" in m for m in msgs) and msgs[-1].startswith("resumed")


def test_the_pre_wait_hook_does_not_run_while_memory_is_fine():
    ran = []
    g = tr.MemoryGuard(0.12, every=0, probe=lambda: 0.6)
    g.before_wait = lambda: ran.append(1)
    g(); g()
    assert ran == []

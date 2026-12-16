"""The archive's one-writer lock across processes (seat expiry X3): arann's toolbox and the request processor's
seat-terms lane take the same file lock, so a set_seat_term and an expire_seat never interleave on one machine."""
import multiprocessing
import time

import pytest

from custodian_toolbox.one_writer import ENV, WriterBusy, configured, one_writer


def _hold(path, ready, release):
    with one_writer(path, wait=5):
        ready.set()
        release.wait(5)


def test_another_process_holding_it_keeps_this_one_out_until_it_lets_go(tmp_path):
    path = str(tmp_path / "one-writer.lock")
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    p = ctx.Process(target=_hold, args=(path, ready, release))
    p.start()
    try:
        assert ready.wait(30)
        with pytest.raises(WriterBusy):
            with one_writer(path, wait=0):
                pass
    finally:
        release.set()
        p.join(30)
    with one_writer(path, wait=2):
        pass


def test_a_wait_is_bounded(tmp_path):
    path = str(tmp_path / "x.lock")
    with one_writer(path, wait=0):
        t0 = time.monotonic()
        with pytest.raises(WriterBusy):
            with one_writer(path, wait=0.2):
                pass
        assert 0.2 <= time.monotonic() - t0 < 5


def test_no_path_is_never_taken_for_no_lock():
    for path in ("", "  ", None):
        with pytest.raises(ValueError, match=ENV):
            with one_writer(path):
                pass


def test_configured_reads_the_environment():
    assert configured({}) is None and configured({ENV: " "}) is None
    assert configured({ENV: "/data/one-writer.lock"}) == "/data/one-writer.lock"

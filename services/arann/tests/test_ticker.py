"""The processor's heartbeat on a local archive (A12 end-to-end run, 2026-12-05): a request deferred for
finality at the watcher's wake is routed on the next beat."""
import urllib.error
from importlib import resources

import yaml

from arann import ticker


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_a_beat_posts_to_the_processor_tick():
    seen = []

    def opener(req, timeout):
        seen.append((req.full_url, req.get_method()))
        return _Resp()
    assert ticker.beat("http://127.0.0.1:8070/tick", opener=opener) == "tick 200"
    assert seen == [("http://127.0.0.1:8070/tick", "POST")]


def test_a_failed_beat_is_logged_once_and_tried_again():
    calls, logged = [], []

    def opener(req, timeout):
        calls.append(1)
        raise urllib.error.URLError("connection refused")
    ticker.run("http://127.0.0.1:8070/tick", 30, opener=opener, sleep=lambda s: None, beats=3, log=logged.append)
    assert len(calls) == 3 and logged == ["[ticker] tick failed: connection refused"]


def test_the_manifest_runs_a_ticker_against_the_processors_own_port():
    services = yaml.safe_load(resources.files("arann").joinpath("local.yaml").read_text())["spec"]["services"]
    t = next(s for s in services if s["name"] == "ticker")
    p = next(s for s in services if s["name"] == "processor")
    assert "processor" in t["dependsOn"] and t["health"] == {"process": True}
    assert t["run"]["process"][1:3] == ["-m", "arann.ticker"]
    assert t["run"]["process"][3] == p["health"]["http"].replace("/healthz", "/tick")


def test_main_refuses_a_bad_interval(capsys):
    assert ticker.main([]) == 2
    assert ticker.main(["http://x/tick", "0.5"]) == 2

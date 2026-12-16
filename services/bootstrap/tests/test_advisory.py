"""W4: the backup advisory — copy count across hosts → level + recommendation (advisory, never a gate)."""
from bootstrap.advisory import replication_status

ROOT = "blake3://" + "ab" * 32


def status(hosts_with, others, *, local=False):
    have = set(hosts_with)
    return replication_status("BK", ROOT, list(hosts_with) + list(others),
                              has_copy=lambda h, r: h in have and r == ROOT, local_has=local)


def test_no_copies_is_at_risk():
    s = status([], ["h1", "h2"])
    assert s.copies == 0 and s.at_risk and "back it up" in s.recommendation.lower()
    assert set(s.hosts_without) == {"h1", "h2"} and s.hosts_with == []


def test_single_copy_local_only_is_at_risk():
    s = status([], [], local=True)
    assert s.copies == 1 and s.level == "at risk" and "add at least one more" in s.recommendation


def test_two_copies_is_good():
    s = status(["h1"], ["h2"], local=True)        # one host + local = 2
    assert s.copies == 2 and s.level == "good" and not s.at_risk
    assert s.hosts_with == ["h1"] and s.hosts_without == ["h2"]


def test_three_copies_is_best():
    s = status(["h1", "h2"], [], local=True)
    assert s.copies == 3 and s.level == "best"


def test_hosts_with_and_without_are_split_by_the_probe():
    s = status(["h1", "h3"], ["h2"])
    assert set(s.hosts_with) == {"h1", "h3"} and s.hosts_without == ["h2"] and s.copies == 2

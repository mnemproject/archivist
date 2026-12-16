"""AD8: the `apps/` reverse-domain mapper (physical.apps_namespace). Tables for both directions, every refusal named,
and a round-trip property over generated hosts. Each rule is non-vacuous: a mutant that drops it fails here
(see the PR for the mutation run)."""
import itertools
import random

import pytest

from mnem_core.directory_common import check_namespace_path
from physical.app_registry import NAMESPACE_MAX_DEPTH, validate_namespace_path
from physical.standing_rules import namespace_segments
from physical.apps_namespace import (MAX_LABELS, host_of, reverse_domain_of, apps_path,
                                    apps_path_from_reverse_domain)

CASES = [
    # host, path
    ("example.com", "apps/com/example"),
    ("blog.example.com", "apps/com/example/blog"),
    ("bbc.co.uk", "apps/uk/co/bbc"),
    ("acme.sg", "apps/sg/acme"),
    ("oar.widgets.net", "apps/net/widgets/oar"),
    ("gadgets.net", "apps/net/gadgets"),
    ("widgetco.net", "apps/net/widgetco"),
    ("example-person.net", "apps/net/example-person"),
    ("163.com", "apps/com/d-163"),                       # C7: all digits is written d-163
    ("0163.com", "apps/com/d-0163"),
    ("a1.163.com", "apps/com/d-163/a1"),
    ("1a.com", "apps/com/1a"),                           # not ALL digits: unchanged
    ("xn--bcher-kva.example", "apps/example/xn--bcher-kva"),   # punycode passes
    ("my-site.example.org", "apps/org/example/my-site"),
    ("a.b.c.d.e.f.com", "apps/com/f/e/d/c/b/a"),          # 7 labels = depth 8 with `apps`
]


@pytest.mark.parametrize("host,path", CASES)
def test_apps_path_cases(host, path):
    assert apps_path(host) == path
    assert host_of(path) == host


@pytest.mark.parametrize("rev,path", [("net.example.blog", "apps/net/example/blog"), ("sg.acme", "apps/sg/acme"),
                                      ("com.163", "apps/com/d-163")])
def test_reverse_domain_cases(rev, path):
    assert apps_path_from_reverse_domain(rev) == path
    assert reverse_domain_of(path) == rev


def test_apps_path_cases_depth_limit_is_eight_with_apps():
    assert MAX_LABELS + 1 == NAMESPACE_MAX_DEPTH
    ok = ".".join(["a"] * MAX_LABELS)
    assert apps_path(ok).count("/") == MAX_LABELS
    with pytest.raises(ValueError, match="at most"):
        apps_path(".".join(["a"] * (MAX_LABELS + 1)))


BAD_HOSTS = [
    ("", "empty"),
    (".", "empty label"),
    ("..", "empty label"),
    ("....", "empty label"),
    ("a..b", "empty label"),
    (".example.com", "empty label"),
    ("example.com.", "empty label"),                    # a trailing dot (FQDN) is an empty label
    ("Example.com", "lower-case"),
    ("example.COM", "lower-case"),
    ("exa mple.com", "lower-case"),
    ("example.com\n", "lower-case"),                    # fullmatch, never `$`
    ("exam_ple.com", "lower-case"),
    ("-bad.com", "lower-case"),                         # leading hyphen
    ("bad-.com", "lower-case"),                         # trailing hyphen
    ("localhost", "at least"),                          # one label has no tld
    ("com", "at least"),
    ("еxample.com", "lower-case"),                 # Cyrillic е (lookalike of e)
    ("examplе.com", "lower-case"),
    ("bücher.example", "lower-case"),              # raw unicode: punycode only
    ("ｅxample.com", "lower-case"),                 # fullwidth e
    ("example.cöm", "lower-case"),
    ("٣.com", "lower-case"),                       # Arabic-Indic digit: str.isdigit() lies, ASCII only
    ("example.١٢٣", "lower-case"),
    ("d-163.com", "d-<digits>"),                        # collides with the C7 encoding of 163.com
    ("d-0.example.org", "d-<digits>"),
    (None, "string"), (123, "string"), (b"example.com", "string"), (["a", "b"], "string"),
]


@pytest.mark.parametrize("host,why", BAD_HOSTS)
def test_apps_path_refuses(host, why):
    with pytest.raises(ValueError, match=why):
        apps_path(host)


def test_label_over_63_is_refused_as_a_dns_label():
    with pytest.raises(ValueError, match="63"):
        apps_path(f"{'a' * 64}.com")
    with pytest.raises(ValueError, match="63"):
        apps_path(f"{'a' * 100}.com")
    with pytest.raises(ValueError, match="40"):                  # 41 to 63 pass DNS but not the namespace segment limit
        apps_path(f"{'a' * 63}.com")


def test_all_digit_label_counts_the_prefix_in_the_segment():
    assert apps_path(f"{'1' * 38}.com") == f"apps/com/d-{'1' * 38}"
    assert host_of(f"apps/com/d-{'1' * 38}") == f"{'1' * 38}.com"


def test_a_name_over_253_is_refused_whatever_its_labels():
    # 7 labels of 40 = 286 characters: DNS refuses it before the namespace limits are looked at
    with pytest.raises(ValueError, match="253"):
        apps_path(".".join(["a" * 40] * 7))
    with pytest.raises(ValueError, match="253"):
        reverse_domain_of("apps/" + "/".join(["a" * 40] * 7))


BAD_PATHS = [
    ("", "must be"),
    ("apps", "must be"),
    ("apps/", "empty segment"),
    ("apps/com", "at least"),
    ("/apps/com/example", "must be"),                     # no leading slash
    ("web/com/example", "must be"),
    ("apps/com//example", "empty segment"),
    ("apps/com/example/", "empty segment"),
    ("apps/com/../example", r"'\.' or '\.\.'"), ("apps/com/./example", r"'\.' or"), ("apps/com/exa.mple", r"'\.' or"),
    ("apps/com/Example", "lower-case"),
    ("apps/com/еxample", "lower-case"),
    ("apps/com/163", "canonical"),                        # an all-digit segment must be written d-163
    ("apps/com/d-", "lower-case"),
    ("apps/a/b/c/d/e/f/g/h", "at most"),                  # 8 labels
    (None, "string"), (7, "string"),
]


@pytest.mark.parametrize("path,why", BAD_PATHS)
def test_host_of_refuses(path, why):
    with pytest.raises(ValueError, match=why):
        host_of(path)


def test_the_two_encodings_cannot_collide():
    # `163.com` -> d-163, and the literal host `d-163.com` is refused, so no two hosts share a path
    assert apps_path("163.com") == "apps/com/d-163"
    with pytest.raises(ValueError):
        apps_path("d-163.com")
    # but a label that merely starts with d- passes
    assert apps_path("d-x.com") == "apps/com/d-x"
    assert apps_path("d-1a.com") == "apps/com/d-1a"
    assert host_of("apps/com/d-1a") == "d-1a.com"


def _gen_label(rng):
    kind = rng.choice(["alpha", "digits", "mixed", "hyphen", "punycode", "dprefix"])
    if kind == "digits":
        return "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 8)))
    if kind == "punycode":
        return "xn--" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(rng.randint(2, 8)))
    if kind == "dprefix":
        return "d-" + "".join(rng.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(1, 4)))
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789" + ("-" if kind == "hyphen" else "")
    s = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 12)))
    return ("a" + s[1:]) if s[0] == "-" else s


def _gen_hosts(n=400, seed=163):
    rng = random.Random(seed)
    for _ in range(n):
        labels = [_gen_label(rng) for _ in range(rng.randint(2, MAX_LABELS))]
        labels = [lab.strip("-") or "a" for lab in labels]
        yield ".".join(labels)


def test_round_trip():
    n = 0
    for host in _gen_hosts():
        try:
            path = apps_path(host)
        except ValueError:
            continue
        n += 1
        assert host_of(path) == host
        assert apps_path(host_of(path)) == path
        rev = ".".join(reversed(host.split(".")))
        assert apps_path_from_reverse_domain(rev) == path and reverse_domain_of(path) == rev
    assert n > 300           # the generator mostly produces valid hosts; a vacuous run would fail here


def test_injective_over_a_pool():
    hosts = set(_gen_hosts()) | {"163.com", "d-x.com", "1.2.com"}
    paths = {}
    for h in hosts:
        try:
            p = apps_path(h)
        except ValueError:
            continue
        assert paths.setdefault(p, h) == h, f"{h!r} and {paths[p]!r} share {p!r}"


def test_namespace_path_validator_accepts_every_output():
    seen = 0
    for host in itertools.chain((c[0] for c in CASES), _gen_hosts()):
        try:
            path = apps_path(host)
        except ValueError:
            continue
        seen += 1
        # all three of the repo's validators, together: `namespace_segments` is the only one with length limits
        assert validate_namespace_path("/" + path) == "/" + path
        assert check_namespace_path("/" + path) == "/" + path
        assert namespace_segments("/" + path) == path.split("/")
    assert seen > 300


def test_segment_limit_is_40_with_the_prefix_counted():
    assert apps_path("a" * 40 + ".com") == "apps/com/" + "a" * 40
    with pytest.raises(ValueError, match="40"):
        apps_path("a" * 41 + ".com")
    assert apps_path("1" * 38 + ".com") == "apps/com/d-" + "1" * 38            # 40 with the d-
    with pytest.raises(ValueError, match="40"):
        apps_path("1" * 39 + ".com")
    with pytest.raises(ValueError, match="40"):
        host_of("apps/com/" + "a" * 41)


def test_path_limit_is_200_with_the_leading_slash():
    # 4 labels + com: "/apps/com/" is 10, plus n segments of 40 joined by "/"
    ok = ".".join(["a" * 38, "b" * 38, "c" * 38, "d" * 38, "com"])  # /apps/com/ + 4*38 + 3 = 10+152+3 = 165
    assert len("/" + apps_path(ok)) == 165
    five = ".".join(["a" * 40] * 5 + ["com"])                         # 10 + 200 + 4 = 214
    with pytest.raises(ValueError, match="200"):
        apps_path(five)
    exact = ".".join(["a" * 40, "a" * 40, "a" * 40, "a" * 40, "a" * 12, "com"])   # 10+160+12+4 = 186
    assert len("/" + apps_path(exact)) == 186
    edge = ".".join(["a" * 40, "a" * 40, "a" * 40, "a" * 40, "a" * 26, "com"])    # 10+160+26+4 = 200
    assert len("/" + apps_path(edge)) == 200
    with pytest.raises(ValueError, match="200"):
        apps_path(".".join(["a" * 40, "a" * 40, "a" * 40, "a" * 40, "a" * 27, "com"]))   # 201


@pytest.mark.parametrize("host", ["1.2.3.4", "10.0.0.1", "example.123", "a.b.99", "0.com.1"])
def test_ip_literals_and_numeric_tlds_are_refused(host):
    with pytest.raises(ValueError, match="all digits"):
        apps_path(host)


def test_a_numeric_label_below_the_tld_still_encodes():
    assert apps_path("163.com") == "apps/com/d-163"        # only the top-level label is refused
    with pytest.raises(ValueError, match="all digits"):
        reverse_domain_of("apps/d-4/d-3/d-2/d-1")           # the old output for 1.2.3.4 no longer decodes


def test_pure_no_io():
    import physical.apps_namespace as m
    src = open(m.__file__).read()
    for word in ("open(", "socket", "subprocess", "requests", "import os"):
        assert word not in src

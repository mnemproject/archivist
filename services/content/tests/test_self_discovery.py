"""Self-discovery (B2) + access management (B3): the rebuildable, genuinely multi-archive-aware
operator registry, the local join/forget/hide access-management acts, the index health-check
primitive, and the pure whoami composer. No chain, no real network — the testable core of *import an
operator = a key + an index URL → answer whoami*."""
import json

import pytest
from content.self_discovery import OperatorRegistry, assemble_whoami, is_index_up

ADDR = "5Alice"
INDEX = "https://index.mnem.com"
MIRROR = "https://mirror.mnem.com"
PB = "a3557e89-0a1e-517f-8948-b25e4af55276"
GEN = "0xgenesis-index"
GEN2 = "0xgenesis-mirror"


def test_registry_remembers_and_dedupes_archives():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX)
    reg.remember_archive(ADDR, INDEX + "/")          # trailing slash → SAME canonical url, not a dup
    reg.remember_archive(ADDR, MIRROR)
    assert reg.archives_for(ADDR) == [INDEX, MIRROR]
    assert reg.archives_for("5Bob") == []             # unknown address → empty, never a KeyError


def test_registry_remembers_and_supersedes_per_archive_facts_without_cross_archive_leak():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX)
    reg.remember_archive(ADDR, MIRROR)
    assert reg.principal_book_for(ADDR, INDEX) is None
    assert reg.genesis_for(ADDR, INDEX) is None

    reg.remember_archive(ADDR, INDEX, principal_book=PB, genesis=GEN)
    assert reg.principal_book_for(ADDR, INDEX) == PB
    assert reg.genesis_for(ADDR, INDEX) == GEN
    # the SAME address at a DIFFERENT archive stays untouched — no cross-archive leak
    assert reg.principal_book_for(ADDR, MIRROR) is None
    assert reg.genesis_for(ADDR, MIRROR) is None

    reg.remember_archive(ADDR, MIRROR, principal_book="mirror-pb", genesis=GEN2)
    assert reg.principal_book_for(ADDR, MIRROR) == "mirror-pb"
    assert reg.genesis_for(ADDR, MIRROR) == GEN2
    assert reg.principal_book_for(ADDR, INDEX) == PB           # still unaffected

    reg.remember_archive(ADDR, INDEX, principal_book="rebound-uuid")   # a rebind supersedes
    assert reg.principal_book_for(ADDR, INDEX) == "rebound-uuid"
    assert reg.genesis_for(ADDR, INDEX) == GEN                          # genesis untouched by this call
    reg.remember_archive(ADDR, INDEX)                                   # a plain visit wipes nothing
    assert reg.principal_book_for(ADDR, INDEX) == "rebound-uuid"
    assert reg.genesis_for(ADDR, INDEX) == GEN


def test_registry_forget_archive_drops_only_that_one_archive():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX, principal_book=PB)
    reg.remember_archive(ADDR, MIRROR, principal_book="mirror-pb")

    assert reg.forget_archive(ADDR, INDEX) is True
    assert reg.archives_for(ADDR) == [MIRROR]                 # mirror survives
    assert reg.principal_book_for(ADDR, MIRROR) == "mirror-pb"
    assert reg.forget_archive(ADDR, INDEX) is False            # already gone

    # forgetting the last archive drops the address entirely (no empty husk)
    assert reg.forget_archive(ADDR, MIRROR) is True
    assert reg.addresses() == []


def test_registry_forget_is_a_whole_address_cache_eviction():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX)
    assert reg.forget(ADDR) is True and reg.addresses() == []
    assert reg.forget(ADDR) is False                       # already gone


def test_registry_hide_and_show_hidden_never_forgets_and_never_touches_chain():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX, principal_book=PB)
    reg.remember_archive(ADDR, MIRROR, principal_book="mirror-pb")

    assert reg.is_hidden(ADDR, INDEX) is False
    assert reg.hide_archive(ADDR, INDEX) is True
    assert reg.is_hidden(ADDR, INDEX) is True

    # default listing excludes the hidden archive...
    assert reg.archives_for(ADDR) == [MIRROR]
    # ...but "show hidden" still lists everything, and the entry is untouched (not forgotten)
    assert reg.archives_for(ADDR, include_hidden=True) == [INDEX, MIRROR]
    assert reg.principal_book_for(ADDR, INDEX) == PB           # still resolvable — never wiped

    assert reg.unhide_archive(ADDR, INDEX) is True
    assert reg.is_hidden(ADDR, INDEX) is False
    assert reg.archives_for(ADDR) == [INDEX, MIRROR]


def test_registry_hide_unhide_of_unknown_archive_is_false_not_a_crash():
    reg = OperatorRegistry()
    assert reg.hide_archive(ADDR, INDEX) is False
    assert reg.unhide_archive(ADDR, INDEX) is False
    assert reg.is_hidden(ADDR, INDEX) is False


def test_registry_caches_and_returns_whoami_snapshot_per_archive():
    reg = OperatorRegistry()
    reg.remember_archive(ADDR, INDEX, principal_book=PB)
    reg.remember_archive(ADDR, MIRROR, principal_book="mirror-pb")

    assert reg.cached_whoami(ADDR, INDEX) == (None, None)     # nothing cached yet

    snap = {"operator_address": ADDR, "principal_book": PB, "custodian": {"address": "5Cust"}}
    reg.cache_whoami(ADDR, INDEX, snap, at="2026-07-28T00:00:00Z")
    got, at = reg.cached_whoami(ADDR, INDEX)
    assert got == snap and at == "2026-07-28T00:00:00Z"
    # the mirror archive's cache is untouched — no cross-archive leak
    assert reg.cached_whoami(ADDR, MIRROR) == (None, None)

    # a later cache supersedes
    snap2 = {"operator_address": ADDR, "principal_book": PB, "custodian": {"address": "5Cust2"}}
    reg.cache_whoami(ADDR, INDEX, snap2, at="2026-07-29T00:00:00Z")
    got2, at2 = reg.cached_whoami(ADDR, INDEX)
    assert got2 == snap2 and at2 == "2026-07-29T00:00:00Z"


def test_registry_round_trips_through_a_file_with_the_per_archive_shape(tmp_path):
    p = str(tmp_path / "operators.json")
    reg = OperatorRegistry(p)
    reg.remember_archive(ADDR, INDEX, principal_book=PB, genesis=GEN)
    reg.remember_archive(ADDR, MIRROR, principal_book="mirror-pb")
    reg.hide_archive(ADDR, MIRROR)
    reg.cache_whoami(ADDR, INDEX, {"custodian": {"address": "5Cust"}}, at="2026-07-28T00:00:00Z")
    written = reg.save()
    assert written == p

    # persisted as plain JSON (a rebuildable cache — inspectable, not opaque), sorted + deterministic
    with open(p) as fh:
        on_disk = json.load(fh)
    assert on_disk == {
        ADDR: {
            INDEX: {"genesis": GEN, "principal_book": PB, "hidden": False,
                    "last_whoami": {"custodian": {"address": "5Cust"}},
                    "last_whoami_at": "2026-07-28T00:00:00Z"},
            MIRROR: {"genesis": None, "principal_book": "mirror-pb", "hidden": True,
                     "last_whoami": None, "last_whoami_at": None},
        }
    }

    reloaded = OperatorRegistry.load(p)
    assert reloaded.archives_for(ADDR) == [INDEX]                          # mirror stays hidden
    assert reloaded.archives_for(ADDR, include_hidden=True) == [INDEX, MIRROR]
    assert reloaded.principal_book_for(ADDR, INDEX) == PB
    assert reloaded.genesis_for(ADDR, INDEX) == GEN
    assert reloaded.principal_book_for(ADDR, MIRROR) == "mirror-pb"
    assert reloaded.cached_whoami(ADDR, INDEX) == ({"custodian": {"address": "5Cust"}},
                                                    "2026-07-28T00:00:00Z")


def test_registry_as_dict_is_sorted_for_stable_diffs():
    reg = OperatorRegistry()
    reg.remember_archive("5Zed", "https://z.mnem.com")
    reg.remember_archive("5Alice", MIRROR)
    reg.remember_archive("5Alice", INDEX)
    d = reg.as_dict()
    assert list(d.keys()) == ["5Alice", "5Zed"]                # address keys sorted
    assert list(d["5Alice"].keys()) == [INDEX, MIRROR]          # index_url keys sorted


def test_registry_load_missing_file_is_empty(tmp_path):
    assert OperatorRegistry.load(str(tmp_path / "nope.json")).addresses() == []


def test_registry_rejects_empty_address_or_url():
    reg = OperatorRegistry()
    with pytest.raises(ValueError):
        reg.remember_archive("", INDEX)
    with pytest.raises(ValueError):
        reg.remember_archive(ADDR, "   ")


def test_registry_remember_is_a_backcompat_alias_for_remember_archive():
    reg = OperatorRegistry()
    reg.remember(ADDR, INDEX, principal_book=PB)
    assert reg.principal_book_for(ADDR, INDEX) == PB
    assert reg.index_urls_for(ADDR) == [INDEX]


class _FakeResponse:
    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        return self._body


def test_is_index_up_true_when_health_route_answers_ok():
    calls = []

    def fake_get(url: str) -> _FakeResponse:
        calls.append(url)
        return _FakeResponse(200, {"ok": True})

    assert is_index_up(INDEX, http_get=fake_get) is True
    assert calls == [f"{INDEX}/health"]


def test_is_index_up_false_on_non_200_or_bad_body():
    assert is_index_up(INDEX, http_get=lambda url: _FakeResponse(500, {"ok": True})) is False
    assert is_index_up(INDEX, http_get=lambda url: _FakeResponse(200, {"ok": False})) is False
    assert is_index_up(INDEX, http_get=lambda url: _FakeResponse(200, {})) is False


def test_is_index_up_false_when_the_getter_raises_never_propagates():
    def boom(url: str):
        raise ConnectionError("no route to host")

    assert is_index_up(INDEX, http_get=boom) is False


def test_is_index_up_false_for_empty_url():
    assert is_index_up("   ", http_get=lambda url: _FakeResponse(200, {"ok": True})) is False


def test_assemble_whoami_folds_leaf_and_heads_into_one_answer():
    leaf = {
        "custodian": {"address": "5Cust", "index_url": INDEX, "request_book": "RB",
                      "request_channel": 4, "principal_book": "CPB"},
        "deployment": {"name": "mnembyte", "genesis": "0xG", "rpc": "wss://rpc", "media": "m",
                       "content_index": "ci"},
        "projects": [{"project_id": "loops", "roles": ["owner"]}],
    }
    archives = [
        {"book_uuid": "BK1", "label": "field-notes",
         "head": {"commit_kuri": "blake3://cc", "seq": 12, "size_bytes": 9000,
                  "size_delta_bytes": 30, "root_kuri": "blake3://rr"}},
        {"book_uuid": "BK2"},                              # a book with no recorded head
    ]
    ans = assemble_whoami(operator_address=ADDR, principal_book=PB, whoami_leaf=leaf,
                          archives=archives)
    assert ans["operator_address"] == ADDR and ans["principal_book"] == PB
    assert ans["custodian"]["request_book"] == "RB"
    assert ans["deployment"]["name"] == "mnembyte"
    assert ans["projects"] == [{"project_id": "loops", "roles": ["owner"]}]
    # per-book: the head summary lifted to top-level counts; a headless book carries Nones, no crash
    assert ans["archives"][0] == {"book_uuid": "BK1", "label": "field-notes",
                                  "root_kuri": "blake3://rr", "commit_kuri": "blake3://cc",
                                  "seq": 12, "size_bytes": 9000}
    assert ans["archives"][1] == {"book_uuid": "BK2", "label": None, "root_kuri": None,
                                  "commit_kuri": None, "seq": None, "size_bytes": None}


def test_assemble_whoami_requires_a_book_uuid_per_archive():
    with pytest.raises(ValueError):
        assemble_whoami(operator_address=ADDR, principal_book=PB, whoami_leaf={},
                        archives=[{"label": "no-uuid"}])

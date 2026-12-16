"""The `request_keys` request kind (O17 K1, decided 2026-12-08): a seated address asks for a book's key. A closed
`{scope, book_uuid | path}` shape, never delegable to a standing rule."""
import pytest

from physical.policy import NON_DELEGABLE_KINDS, build_policy, is_non_delegable
from physical.requests import REQUEST_KINDS, REQUEST_LOCAL_TYPE, build_request

ASHA = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
BOOK = "3b1f0e2a-7c4d-5e6f-8a9b-0c1d2e3f4a5b"
NOW = "2026-12-08T10:00:00Z"


def _req(params, target):
    return build_request("request_keys", target, ASHA, created_at=NOW, params=params)


def test_a_book_request_builds():
    r = _req({"scope": "book", "book_uuid": BOOK}, BOOK)
    assert r["kind"] == "request_keys" and r["status"] == "pending" and r["requester"] == ASHA


def test_a_namespace_request_builds():
    assert _req({"scope": "namespace", "path": "/berlin/open"}, "/berlin/open")["target"] == "/berlin/open"


def test_the_kind_is_in_the_vocabulary_and_the_type_is_bumped():
    assert "request_keys" in REQUEST_KINDS
    assert "request_keys" in REQUEST_LOCAL_TYPE["schema"]["properties"]["kind"]["x:enum"]
    assert REQUEST_LOCAL_TYPE["$version"] == "1.24.0"          # 1.24.0: + decline_machine_deposit (VA8)


@pytest.mark.parametrize("params, target", [
    (None, BOOK),
    ({"scope": "book"}, BOOK),
    ({"scope": "world", "book_uuid": BOOK}, BOOK),
    ({"scope": "book", "book_uuid": BOOK, "reason": "x"}, BOOK),            # no extra field rides the leaf
    ({"scope": "book", "book_uuid": BOOK, "path": "/a"}, BOOK),
    ({"scope": "book", "book_uuid": " " + BOOK}, " " + BOOK),
    ({"scope": "book", "book_uuid": BOOK}, "another-book"),                   # target is the book asked for
    ({"scope": "namespace", "path": "not a path"}, "not a path"),
    ({"scope": "namespace", "path": "/berlin/open"}, "/berlin"),
], ids=["none", "no-book", "bad-scope", "extra-field", "both-keys", "spaced", "target-mismatch", "bad-path",
        "path-mismatch"])
def test_a_malformed_shape_is_refused(params, target):
    with pytest.raises(ValueError):
        _req(params, target)


def test_it_is_non_delegable_and_no_standing_rule_can_be_written():
    assert "request_keys" in NON_DELEGABLE_KINDS and is_non_delegable({"kind": "request_keys"})
    with pytest.raises(ValueError):
        build_policy("request_keys", ASHA, effect="allow", created_at=NOW)


def test_decision_policy_is_untouched():
    from physical.policy import DECISION_POLICY_LOCAL_TYPE
    assert "request_keys" not in str(DECISION_POLICY_LOCAL_TYPE)

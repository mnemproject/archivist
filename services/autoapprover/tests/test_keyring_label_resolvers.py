"""`api.keyring_label_resolvers` — the B10 keyring LABEL resolvers (role + project).

The labels are cleartext bookkeeping, never authority — but WHERE a grant is filed follows them, so every
UNKNOWN must degrade the same way (None → the legacy flat leaf) rather than manufacture a label that splits
one book across two homes. Offline: fake chain + fake custody ledger, no stack.
"""
from autoapprover.api import keyring_label_resolvers

BOOK = "b0000000-2222-4000-8000-000000000000"
PROJ = "d76585ea-1111-4000-8000-000000000000"
WRITER = "5Writer"
READER = "5Reader"


class _Mnembook:
    def __init__(self, channel=7, actants=(WRITER,), raises=False):
        self.channel, self.actants, self.raises = channel, list(actants), raises
        self.channel_for_book_calls = 0

    def channel_for_book(self, book_uuid):
        self.channel_for_book_calls += 1
        if self.raises:
            raise RuntimeError("chain unreachable")
        return self.channel

    def channel_actants(self, channel):
        return list(self.actants)


class _Stack:
    def __init__(self, mnembook):
        self.mnembook = mnembook


class _Custody:
    def __init__(self, records, raises=False):
        self.records, self.raises, self.calls = records, raises, 0

    def list_book_registrations(self, project_uuid=None):
        self.calls += 1
        assert project_uuid is None, "the reverse (book→project) lookup has no project to scope by"
        if self.raises:
            raise RuntimeError("ledger unreadable")
        return list(self.records)


def _resolvers(mnembook=None, custody=None):
    return keyring_label_resolvers(_Stack(mnembook or _Mnembook()), custody)


def test_role_is_writer_for_an_actant_and_reader_otherwise():
    role_of, _ = _resolvers(_Mnembook(actants=[WRITER]))
    assert role_of(BOOK, WRITER) == "writer"
    assert role_of(BOOK, READER) == "reader"


def test_an_unbound_book_degrades_to_no_role_rather_than_inventing_reader():
    """`channel_for_book` returns None UNTIL the book is bound (mnembook/client.py:959) — that is an
    UNKNOWN. It must degrade to None (→ the flat leaf) like every other unknown here. Returning "reader"
    filed a writer's grant under `reader/` and then moved it to `writer/` the moment the binding resolved,
    manufacturing two homes for one book off a label we invented — and with no promotion path, since the
    stale leaf stays behind."""
    role_of, _ = _resolvers(_Mnembook(channel=None))
    assert role_of(BOOK, WRITER) is None
    assert role_of(BOOK, READER) is None


def test_an_unreadable_acl_degrades_to_no_role():
    role_of, _ = _resolvers(_Mnembook(raises=True))
    assert role_of(BOOK, WRITER) is None


def test_project_resolves_from_the_ledger_and_is_cached_across_deliveries():
    """The no-argument `list_book_registrations()` is the O(all-registrations) branch (every record in the
    ledger, decrypted). It ran per delivery inside a request; it is cached now — a hit costs no scan."""
    custody = _Custody([{"book_uuid": BOOK, "project_uuid": PROJ},
                        {"book_uuid": "c0000000-2222-4000-8000-000000000000", "project_uuid": "other"}])
    _, project_uuid_of = _resolvers(custody=custody)
    assert project_uuid_of(BOOK) == PROJ
    assert custody.calls == 1
    for _ in range(5):
        assert project_uuid_of(BOOK) == PROJ
    assert custody.calls == 1, "a cached hit must not rescan the ledger"
    # a DIFFERENT book already in the same scan is served from the same cache
    assert project_uuid_of("c0000000-2222-4000-8000-000000000000") == "other"
    assert custody.calls == 1


def test_a_book_registered_after_the_scan_is_still_found_a_miss_rebuilds():
    custody = _Custody([])
    _, project_uuid_of = _resolvers(custody=custody)
    assert project_uuid_of(BOOK) is None and custody.calls == 1
    custody.records.append({"book_uuid": BOOK, "project_uuid": PROJ})
    assert project_uuid_of(BOOK) == PROJ, "a miss must rebuild, else a late registration is never labelled"


def test_no_custody_ledger_and_an_unreadable_one_both_degrade_to_no_project():
    _, none_configured = _resolvers(custody=None)
    assert none_configured(BOOK) is None
    custody = _Custody([], raises=True)
    _, unreadable = _resolvers(custody=custody)
    try:
        unreadable(BOOK)
    except RuntimeError:
        pass          # the deliverer's `_leaf_path` catches + LOGS it, then falls back to flat
    else:
        raise AssertionError("an unreadable ledger must not be silently swallowed here")

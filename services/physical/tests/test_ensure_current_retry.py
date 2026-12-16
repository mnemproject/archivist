"""A FAILED freshen must not latch `_ensured`. `_ensure_current` runs once per session; the flag used
to be set BEFORE the chain-root load, so a store that raised during `load(anchored)` (observed live: a
GCS 403 on the mnemchain-testnet autoapprover while the runtime SA lacked bucket access) left the flag
latched — every later read in the process skipped the freshen and degraded to `NotInTree: book is empty
(nothing filed yet)`, masking the real error and staying blind even AFTER the bucket access was fixed.
The fix clears the flag when the freshen raises, so the next call retries and succeeds once the store
recovers — while a brand-new book (nothing to load) still marks ensured and never re-probes per put."""
import pytest

from _invkit import ChainedMnembook, make_book

NOW = "2026-07-18T12:00:00Z"


class _FlakyBackend:
    """Wraps the real LocalDirBackend; while `failing`, every read-side touch raises — the cloud-store
    permission failure (a GCS 403) as the content plane sees it. Writes pass through untouched."""

    def __init__(self, inner):
        self.inner = inner
        self.failing = False

    def exists(self, kuri):
        if self.failing:
            raise PermissionError(f"403 GET {kuri}: caller lacks storage.objects.get")
        return self.inner.exists(kuri)

    def read(self, kuri):
        if self.failing:
            raise PermissionError(f"403 GET {kuri}: caller lacks storage.objects.get")
        return self.inner.read(kuri)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_a_failed_freshen_is_retried_once_the_store_recovers(tmp_path):
    shared = ChainedMnembook()
    content = tmp_path / "content"

    # a writer files + anchors — the chain root now points at real content
    writer = make_book(content, mnembook=shared)
    _kuri, path = writer.file_conversation("c-1", "hello from the anchored book", signer="cust",
                                           committed_at=NOW, date=NOW[:10])

    # a FRESH cross-machine reader (no local projection): its first freshen must load the chain root,
    # but the store denies every read — the live 403 window
    reader = make_book(content, mnembook=shared)
    flaky = _FlakyBackend(reader.archiver.store.backend)
    reader.archiver.store.backend = flaky
    flaky.failing = True

    # the REAL error surfaces (not a masked NotInTree)
    with pytest.raises(PermissionError):
        reader.read_conversation(path)

    # the store recovers (the SA got its bucket grant); the SAME long-lived instance must retry the
    # freshen and see the full anchored book — pre-fix this raised NotInTree("book is empty") forever
    flaky.failing = False
    assert reader.read_conversation(path) == "hello from the anchored book"


def test_a_brand_new_book_still_marks_ensured_without_a_root_to_load(tmp_path):
    """The fast path the set-first ordering protected: a brand-new book (no projection, no anchored
    root) freshens ONCE and never re-probes — a completed no-op freshen is still remembered."""
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook())
    inv._ensure_current()
    assert inv._ensured is True

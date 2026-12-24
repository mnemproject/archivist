"""Blobs a design's calls have read already, kept in this process.

Every call of a design reads the whole ledger from its anchored root, and a design is dozens of calls. A blob is named by
the hash of its bytes, so the copy of one never goes stale: only blobs are kept, as they are stored (sealed), under the book
they were read from. What the chain says (the root, the seats, the parents) is never here, nor whether a blob is still
stored (`exists`, which the check after every write asks): those are asked every time. `ContentStore.get` hashes what it is
given again, so a wrong copy is never used."""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any

#: what is kept at most, and the largest blob kept: the ledger's records and folders are small
MOST_BYTES, MOST_EACH = 128 * 1024 * 1024, 512 * 1024


class Blobs:
    """The least recently used go first."""

    def __init__(self, most: int = MOST_BYTES) -> None:
        self._most, self._size, self._held, self._lock = most, 0, OrderedDict(), threading.Lock()

    def get(self, key: tuple) -> Any:
        with self._lock:
            if key in self._held:
                self._held.move_to_end(key)
            return self._held.get(key)

    def put(self, key: tuple, data: bytes) -> None:
        if len(data) > MOST_EACH:
            return
        with self._lock:
            if key in self._held:
                return
            self._held[key] = bytes(data)
            self._size += len(data)
            while self._size > self._most:
                self._size -= len(self._held.popitem(last=False)[1])


BLOBS = Blobs()


class Backend:
    """A store's backend that remembers what it read. Everything but reading goes straight through."""

    def __init__(self, backend: Any, book: str, hasher: Any, blobs: Blobs) -> None:
        self._real, self._book, self._hasher, self._blobs = backend, str(book), hasher, blobs

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def _keep(self, kuri: str, data: bytes) -> None:
        if len(data) <= MOST_EACH and self._hasher(data) == kuri:      # a damaged read is not remembered
            self._blobs.put((self._book, kuri), data)

    def read(self, kuri: str) -> bytes:
        data = self._blobs.get((self._book, kuri))
        if data is None:
            data = self._real.read(kuri)
            self._keep(kuri, data)
        return data

    def read_batch(self, kuris: Any) -> dict:
        """As every backend's: a blob that is not in the answer is the caller's to read alone."""
        kuris = list(dict.fromkeys(kuris))
        out = {k: d for k in kuris if (d := self._blobs.get((self._book, k))) is not None}
        rest, batch = [k for k in kuris if k not in out], getattr(self._real, "read_batch", None)
        for kuri, data in ((batch(rest) or {}) if rest and batch is not None else {}).items():
            self._keep(kuri, data)
            out[kuri] = data
        return out

    def prefetch(self, kuris: Any) -> int:
        """Ask leave to read only what is not here."""
        ask = getattr(self._real, "prefetch", None)
        rest = [k for k in kuris if k and self._blobs.get((self._book, k)) is None]
        return ask(rest) if ask is not None and rest else 0


def remember(book: Any, blobs: Blobs = BLOBS) -> Any:
    """`book`, opened for one call, reading through `blobs` from now on. Answers the same book."""
    store = getattr(getattr(book, "archiver", None), "store", None)
    if hasattr(store, "backend") and hasattr(store, "hasher") and not isinstance(store.backend, Backend):
        store.backend = Backend(store.backend, book.book_uuid, store.hasher, blobs)
    return book                                        # a stand-in book, or one that does already: as it was

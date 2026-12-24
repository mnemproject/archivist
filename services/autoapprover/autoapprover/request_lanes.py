"""A lane for one more request book (docs/design/request-books-post-quantum.md, RB2b): an operator's own, beside the shared
one. Every part that proves or settles an ask is built over THAT book. `OwnLanes` gives the loop the ones there are now."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any, Optional

from .execute import Executor, learn_key
from .processor import RequestLane
from .requester_binding import BookRequesterBinding, RequesterUnbound
from .state import SqliteBookCursorStore


def binding_for(book: Any, *, row_of: Callable[[str, str], Optional[dict]],
                verify: Callable[[str, bytes, str], bool], trusted_filers: Iterable[str]) -> BookRequesterBinding:
    """Who filed an ask in `book`, proven from that book's index rows (`row_of(book_uuid, path)`) and signed commits."""
    return BookRequesterBinding(book, index_row=lambda path: row_of(book.book_uuid, path), verify=verify,
                                trusted_filers=trusted_filers)


def own_lane(book: Any, *, shared: Executor, row_of: Callable[[str, str], Optional[dict]],
             verify: Callable[[str, bytes, str], bool], custodian: str,
             cursor_db_path: str) -> RequestLane:
    """The lane of one operator's own request book. Keep it for as long as the book is listed: it holds a connection.
    Beside the operator, only the `custodian` may file in it: the ingress drains file in the shared book."""
    bind = binding_for(book, row_of=row_of, verify=verify, trusted_filers=(custodian,))
    return RequestLane(book, shared.for_book(book, bind_requester=bind),
                       SqliteBookCursorStore(cursor_db_path, book.book_uuid))


class _Unopened:
    """A listed book that could not be opened. Reading it fails, so the cycle reports THIS book and runs the others; its
    uuid still counts as a request book's."""

    def __init__(self, uuid: str, why: Exception) -> None:
        self.book_uuid, self._why = uuid, why

    def refresh(self) -> None:
        raise self._why


def _of_a_rotated_seat(_request: dict) -> str:
    raise RequesterUnbound("this request book is of an operator whose address was rotated: an ask in it may come from the "
                           "old key")


class OwnLanes:
    """The loop's `more_lanes`: a lane for each operator's own request book, listed again every cycle from the custodian's
    ch1 (`books()`; a failed read raises, and the loop says so and runs the shared book alone).

    A lane is kept while its book is listed with the same channel and state: it holds the tree already read and a cursor
    connection. A book made since the start is opened with the key another hand saved to the keyring file. A `rotated`
    operator's book is still read, so its asks are seen, but none is carried
    out: a person decides, or a reject rule declines it. A lane keeps the key it opened with: restart after re-keying a book."""

    def __init__(self, *, books: Callable[[], list], open_book: Callable[[str, int], Any], stack: Any,
                 shared: Executor, row_of: Callable[[str, str], Optional[dict]],
                 verify: Callable[[str, bytes, str], bool], custodian: str, cursor_db_path: str,
                 keyring_path: Optional[str] = None) -> None:
        self._books, self._open_book, self._stack, self._keyring_path = books, open_book, stack, keyring_path
        self._shared, self._cursor_db_path = shared, cursor_db_path
        self._proof = {"row_of": row_of, "verify": verify, "custodian": custodian}
        self._kept: dict = {}                                    # (uuid, channel, state) -> its lane

    def __call__(self) -> list:
        kept, out = {}, []
        for b in self._books():
            as_listed = (b["uuid"], b["channel"], b["state"])
            lane = self._kept.get(as_listed)
            if lane is None:
                try:
                    lane = self._lane(*as_listed)
                except Exception as exc:  # noqa: BLE001 — this book waits; it is tried again next cycle
                    out.append(RequestLane(_Unopened(b["uuid"], exc), self._shared, None))
                    continue
            kept[as_listed] = lane
            out.append(lane)
        self._kept = kept
        return out

    def _lane(self, uuid: str, channel: int, state: str) -> RequestLane:
        learn_key(self._stack, uuid, self._keyring_path)
        book = self._open_book(uuid, channel)
        lane = own_lane(book, shared=self._shared, cursor_db_path=self._cursor_db_path, **self._proof)
        if state == "active":
            return lane
        return RequestLane(book, self._shared.for_book(book, bind_requester=_of_a_rotated_seat), lane.cursor_store)

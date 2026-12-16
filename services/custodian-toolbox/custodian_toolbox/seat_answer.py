"""The `seat_answer` record (SR1 of docs/design/seat-answer-resend.md): keep the answer to a seat, in the
custodian's own book, so a lost Packet 2 can be sent again.

WHAT IS HERE, AND WHAT IS NOT. This module is the settled, offline-testable part: the record's shape (a
book-local yType), its path, the two records (the coordinates filed the moment the book is provisioned, the
answer filed with the seat), the relay-token rule, and a `SeatAnswerStore` over anything that behaves like a
`content.Databook`. It is NOT wired into `join_accept` yet. Three questions in the design belong to the person
first (design section 11, Q1-Q3); each is marked below where the code depends on it:

  Q1  WHERE it lives. `SEAT_ANSWER_FOLDER` is the design's recommended place (the custodian's ch1 book,
      `/seat-answers/<aa>/<bb>/<request_uuid>.yobj`). `path-authority` has not approved it. The folder is ONE
      constant, and `seat_answer_path` is the only function that forms the path, so changing the answer is a
      one-line edit.
  Q2  RETENTION. Nothing here deletes a record. `retire` exists as a mechanism; WHEN it runs is not decided.
  Q3  THE RELAY TOKEN. The design recommends leaving it OUT of the record, so `strip_relay_token` replaces it
      with the marker `"rederive"` and the record can never hold a usable bearer token. If the person decides
      to store it, that is a change to this one function.

Nothing here reads or prints a key. A Packet 2 keyring entry is SEALED to the joiner's enc_key (only their
private key opens it), so the record holds no plain key; the book's raw content key is never in it.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional
from uuid import uuid5, UUID

SEAT_ANSWER_YTYPE = "/ytypes/seat_answer/"
# Q1 (UNAPPROVED): the design's recommended home. One constant; `seat_answer_path` is the only user.
SEAT_ANSWER_FOLDER = "/seat-answers"
RELAY_TOKEN_MARKER = "rederive"
STATUS_PROVISIONED = "provisioned"      # only the coordinates are known (a seat that died after step 3)
STATUS_ANSWERED = "answered"            # the whole Packet 2 is kept
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_NAMESPACE = UUID("6f0a3a0e-5a43-5b1c-9e0b-4d6f7a1c2b55")   # a fixed namespace: one record per request


def seat_answer_path(request_uuid: str) -> str:
    """`/seat-answers/<aa>/<bb>/<request_uuid>.yobj`, sharded by the request uuid (already uniform hex), not by
    date: the lookup key is the request."""
    u = str(request_uuid).lower()
    if not _UUID_RE.match(u):
        raise ValueError("seat_answer needs the request's uuid (the join_request uuid)")
    h = u.replace("-", "")
    return f"{SEAT_ANSWER_FOLDER}/{h[0:2]}/{h[2:4]}/{u}.yobj"


def seat_answer_uuid(request_uuid: str) -> str:
    """Deterministic in the request, so a second filing supersedes the first in place."""
    return str(uuid5(_NAMESPACE, f"seat-answer:{str(request_uuid).lower()}"))


SEAT_ANSWER_LOCAL_TYPE: dict = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
    "$version": "1.0.0",
    "$role": "type-definition",
    "name": "seat_answer",
    "label": "Seat Answer",
    "description": (
        "What a custodian keeps about the answer to one seat, so a lost answer can be sent again. ONE record per "
        "join request. status `provisioned` holds only the new book's coordinates (the seat died before it could "
        "answer); `answered` also holds Packet 2 with the relay token LEFT OUT (the marker `rederive`: the "
        "toolbox makes the token again from its own secret). Packet 2's keyring entries are sealed to the "
        "joiner's key; nothing in this record opens without it. `delivered` is set once the intake has taken the "
        "answer. Book-local (no global schema)."),
    "kind": "concrete",
    "final": False,
    "singleton": False,
    "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {
        "type": "object",
        "properties": {
            "request_uuid": {"type": "string", "description": "The join_request uuid this answers."},
            "joiner": {"type": "string", "description": "The joiner's ss58 address."},
            "deployment": {"type": "string", "description": "The deployment's name."},
            "status": {"type": "string", "x:enum": [STATUS_PROVISIONED, STATUS_ANSWERED],
                       "description": "provisioned = coordinates only; answered = Packet 2 kept too."},
            "book": {"type": "object",
                     "description": "The joiner's new principal book: {channel_id, book_uuid}.",
                     "properties": {"channel_id": {"type": "integer"}, "book_uuid": {"type": "string"}},
                     "required": ["channel_id", "book_uuid"]},
            "join_response": {"type": "object",
                              "description": "Packet 2 as built, relay_token replaced by the marker `rederive`."},
            "built_at": {"type": "string", "description": "ISO datetime the answer was built."},
            "preview_digest": {"type": "string", "description": "The digest of the preview the custodian approved."},
            "delivered": {"type": "object", "description": "Set once the intake took the answer: {at}.",
                          "properties": {"at": {"type": "string"}}, "required": ["at"]},
        },
        "required": ["request_uuid", "joiner", "deployment", "status", "book"],
    },
}


def strip_relay_token(join_response: dict) -> dict:
    """A copy of Packet 2 that can never carry a usable relay token (Q3): the bearer token is replaced by the
    marker, an absent token stays absent. The input is not changed."""
    out = copy.deepcopy(join_response)
    if out.get("relay_token"):
        out["relay_token"] = RELAY_TOKEN_MARKER
    else:
        out.pop("relay_token", None)
    return out


def _base(request_uuid: str, joiner: str, deployment: str, status: str, book: dict) -> dict:
    if not joiner or not deployment:
        raise ValueError("seat_answer needs the joiner and the deployment")
    try:
        cid, buuid = int(book["channel_id"]), str(book["book_uuid"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("seat_answer needs the book's {channel_id, book_uuid}") from None
    if cid <= 0 or not buuid:
        raise ValueError("seat_answer needs a real book (channel_id > 0)")
    return {"ytype": SEAT_ANSWER_YTYPE, "ytype_label": "SeatAnswer",
            "name": f"seat-answer-{str(request_uuid)[:8]}",
            "label": f"seat answer ({status})",
            "description": f"the answer to join request {str(request_uuid)[:8]}… [{status}]",
            "uuid": seat_answer_uuid(request_uuid), "graph": [],
            "request_uuid": str(request_uuid).lower(), "joiner": joiner, "deployment": deployment,
            "status": status, "book": {"channel_id": cid, "book_uuid": buuid}}


def build_coordinates_record(request_uuid: str, joiner: str, deployment: str, book: dict) -> dict:
    """The record filed the moment the book is provisioned: the one fact that stops a double provision."""
    return _base(request_uuid, joiner, deployment, STATUS_PROVISIONED, book)


def build_answer_record(request_uuid: str, joiner: str, deployment: str, book: dict, join_response: dict, *,
                        built_at: str, preview_digest: Optional[str] = None) -> dict:
    """The record filed with the seat: coordinates plus Packet 2 (relay token left out)."""
    if not built_at or len(built_at) < 10:
        raise ValueError("seat_answer built_at is an ISO datetime")
    obj = _base(request_uuid, joiner, deployment, STATUS_ANSWERED, book)
    obj["join_response"] = strip_relay_token(join_response)
    obj["built_at"] = built_at
    if preview_digest:
        obj["preview_digest"] = preview_digest
    return obj


class SeatAnswerStore:
    """Reads and writes the records over a `content.Databook`-shaped `book` (the custodian's book, opened with
    its own key): `define_type(doc, signer=, if_absent=)`, `file_record(yobj, path, signer=, ytype=)`,
    `has_path`, `read_record`, `unfile_records`. Writes batch: nothing here anchors, the caller anchors once
    with the rest of the seat (design 7.3)."""

    def __init__(self, book: Any, *, signer: Any) -> None:
        self._book, self._signer = book, signer

    def _file(self, record: dict) -> str:
        self._book.define_type(SEAT_ANSWER_LOCAL_TYPE, signer=self._signer, if_absent=True)
        kuri, _path = self._book.file_record(record, seat_answer_path(record["request_uuid"]),
                                             signer=self._signer, ytype=SEAT_ANSWER_YTYPE)
        return kuri

    def file_coordinates(self, request_uuid: str, joiner: str, deployment: str, book: dict) -> str:
        """File the coordinates. Never downgrades: when the answer is already kept, nothing is written."""
        cur = self.read(request_uuid)
        if cur and cur.get("status") == STATUS_ANSWERED:
            return ""
        return self._file(build_coordinates_record(request_uuid, joiner, deployment, book))

    def file_answer(self, request_uuid: str, joiner: str, deployment: str, book: dict, join_response: dict, *,
                    built_at: str, preview_digest: Optional[str] = None) -> str:
        """File the whole answer. A `delivered` mark already on the record is kept."""
        rec = build_answer_record(request_uuid, joiner, deployment, book, join_response, built_at=built_at,
                                  preview_digest=preview_digest)
        cur = self.read(request_uuid)
        if cur and cur.get("delivered"):
            rec["delivered"] = cur["delivered"]
        return self._file(rec)

    def read(self, request_uuid: str) -> Optional[dict]:
        """The kept record, or None ONLY when the book has no record at that path. A record that is there and
        cannot be read (a damaged leaf, a key that does not open it, a store error) RAISES: reading it as "absent"
        would let `file_coordinates` overwrite a kept answer with a coordinates-only record."""
        path = seat_answer_path(request_uuid)
        # LOAD FIRST: a Databook from `Stack.open_book` answers has_path / read_record from memory, which is empty
        # until it is loaded to the anchored root, so an unloaded book would read a kept answer as absent. Use
        # `_ensure_current`, NOT `refresh()`: refresh reloads and would drop records filed but not yet anchored in
        # the same batch.
        ensure = getattr(self._book, "_ensure_current", None)
        if callable(ensure):
            ensure()
        if not self._book.has_path(path):
            return None
        return self._book.read_record(path)

    def mark_delivered(self, request_uuid: str, *, at: str) -> bool:
        """Set `delivered` on a kept answer. False when there is no answer to mark (coordinates only, or none)."""
        cur = self.read(request_uuid)
        if not cur or cur.get("status") != STATUS_ANSWERED:
            return False
        if cur.get("delivered"):
            return True
        cur["delivered"] = {"at": at}
        self._file(cur)
        return True

    def retire(self, request_uuid: str) -> bool:
        """Unfile the record (the retention sweep's act; WHEN it runs is Q2, the person's)."""
        path = seat_answer_path(request_uuid)
        if not self._book.has_path(path):
            return False
        self._book.unfile_records([path])
        return True

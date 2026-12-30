"""A deployed service's own identity: one key and one data book, given by the deploy that needs them.

THE KEY is an environment setting of the service's own Cloud Run service, `MNEM_SERVICE_KEY` (Vignesh, 2026-12-30). It is made
here, right before the deploy, and goes to gcloud in a private file that is deleted at once: never on a command line, in a build,
an image, a log, a record or an answer. The value carries a mark (`mnem-service-key:`), so that what gcloud prints of a service
can be scrubbed of it in one place (`scrub`, which the deploy tools' own runners do). WHO CAN READ IT: whoever may view the
services of the Google project. Google's activity log may hold it too, for 400 days, and nobody can remove it there. That is
accepted for a key that writes and reads one book. The services themselves all run as one account that holds no right at all,
which is what keeps them from reading each other's settings (`arann.gcpdoctor` checks it).

THE BOOK CARD, `MNEM_SERVICE_BOOK`, is what the service needs to save: the book, the archive's addresses, and two secrets SEALED
to the service's own key (post-quantum hybrid): the content key of that one book, and its token for the relay.

WHAT THE HAND REMEMBERS IS ON THE SERVICE. The address is worked out from the live key, and the card names the book and the code
the service is built from. The inventory record keeps the public address, the book and a stop as well (`secrets_ref`), whatever its status,
for a service somebody deleted. A stop is written on the record first and on the card after. A deploy that overlaps it reads the
card again from the live service before and after it seats its key, puts the mark on a record it filed itself (`settle`), and cannot
file over a record another hand changed meanwhile: the ledger refuses that.

THE ORDER IS THE SAFETY: the book, the build, the deploy with the key, and ONLY THEN, for the key that is read back from the live
service, the seat and the balance. A key whose deploy never landed was never seated, so it opens nothing, and the next try makes
another. A key this service had before is taken off the book before the new one is made, and looked for again after
(`_unseat_others`). So asked again after a failure at any point, one key can write, and there is one book.

WHAT THE SERVICE MAY DO: write and read its one data book. It is seated nowhere else: not on the request book, unlike a
person or an agent who joins (`service_seat.seat_service_identity`), whose key opens every operator's requests.

WHO SIGNS: SUDO adds the address to the scribe set and sends the starting balance (`scribe_add`, `fund`; parked for the
Archivist where sudo is parked, and the same request finishes after it is signed). THE CUSTODIAN makes the book and seats
the address on it.
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Optional

from .tools import service_keys as sk

#: the two settings. `apps/starter-fastapi/book.py` reads them, `physical.cloudrun_live` leaves them out of every spec
KEY, CARD = "MNEM_SERVICE_KEY", "MNEM_SERVICE_BOOK"
MARK = "mnem-service-key:"
#: how a record names a key it does not hold
REF = f"setting:{KEY};address="
STOPPED = ";stopped"                                        # after the address, on a record whose service was stopped

MAI = 10**12
#: the first balance (plan D2), and what a later deploy makes sure is there
START_BALANCE = 5 * MAI
LOW_BALANCE = MAI
#: a book per service, for ever: the same service asks `create_book` with the same id, which then finds the book it made
_BOOK_NS = uuid.UUID("6f1d3f0a-6a52-5d0e-9a39-0d6a1b1f7c55")
_MARKED = re.compile(re.escape(MARK) + r"0x[0-9a-fA-F]{64}")
_KEYLIKE = re.compile(r"0x[0-9a-fA-F]{64}")


class ServiceIdentityRefused(ValueError):
    """The service cannot be given an identity as asked. What was already made stays, and the same request finds it."""


class ServiceIdentityFailed(RuntimeError):
    """A part failed on the way; the same request run again goes on from there."""


def scrub(text: str) -> str:
    """What gcloud printed, without any service's key. The setting stays, so a reader still sees that it is there."""
    return _MARKED.sub(MARK + "<hidden>", text or "")


def refuse_own_settings(*asked: Optional[dict]) -> None:
    """No ask and no spec sets a service's key or card. The whole text is looked at, since gcloud reads a list out of it."""
    for pairs in asked:
        for name, value in (pairs or {}).items():
            for own in (KEY, CARD):
                if own in str(name) or own in str(value):
                    raise ServiceIdentityRefused(f"{own} is given to a service by its deploy, and never by an ask. Refused")


class Settings(dict):
    """Settings on their way to gcloud. Printed, it names them and shows no value."""

    def __repr__(self) -> str:
        return f"<settings {sorted(self)}>"


def run_with_settings(runner: Callable[[list], Any], argv: list, env: dict) -> Any:
    """`runner(argv)` with `env` merged into the service's settings, given in a file only this process can read. gcloud's own log
    would write the values down: the live runners switch that log off."""
    fd, path = tempfile.mkstemp(prefix="settings-", suffix=".json")           # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:                        # JSON is YAML
            json.dump({"--update-env-vars": {k: str(v) for k, v in env.items()}}, f)
        return runner([*argv, "--flags-file", path])
    finally:
        os.unlink(path)


@dataclass
class Own:
    """What a service has now, as read from its live settings. The key itself is in none of the printed fields."""
    service: str
    region: str
    live: bool = False
    address: Optional[str] = None
    card: dict = field(default_factory=dict)
    seed: Optional[bytes] = field(default=None, repr=False)

    @property
    def stopped(self) -> bool:
        return self.card.get("stopped") is True

    @property
    def book(self) -> Optional[str]:
        return self.card.get("book_uuid")



def _last(text: str, rc: Any) -> str:
    return _KEYLIKE.sub("<removed>", (str(text or "").strip().splitlines() or [f"exit {rc}"])[-1])[:300]


def _address_of(seed: bytes) -> str:
    from substrateinterface import Keypair  # noqa: PLC0415 — live-only, lazy
    return Keypair.create_from_seed(seed.decode()).ss58_address


def _sealed(secret: bytes, seed: bytes, context: bytes) -> dict:
    from content.keywrap import WRAP_SCHEME_V2, derive_recipient_keypair_v2, seal_key_to_v2  # noqa: PLC0415
    _private, public = derive_recipient_keypair_v2(bytes.fromhex(seed.decode()[2:]))
    return {"scheme": WRAP_SCHEME_V2, "sealed_b64": base64.b64encode(seal_key_to_v2(secret, public, context=context)).decode()}


def relay_context(address: str) -> bytes:
    """What the relay token in a card is bound to. `apps/starter-fastapi/book.py` opens it with the same."""
    return f"mnem-relay-token:{address}".encode()


def _env_of(spec: Any) -> dict:
    """The plain settings in a service's or a revision's pod spec."""
    return {e["name"]: e["value"] for c in (spec or {}).get("containers") or [] for e in c.get("env") or []
            if e.get("name") in (KEY, CARD) and isinstance(e.get("value"), str)}


class ServiceIdentity:
    """The seam `deploy_service` is given (never by an ask). `find`, `held` and `describe` only read; `book`, `settings` and
    `settle` are the parts of a deploy; `stop` takes access away. `probe(argv) -> (rc, stdout, stderr)` and `runner` see gcloud's
    answers as they are, so nothing of them but what is picked out here may go on."""

    def __init__(self, *, ctx: Any, project: str, probe: Callable[[list], tuple], runner: Callable[[list], Any],
                 records: Callable[[], Iterable[dict]], registrations: Callable[[], tuple], urls: dict,
                 relay_secret: Callable[[], str], refile: Callable[[dict], Any], keygen: sk.KeyGen = sk.default_keygen,
                 create_book: Optional[Callable[..., dict]] = None):
        self.ctx, self.project, self.probe, self.runner, self.keygen = ctx, project, probe, runner, keygen
        self.records, self.registrations = records, registrations
        self.urls, self.relay_secret, self.refile, self._create_book = dict(urls), relay_secret, refile, create_book

    # ---- what is there ----

    def _json(self, *argv: str) -> Any:
        """gcloud's answer, or None for a service that is not there. Anything unclear raises: read as "no key yet", it would
        have a second one made."""
        from .tools.deploy import _is_not_found  # noqa: PLC0415 — call-time (cycle)
        rc, out, err = self.probe(["gcloud", "run", *argv, "--project", self.project, "--quiet", "--format=json"])
        if rc != 0:
            if _is_not_found(err, ""):
                return None
            raise ServiceIdentityFailed(f"`gcloud run {argv[0]} {argv[1]}` failed: {_last(err, rc)}")
        try:
            return json.loads(out)
        except ValueError:
            pass                                          # raised below: the decoder's own error holds the whole answer
        raise ServiceIdentityFailed(f"`gcloud run {argv[0]} {argv[1]}` did not answer in JSON")

    def read(self, service: str, region: str, *, whole: bool = True) -> Own:
        """`whole`: a key and a card that do not belong together are refused. A stop goes on, with the key's own address."""
        doc = self._json("services", "describe", service, "--region", region)
        own = Own(service, region, live=doc is not None)
        if doc is None:
            return own
        try:
            env = _env_of(doc["spec"]["template"]["spec"])
        except (KeyError, TypeError, AttributeError):
            raise ServiceIdentityFailed(f"the settings of {service!r} could not be read") from None
        if CARD in env:
            try:
                own.card = dict(json.loads(env[CARD]))
            except (ValueError, TypeError):
                own.card = {"service": None}
        if KEY in env:
            if not _MARKED.fullmatch(env[KEY]):
                raise ServiceIdentityRefused(f"the {KEY} of {service!r} is not a key the archive made; a person has to look")
            own.seed = env[KEY].removeprefix(MARK).encode()
            own.address = _address_of(own.seed)
        if whole and (own.card or own.seed) and (own.card.get("service") != service or (own.seed and own.card.get("address") != own.address)):
            raise ServiceIdentityRefused(f"the key and the book card of {service!r} do not belong together; a person has to look. "
                                         f"Nothing was changed")
        return own

    def _record(self, service: str) -> dict:
        """The service's record. A retired one counts as long as it names a key: that key may still have its seat."""
        return next((r for r in self.records() if service in (r.get("provider_ref"), r.get("service"))
                     and (r.get("status") != "retired" or self._address_in(r))), {})

    @staticmethod
    def _address_in(record: dict) -> Optional[str]:
        ref = str(record.get("secrets_ref") or "")
        return ref.removeprefix(REF).removesuffix(STOPPED) if ref.startswith(REF) else None

    @staticmethod
    def _stopped_in(record: dict) -> bool:
        ref = str(record.get("secrets_ref") or "")
        return ref.startswith(REF) and ref.endswith(STOPPED)

    def ref(self, service: str, address: str) -> str:
        """The record's `secrets_ref`, asked for once the deploy landed: a stop that came meanwhile stays on it."""
        return REF + address + (STOPPED if self._stopped_in(self._record(service)) else "")

    def _here(self, service: str, project: Optional[str]) -> None:
        if project != self.project:
            raise ServiceIdentityRefused(f"{service!r} is asked for in project {project!r}; services with a key run in this "
                                         f"archive's own project only")

    # ---- before anything is made ----

    def find(self, *, service: str, region: str, code_book: Optional[str], state_book: Optional[str],
             owner: Optional[str], project: Optional[str]) -> Optional[Own]:
        """What this service has, after every check that needs only reading. None: this deploy gives no identity (a ready-made
        image that never had one), and runs as it did before."""
        self._here(service, project)
        own, record = self.read(service, region), self._record(service)
        has = own.book or (record.get("state_book") if self._address_in(record) else None)
        if not code_book:
            if has or own.seed:
                raise ServiceIdentityRefused(f"{service!r} has a key of its own, which is given only to what is built from its code "
                                             f"book; this ask names none")
            if state_book:
                raise ServiceIdentityRefused("a data book is for a service built from a code book; this ask names none")
            return None
        self._refuse_stopped(own, record)
        if not owner:
            raise ServiceIdentityRefused("the ask names no owner, so nobody could read the service's data book")
        self._same_code(service, own.card.get("code_book") or (record.get("code_book") if has else None), code_book)
        mb = self._raw().mnembook
        if has and owner not in mb.channel_actants(self._channel_of(has)):
            raise ServiceIdentityRefused(f"{service!r} saves into {has}, which {owner} cannot write in, so they cannot put other "
                                         f"code under its key. Deploy under a new name")
        if not self.relay_secret():
            raise ServiceIdentityFailed("this hand has no relay secret, so it can make no service a way to save")
        has = has or record.get("state_book")
        if has and state_book and state_book != has:
            raise ServiceIdentityRefused(f"{service!r} already has its data book ({has}); a second one is refused")
        named = state_book or has
        if named and not own.book:
            self._named_book(service, named, code_book, owner)
        elif not named:
            home, code = self._home_of(code_book), self._registered(code_book)
            if not home.get("owning_project") and not any(      # a project's members are `create_book`'s own check
                    owner in mb.channel_actants(int(code[k])) for k in ("channel_id", "namespace_channel") if code.get(k)):
                raise ServiceIdentityRefused(f"{owner} can write neither in code book {code_book} nor in its namespace, so no "
                                             f"data book is made there for them")
            if not mb.principal_channel_of(owner):
                # `create_book` would then add them to the chain with sudo, half way through making the book
                raise ServiceIdentityRefused(f"{owner} has not finished joining this archive (no book of their own), so no "
                                             f"data book can be made for them")
        return own

    def _refuse_stopped(self, own: Own, record: dict) -> None:
        if own.stopped or self._stopped_in(record):
            raise ServiceIdentityRefused(f"the access of {own.service!r} was stopped, and a stopped service is not started again "
                                         f"under its name. Deploy it under a new name")

    @staticmethod
    def _same_code(service: str, has: Optional[str], code_book: Optional[str]) -> None:
        """Whoever deploys under a service's name gets its key and its data book, so the name goes with its code book."""
        if has and has != code_book:
            raise ServiceIdentityRefused(f"{service!r} is built from code book {has}, and its key and data book are not given to "
                                         f"other code ({code_book}). Deploy that under a new name")

    def held(self, service: str, region: str, code_book: Optional[str], project: Optional[str]) -> Optional[tuple]:
        """`(address, data book)` of a service deployed from a spec, when it has or had a key. That deploy leaves both settings as
        they are, and its record must go on naming the key, also of a service somebody deleted."""
        self._here(service, project)
        own, record = self.read(service, region), self._record(service)
        address = own.address or self._address_in(record)
        self._refuse_stopped(own, record)
        if address or own.card:
            self._same_code(service, own.card.get("code_book") or record.get("code_book"), code_book)
        return (address, own.book or record.get("state_book")) if address else None

    def describe(self, service: str, region: str, *, state_book: Optional[str] = None) -> dict:
        """For the person who approves: what this service has, what an approval would still make, and the most it would send.
        `state_book`: the book the ask names, for a service that has none yet. Reads only."""
        own, record = self.read(service, region), self._record(service)
        book, stopped = own.book or record.get("state_book"), own.stopped or self._stopped_in(record)
        address, named = own.address or own.card.get("address"), book or state_book
        name = (self._registered(named) or {}).get("name") if named else None     # a book nobody named carries its own id
        first = not (own.address and own.book and own.address in self._raw().mnembook.channel_actants(self._channel_of(own.book)))
        return {"address": address, "data_book": book, "data_channel": own.card.get("channel"), "stopped": stopped,
                "named_book": state_book if state_book and not book else None, "book_name": name if name != named else None,
                "will_send": "0" if stopped else str(self._least(first)), "first": first,
                "will_make": [what for what, there in (("key", own.seed), ("data_book", book)) if not there and not stopped]}

    # ---- the data book ----

    def _channel_of(self, book: str) -> int:
        channel = self._raw().mnembook.channel_for_book(book)
        if channel is None:
            raise ServiceIdentityRefused(f"the chain does not hold data book {book}")
        return int(channel)

    def _registered(self, book: str) -> Optional[dict]:
        _ns, books = self.registrations()
        return next((b for b in books if b.get("book_uuid") == book and (b.get("status") or "active") == "active"), None)

    def _home_of(self, code_book: Optional[str]) -> dict:
        """`create_book`'s words for where the service's code book lives; its data book is made there too."""
        reg = self._registered(code_book) if code_book else None
        if reg is None:
            raise ServiceIdentityRefused(f"code book {code_book!r} is not on this archive's list of books, so there is no "
                                         f"project or namespace to make the data book in")
        out: dict = {}
        if reg.get("namespace_channel") is not None:
            namespaces, _books = self.registrations()
            path = next((n.get("path") for n in namespaces if str(n.get("channel_id")) == str(reg["namespace_channel"])
                         and (n.get("status") or "active") == "active"), None)
            if not path:
                raise ServiceIdentityRefused(f"the namespace of code book {code_book} (channel {reg['namespace_channel']}) is "
                                             f"not on this archive's list")
            out["namespace"] = path
        if reg.get("project_id") and not (out and self._projectless(reg["project_id"])):
            out["owning_project"] = reg["project_id"]
        if not out:
            raise ServiceIdentityRefused(f"code book {code_book} is in no project and no namespace")
        return out

    @staticmethod
    def _projectless(project_id: str) -> bool:
        from physical.app_registry import SYSTEM_APPS  # noqa: PLC0415
        return project_id in SYSTEM_APPS

    def _raw(self) -> Any:
        stack = getattr(self.ctx.stack, "raw", self.ctx.stack)
        return stack() if callable(stack) else stack

    def _named_book(self, service: str, book: str, code_book: Optional[str], owner: str) -> int:
        """The channel of a book the ask names, or why it is refused: it is the owner's own, beside the service's code, and
        no other service's."""
        from .tools.governance import _book_role, _never_granted  # noqa: PLC0415 — call-time (cycle)
        reg = self._registered(book)
        if reg is None or not reg.get("channel_id"):
            raise ServiceIdentityRefused(f"data book {book!r} is not on this archive's list of books")
        ch = int(reg["channel_id"])
        if (reg.get("role") or _book_role(reg.get("purpose"))) == "repo" or book == code_book:
            raise ServiceIdentityRefused(f"{book} holds code; a service saves into a data book")
        code = self._registered(code_book) if code_book else None
        same = code is not None and all(code.get(k) == reg.get(k) for k in ("project_id", "namespace_channel"))
        if not same or self._projectless(str(reg.get("project_id") or "")) and reg.get("namespace_channel") is None:
            raise ServiceIdentityRefused(f"data book {book} is not in the same project and namespace as the service's code")
        taken = next((r.get("provider_ref") for r in self.records() if r.get("state_book") == book
                      and r.get("provider_ref") != service
                      and (r.get("status") != "retired" or self._address_in(r) and not self._stopped_in(r))), None)
        if taken:
            raise ServiceIdentityRefused(f"data book {book} is already the book of the service {taken!r}")
        raw = self._raw()
        on_chain = raw.mnembook.channel_for_book(book)
        if on_chain is None or int(on_chain) != ch:
            raise ServiceIdentityRefused(f"the chain does not hold {book} on channel {ch}")
        why = _never_granted(raw, target=book, channel_id=ch, request_book="", request_channel=None,
                             signer=self.ctx.signer, writer=True, ctx=self.ctx)
        if why:
            raise ServiceIdentityRefused(f"data book {book} {why}")
        if owner not in raw.mnembook.channel_actants(ch):
            raise ServiceIdentityRefused(f"{owner} cannot write in {book}, so they cannot let a service write in it")
        return ch

    # ---- the parts of a deploy, in their order ----

    def book(self, own: Own, *, code_book: str, state_book: Optional[str], owner: str,
             committed_at: Optional[str] = None) -> tuple:
        """`(book, channel)` of its one data book: the one it has, the one the ask names, or a new one beside its code."""
        if own.book:
            return own.book, self._channel_of(own.book)
        named = state_book or self._record(own.service).get("state_book")
        if named:
            return named, self._named_book(own.service, named, code_book, owner)
        make = self._create_book
        if make is None:
            from .tools.governance import create_book as make  # noqa: PLC0415 — call-time (cycle)
        out = make(self.ctx, requester=owner, configurator=self.ctx.signer.ss58_address, purpose="data",
                   request_uuid=str(uuid.uuid5(_BOOK_NS, f"{self.project}/{own.service}")), committed_at=committed_at,
                   deliver=getattr(self.ctx, "deliver", None), **self._home_of(code_book))
        if not out.get("book"):
            raise ServiceIdentityRefused(f"the service's data book was not made: {out.get('reason')}")
        return out["book"]["book_uuid"], int(out["book"]["channel_id"])

    def settings(self, own: Own, *, code_book: str, book: str, channel: int, owner: str) -> tuple:
        """`(address, the settings to deploy with)`, right before the deploy. The live service is looked at again, so a key it
        got since `find` stays its key; the key goes along only when it is new. Then an older one loses its seat FIRST: the
        record, which may be all that names it, is written over by this deploy."""
        now = self.read(own.service, own.region)
        self._refuse_stopped(now, self._record(own.service))
        self._same_code(own.service, now.card.get("code_book"), code_book)
        if now.book not in (None, book):
            raise ServiceIdentityFailed(f"{own.service!r} got its data book ({now.book}) meanwhile; ask again")
        out, seed, address = Settings(), now.seed, now.address
        if seed is None:
            self._unseat_others(own, None, channel, owner)
            seed, address = self.keygen()
            if not re.fullmatch(rb"0x[0-9a-f]{64}", seed):
                raise ServiceIdentityFailed("a service's key is 0x and 64 hex; nothing was deployed")
            out[KEY] = MARK + seed.decode()
        out[CARD] = self._card(seed, address, service=own.service, code_book=code_book, book=book, channel=channel)
        return address, out

    def _card(self, seed: bytes, address: str, *, service: str, code_book: str, book: str, channel: int) -> str:
        from content.keygrants import _context  # noqa: PLC0415
        from content.relay_tokens import mint_operator_relay_token  # noqa: PLC0415
        raw = self._raw()
        key = raw.find_book_key(book) if hasattr(raw, "find_book_key") else raw.key_for(book)
        if not key:
            raise ServiceIdentityFailed(f"this archive does not hold the key of data book {book}")
        # no end date: a service has nobody to renew it. The seat is what lets it write, and that is what a stop removes
        token = mint_operator_relay_token(self.relay_secret(), address)
        return json.dumps({"v": 1, "service": service, "code_book": code_book, "address": address, "book_uuid": book,
                           "channel": channel, "genesis": str(raw.mnembook.genesis_hash()), **self.urls,
                           "book_key": _sealed(bytes(key), seed, _context(book)),
                           "relay_token": _sealed(token.encode(), seed, relay_context(address))}, sort_keys=True)

    def settle(self, own: Own, address: str, *, book: str, channel: int, owner: str) -> dict:
        """After the deploy landed: the key that is READ BACK from the live service gets the seat and the balance, and no other
        key this service had keeps one."""
        def is_live() -> bool:
            now = self.read(own.service, own.region)
            return now.address == address and not now.stopped and not self._stopped_in(self._record(own.service))

        def now_what() -> str:
            """Called once the key has no access: what the person can do. A stop that found no record to say so on says it there now."""
            stopped, new_name = False, f"{own.service!r} was stopped, so deploy it under a new name"
            try:
                stopped = self.read(own.service, own.region).stopped
                if stopped:
                    self._mark_record(own.service)
                stopped = stopped or self._stopped_in(self._record(own.service))
            except Exception:  # noqa: BLE001 — another hand changed the record, or it cannot be read; the service says it too
                if stopped:
                    return f"{new_name}, and run stop_service_access again: its record does not show the stop"
                return "Ask again. If a stop was asked for, run stop_service_access again: its record may not show it"
            return new_name if stopped else "Ask again"

        came = f"another deploy or a stop of {own.service!r} came in between"
        if not is_live():
            self._take_back(own.service, address, channel, None)     # a stop that broke off may have left an update's seat
            raise ServiceIdentityFailed(f"{came}, so this deploy's key was given no access. {now_what()}")
        self._unseat_others(own, address, channel, owner)
        failed: Optional[Exception] = None
        still = None
        try:
            self._seat(address, book, channel)
        except Exception as e:  # noqa: BLE001 — raised below, once it is known whether the key keeps its access
            failed = e
        finally:                        # also when seating failed half way: only a key that is surely the live one keeps a seat
            try:
                still = is_live()
            except Exception:  # noqa: BLE001, S110 — unread is not sure
                pass
            finally:
                if not still:
                    self._take_back(own.service, address, channel, failed)
        if still:
            if failed is not None:
                raise failed
            return {"address": address, "data_book": book, "data_channel": channel}
        why = f"{came}, so" if still is False else f"{own.service!r} could not be read again, so"
        kind = ServiceIdentityRefused if isinstance(failed, ValueError) else ServiceIdentityFailed
        what = f"{str(failed) or type(failed).__name__}. Then " if failed is not None else ""
        raise kind(f"{what}{why} this deploy's key has no access now. {now_what()}") from failed

    def _take_back(self, service: str, address: str, channel: int, failed: Optional[Exception]) -> None:
        try:
            self._unseat(address, channel)
        except Exception as e:  # noqa: BLE001 — said with what went wrong first, which would be lost here
            first = f"{str(failed) or type(failed).__name__}. Then " if failed is not None else ""
            raise ServiceIdentityFailed(f"{first}the access of this deploy's key could not be taken back, so {service!r} may still "
                                        f"save: {str(e) or type(e).__name__}. Ask again, or run stop_service_access again if a stop "
                                        f"was asked for") from (failed or e)

    def _unseat_others(self, own: Own, address: Optional[str], channel: int, owner: str) -> None:
        """Every key a revision of this service was ever given, and the one its record names. From the KEY, not from the card,
        so nobody's address gets here who did not hold that key."""
        for other in sorted(self._had(own) - {address, owner}):
            self._unseat(other, channel)

    def _had(self, own: Own) -> set:
        rows = self._json("revisions", "list", "--service", own.service, "--region", own.region) or []
        had = {_address_of(env[KEY].removeprefix(MARK).encode()) for env in (_env_of(r.get("spec")) for r in rows)
               if _MARKED.fullmatch(env.get(KEY, ""))}
        return (had | {self._address_in(self._record(own.service))}) - {None, self.ctx.signer.ss58_address}

    def _unseat(self, address: str, channel: int) -> None:
        """Off this one book. Nothing to do for an address that is not on it."""
        from .tools.revocation import _remove, _seats  # noqa: PLC0415 — call-time (cycle)
        mb = self._raw().mnembook
        seats = _seats(mb, address, [channel])
        if seats:
            _remove(self.ctx, mb, address, seats)
            if _seats(mb, address, [channel]):
                raise ServiceIdentityFailed(f"a key of the service ({address}) is still seated on channel {channel}; ask again")

    def _seat(self, address: str, book: str, channel: int) -> None:
        """SUDO: the scribe set, and the balance. THE CUSTODIAN: write and read on the one book. In that order: the chain
        seats nobody who is not a scribe."""
        from .tools import chain as acts  # noqa: PLC0415
        mb = self._raw().mnembook
        if mb.channel_configurator_of(channel) != getattr(self.ctx.signer, "ss58_address", None):
            raise ServiceIdentityRefused(f"channel {channel} is not the custodian's to seat anyone on")
        acts.scribe_add(self.ctx, address=address)
        acts.fund(self.ctx, address=address, plancks=self._least(address not in mb.channel_actants(channel)))
        for tier in ("listener", "actant"):                 # write last: with it the seat, and the first balance, are done
            out = acts.grant(self.ctx, channel_id=channel, address=address, tier=tier)
            if out.get("status") == "routed":
                raise ServiceIdentityRefused(out["reason"])
        elsewhere = sorted(int(c) for c in mb.channels_for_listener(address) or [] if int(c) != channel)
        if elsewhere:
            raise ServiceIdentityRefused(f"the service's address is also seated on channels {elsewhere}; it may sit on its own "
                                         f"data book only ({book})")

    def _least(self, first: bool) -> int:
        """What a deploy makes sure is on the key's balance: the first one, or the low mark of a key that is seated already."""
        from .sudo_acts import CONSOLE_FUND_CAP, parks  # noqa: PLC0415
        least = START_BALANCE if first else LOW_BALANCE
        # where sudo is parked: the most the Archivist signs for a console in one act
        return min(least, CONSOLE_FUND_CAP) if parks(getattr(self.ctx, "sudo_signer", None)) else least

    # ---- the end of it ----

    def _set(self, own: Own, card: dict, *, drop_key: bool) -> bool:
        """Put `card` on the service, and take its key away when asked. Answers from what is live afterwards: gcloud also fails
        when the settings are in and the service's code does not start with them."""
        argv = ["gcloud", "run", "services", "update", own.service, "--region", own.region, "--project", self.project, "--quiet",
                "--format=json", *(["--remove-env-vars", KEY] if drop_key else [])]
        try:
            run_with_settings(self.runner, argv, {CARD: json.dumps(card, sort_keys=True)})
        except Exception:  # noqa: BLE001 — judged below
            pass
        now = self.read(own.service, own.region, whole=False)
        return now.card == card and (now.seed is None) == drop_key

    def _mark_record(self, service: str) -> None:
        """The stop on the service's record, where it outlives the service. No record, or none that names a key: nothing to do."""
        record = self._record(service)
        if self._address_in(record) and not self._stopped_in(record):
            self.refile({**record, "secrets_ref": record["secrets_ref"] + STOPPED})
            if not self._stopped_in(self._record(service)):
                raise ServiceIdentityFailed("the record does not show it")

    def stop(self, service: str, region: str) -> dict:
        """Take the service's access away for good: it is marked as stopped (record, then card), which ends its deploys and the
        filling of its balance; its seats, and those of any key it had before, are removed on the chain; and then its key is taken
        out of its settings. One that failed is named, and the same call again finishes it: the key stays readable to the hand
        until its seats are gone. What the service saved stays, and its person still reads it."""
        from .tools.revocation import _revoke, _seats  # noqa: PLC0415 — call-time (cycle)
        own, record = self.read(service, region, whole=False), self._record(service)
        address, book = own.address or self._address_in(record), own.book or record.get("state_book")
        if not address and not own.stopped:
            raise ServiceIdentityRefused(f"{service!r} has no key of its own, so there is no access to stop")
        out: dict = {"service": service, "address": address or own.card.get("address"), "data_book": book, "removed": []}
        failed: list = []
        card = {**{k: own.card.get(k) for k in ("v", "service", "code_book", "address", "book_uuid", "channel")}, "stopped": True}

        def part(what: str, act: Callable[[], Any]) -> Any:
            try:
                return act()
            except Exception as e:  # noqa: BLE001 — named, and tried again by the same call
                failed.append(f"{what}: {type(e).__name__}: {_KEYLIKE.sub('<removed>', str(e))[:200]}")
                return None
        part("its record could not be marked as stopped", lambda: self._mark_record(service))
        if own.seed and not own.stopped and not self._set(own, card, drop_key=False):
            failed.append("its settings could not be marked as stopped")
        # AFTER the marks: a deploy that is under way gives no key a seat from here on, or takes it back
        seats = part("its seats", lambda: _revoke(self.ctx, address, deployment={}, dry_run=False)) if address else None
        if seats:
            out["removed"] = seats.get("removed")
            if seats["status"] != "done":
                failed.append(f"its seats: {seats.get('reason')}")
        channel = part("its data book", lambda: self._channel_of(book)) if book else None
        older = part("its earlier keys", lambda: self._had(own)) or set()
        everyone = sorted((older | {address}) - {None, record.get("owner"), self.ctx.signer.ss58_address})
        if channel is not None:
            for a in everyone:
                part("an earlier key", lambda a=a: self._unseat(a, channel))
        if own.seed and not failed and not self._set(own, card, drop_key=True):
            failed.append("its key could not be taken out of its settings")
        # what a deploy that overlapped may have left: the record filed over the mark, or a key seated since
        part("its record could not be marked as stopped", lambda: self._mark_record(service))
        if channel is not None and any(part("its seats", lambda a=a: _seats(self._raw().mnembook, a, [channel])) for a in everyone):
            failed.append("a deploy came in between and one of its keys is seated again")
        out["status"] = "failed" if failed else "done"
        if not self._stopped_in(self._record(service)):
            out["note"] = (f"the archive has no record of {service!r} to keep the stop on, so only the service itself says it. While it "
                           f"is there nobody can deploy under its name; once it is deleted, somebody could")
        if failed:
            out["reason"] = f"not finished, run it again: {'; '.join(failed)}"
        return out

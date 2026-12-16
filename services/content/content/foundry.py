"""The platform foundry — an ever-running PROJECT book that keeps a page and a surface planned for
every form of direct-to-consumer digital hypermedia (docs/platform-foundry.md; SRV-5 of the catalog).

The foundry is the archetypal `content.project` book: a perpetual, generative north star, one
milestone per platform, and a **propose-only** loop. Its autonomy boundary is a hard wall — TWO
stores, kept strictly apart:

  * the foundry's OWN backlog — `platform_proposal` yObjs the loop drafts (`/proposals/<PLAT-n>.yobj`),
    pending the operator's yes;
  * the official catalog — `content.appstore` cards, into which only an APPROVED proposal graduates.

`propose_platform` writes ONLY the backlog. `approve_proposal` is the operator's "yes": it builds a
`kind="platform"` card and `register_app`s it into the catalog (whereupon `sitegen` renders it on
mnem.com/platforms for free), marks the proposal approved, and meets its milestone. Nothing the loop
does registers or deploys anything — the same governance shape as `mnem-request-loop`
([[custodian-request-loop-wiring]]).
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import UUID, uuid5

from . import appstore, project
from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj_strict

PROPOSALS_PREFIX = "/proposals/"
PLATFORM_PROPOSAL_YTYPE = "/ytypes/platform_proposal/"
PROPOSAL_STATUSES = ("proposed", "approved", "rejected")   # the propose-only lifecycle wall
_UUID_NS = UUID("9a1c3e5f-7b2d-4c68-9e04-1f2a3b4c5d6e")

FOUNDRY_OUTCOME = ("Cover every form of direct-to-consumer digital hypermedia as a mnem platform — "
                   "a page and a surface for each.")

_PROPOSAL_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "platform_proposal", "label": "Platform Proposal",
    "description": "Book-local: a DRAFT platform, queued in the foundry's backlog pending approval — "
                   "a card-in-waiting (tagline/what/for-who/provocations) plus the composition sketch "
                   "(media form, distribution surface, what existing primitives it reuses).",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"plat_id": {"type": "string"}, "media": {"type": "string"},
                              "distribution": {"type": "string"}, "sketch": {"type": "string"},
                              "tagline": {"type": "string"}, "what": {"type": "string"},
                              "for_who": {"type": "string"}, "provocations": {"type": "array"},
                              "home": {"type": "string"}, "status": {"type": "string"}},
               "required": ["plat_id", "media", "distribution", "tagline", "what", "for_who",
                            "status"]},
}


def build_platform_proposal(plat_id: str, name: str, *, media: str, distribution: str, tagline: str,
                            what: str, for_who: str, sketch: Optional[str] = None,
                            provocations: Optional[list] = None, home: Optional[str] = None,
                            status: str = "proposed") -> dict:
    """A schema-valid draft platform. The `status` wall is checked HERE, at build/decision time
    ([[xenum-walls-enforced-at-match-time]]) — never trusted from authoring."""
    if status not in PROPOSAL_STATUSES:
        raise ValueError(f"status {status!r} not in {PROPOSAL_STATUSES}")
    if not str(plat_id or "").strip() or not str(name or "").strip():
        raise ValueError("a proposal needs a plat_id and a name")
    prop = {
        "ytype": PLATFORM_PROPOSAL_YTYPE, "ytype_label": "Platform Proposal",
        "name": name, "label": name, "description": tagline,
        "uuid": str(uuid5(_UUID_NS, f"platform_proposal:{plat_id}")),
        "graph": [], "plat_id": plat_id, "media": media, "distribution": distribution,
        "tagline": tagline, "what": what, "for_who": for_who, "status": status,
        "home": home or distribution,
    }
    if sketch is not None:
        prop["sketch"] = sketch
    if provocations is not None:
        prop["provocations"] = provocations
    return prop


# --- the seed backlog: the media landscape as of this writing (each entry is proposal kwargs) ----
# thirai (PLAT-1) is already live in the catalog; tv (PLAT-2) is owned by a SEPARATE PR — it rides in
# the backlog for the record but MUST NOT be approved here (its sketch says so).

PLAT_ROADMAP = [
    dict(plat_id="PLAT-2", name="tv",
         media="video", distribution="tv.mnem.com",
         sketch="A watchable catalog over thirai broadcasts — the channel/show grid + the existing "
                "replay player. OWNED BY A SEPARATE PR — do not approve from the foundry.",
         tagline="the channel — watch what's been broadcast",
         what="A video catalog surface: the shows and channels a custodian has broadcast, watchable "
              "without an account. Composes over thirai's published replays.",
         for_who="Viewers who browse, then watch; operators with a body of broadcasts.",
         provocations=["What's the difference between a thirai session and a tv channel?"]),
    dict(plat_id="PLAT-3", name="podcasts",
         media="audio (episodic)", distribution="podcasts.mnem.com",
         sketch="Episodic audio + an RSS feed (the iconic D2C syndication standard). Reuses the "
                "publisher's egress gate + verifiable bundle; the new bit is an audio source in books "
                "and a deterministic RSS emitter. Enclosures point at already-pinned bytes.",
         tagline="the feed — episodes anyone's player can subscribe to",
         what="Publish a book's audio as an episodic show with a standards-compliant RSS feed: any "
              "podcast app subscribes, the bytes stay yours, egress is an explicit per-episode act.",
         for_who="Anyone with a recurring audio record who wants reach without a walled garden.",
         provocations=["Where does the audio live, and what does the RSS feed actually expose?",
                       "Can I unpublish an episode?  (honest answer: subscribers may have cached it)"]),
    dict(plat_id="PLAT-4", name="radio",
         media="audio (continuous)", distribution="radio.mnem.com",
         sketch="A scheduled/continuous audio stream. The HEAVIEST — needs streaming infra beyond the "
                "scale-to-zero canvas model; a later slice once podcasts proves the audio source.",
         tagline="the dial — a continuous stream, on a schedule",
         what="A live-feeling audio surface: a schedule of a book's audio, streamed continuously; "
              "listeners tune in rather than pick episodes.",
         for_who="Operators who want a station, not a library.",
         provocations=["What does 'live' cost that 'episodic' doesn't?"]),
    dict(plat_id="PLAT-5", name="ott",
         media="video (app-shaped)", distribution="ott.mnem.com",
         sketch="An app-shaped video catalog (a Netflix-like surface). Best built as a template/re-skin "
                "over tv once tv lands — same books, a different container.",
         tagline="the app — a video library that feels like an app",
         what="A rich, browsable video catalog with rows, continue-watching and search — the same "
              "broadcasts tv lists, presented as a first-class viewing app.",
         for_who="Operators with enough video to warrant a full front-end.",
         provocations=["Why is this a re-skin of tv and not its own engine?"]),
]


def _ensure_type(book: Any, *, key: bytes, signer: Any) -> None:
    try:
        book.resolve(local_type_path("platform_proposal"))
    except NotInTree:
        define_local_type(book, _PROPOSAL_TYPE_DOC, key=key, signer=signer)


def proposal_path(plat_id: str) -> str:
    return f"{PROPOSALS_PREFIX}{plat_id}.yobj"       # flat — the backlog is a BOUNDED set (YFF-0)


def propose_platform(book: Any, proposal: dict, *, key: bytes, signer: Any) -> str:
    """The LOOP'S WRITE: validate (base ⊕ platform_proposal, book-local) + file the draft into the
    foundry's OWN backlog. Re-filing a plat_id replaces it (status advances in place). Touches the
    catalog NEVER. Returns the leaf kuri."""
    _ensure_type(book, key=key, signer=signer)
    validate_yobj_strict(proposal, load=book_local_resolver(book, key=key))
    if proposal.get("status") not in PROPOSAL_STATUSES:              # the wall, re-checked at file time
        raise ValueError("proposal has an unregistered status")
    return book.file(proposal_path(proposal["plat_id"]),
                     json.dumps(proposal).encode("utf-8"), key=key, signer=signer,
                     ytype=PLATFORM_PROPOSAL_YTYPE)


def list_proposals(book: Any, *, key: bytes) -> list:
    """Every draft in the backlog, PLAT-n order."""
    props = [read_record(book, path, key=key)
             for path, _k in book.walk()
             if path.startswith(PROPOSALS_PREFIX) and path.endswith(".yobj")]
    return sorted(props, key=lambda p: appstore._num(p.get("plat_id")))


def get_proposal(book: Any, plat_id: str, *, key: bytes) -> dict:
    return read_record(book, proposal_path(plat_id), key=key)


def _milestone_target(plat_id: str, name: str) -> str:
    return f"{plat_id} {name} — planned + surfaced"


def _find_milestone(book: Any, target: str, *, key: bytes) -> Optional[dict]:
    for m in project.get_project(book, key=key)["milestones"]:
        if m.get("target") == target:
            return m
    return None


def _set_milestone_status(book: Any, plat_id: str, name: str, status: str, *, key: bytes,
                          signer: Any) -> None:
    """Re-file the platform's milestone with a new status, PRESERVING its sequence (re-filing the same
    target replaces the same leaf)."""
    target = _milestone_target(plat_id, name)
    existing = _find_milestone(book, target, key=key)
    project.add_milestone(book, target=target, status=status,
                          sequence=(existing or {}).get("sequence"), key=key, signer=signer)


def seed_foundry(book: Any, *, key: bytes, signer: Any) -> list:
    """Stand the foundry up (idempotent): a perpetual/generative north star, one milestone + one
    proposal per PLAT_ROADMAP entry, mode → active. Returns the seeded plat_ids."""
    project.start_project(book, outcome=FOUNDRY_OUTCOME, disposition="generative", kind="perpetual",
                          capture_cadence="deliberate", key=key, signer=signer)
    seeded = []
    for i, entry in enumerate(PLAT_ROADMAP, start=1):
        project.add_milestone(book, target=_milestone_target(entry["plat_id"], entry["name"]),
                              sequence=i, status="pending", key=key, signer=signer)
        propose_platform(book, build_platform_proposal(**entry), key=key, signer=signer)
        seeded.append(entry["plat_id"])
    if project.get_project(book, key=key)["mode"] == project.MODE_FORMING:
        project.set_project_mode(book, project.MODE_ACTIVE, key=key, signer=signer)
    return seeded


def approve_proposal(foundry_book: Any, plat_id: str, catalog_book: Any, *, key: bytes, signer: Any,
                     catalog_key: Optional[bytes] = None, catalog_signer: Any = None) -> dict:
    """The operator's YES: graduate a backlog proposal into the live catalog as a `kind="platform"`
    card (status `planned`), mark the proposal `approved`, and meet its milestone. `catalog_book` may
    be the same book as `foundry_book` or a separate registry book; when it is a DIFFERENT book with
    its own content key, pass `catalog_key`/`catalog_signer` (they default to `key`/`signer` for the
    same-book case). Returns the registered card."""
    p = get_proposal(foundry_book, plat_id, key=key)
    card = appstore.build_application(
        p["plat_id"], p["name"], kind="platform", status="planned", official=True,
        tagline=p["tagline"], what=p["what"], for_who=p["for_who"],
        home=p.get("home"), provocations=p.get("provocations"),
        skill="thirai (the platform template)", platforms=["web"])
    appstore.register_app(catalog_book, card, key=(catalog_key or key),
                          signer=(catalog_signer if catalog_signer is not None else signer))
    propose_platform(foundry_book, dict(p, status="approved"), key=key, signer=signer)
    _set_milestone_status(foundry_book, p["plat_id"], p["name"], "met", key=key, signer=signer)
    return card


def reject_proposal(foundry_book: Any, plat_id: str, *, key: bytes, signer: Any) -> dict:
    """Decline a proposal: mark it `rejected` and supersede its milestone. Nothing reaches the
    catalog. Returns the updated proposal."""
    p = get_proposal(foundry_book, plat_id, key=key)
    propose_platform(foundry_book, dict(p, status="rejected"), key=key, signer=signer)
    _set_milestone_status(foundry_book, p["plat_id"], p["name"], "superseded", key=key, signer=signer)
    return get_proposal(foundry_book, plat_id, key=key)

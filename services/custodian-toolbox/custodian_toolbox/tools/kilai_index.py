"""kilai build plan K4 — `render_kilai_index`: kilai's `index.html`, rendered from the ledger and the books, filed
into the `/kilai` namespace's OWN book.

WHAT IT READS (and only that — agents are directory records, not namespaces, so they are not here):
  * the LEDGER's active `namespace_registration`s: the root `path` and every namespace under it;
  * each namespace book's `children/` (`physical.namespace_book.list_children`): the books placed there; the ones
    with `role: repo` are its repos, by the `name` `create_book(name=)` gave them (K1);
  * each repo's codebook: `/git/HEAD` and `/git/refs/tags/…` (`content.git_remote`'s layout), through the
    custodian's keyring.

SEALED NAMESPACES. The page is read by everybody who holds the root namespace's book key, so it says of a sealed
namespace only that it is there: its name, and a note. Neither its book nor anything below it is opened, listed or
counted. The chain says what is sealed and what lies below it; a seal or a parent that cannot be read counts as sealed.

A book that cannot be opened or read is LISTED with `head: None` and a note — never an error that hides the
rest. A namespace whose book cannot be read is listed with no repos and a note.

WHAT IT WRITES: `/index.html` (`content.kilai_index.render_index`) as a plain leaf in the root namespace's book
(`Databook.file_leaf`: opaque bytes, no yObj — the page is not a record), anchored ONCE through the namespace
book's own CAS discipline, and ONLY when the page changed. "Changed" ignores the render stamp: the page already
filed is re-rendered with its own `generated_at` and the bytes compared, so a re-run over the same tree costs
no commit. `dry_run` returns the page and the data and writes nothing.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from ..registry import tool
from .migration import _active_ns, _now, _refuse
from .reads import _ledger, _ns_channel, _raw

_KIND = "render_kilai_index"
INDEX_PATH = "/index.html"
_GIT_HEAD = "/git/HEAD"
_GIT_TAGS = "/git/refs/tags/"
#: At most this many tags go on the page; the rest are counted in a note.
MAX_TAGS = 200
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}")


OPEN, SEALED, BELOW = "open", "sealed", "below a sealed one"


class _Seals:
    """What the page may open below the root namespace, by the chain (`stack.mnembook`). FAILS CLOSED."""

    def __init__(self, stack: Any, root: Any) -> None:
        self._chain, self._root, self._known = getattr(stack, "mnembook", None), root, {}

    def _sealed(self, channel: int) -> bool:
        if channel not in self._known:
            try:
                self._known[channel] = self._chain.is_sealed(channel) is not False
            except Exception:  # noqa: BLE001 — not read: sealed
                self._known[channel] = True
        return self._known[channel]

    def place(self, channel: Any, *, namespace: bool) -> str:
        """OPEN, SEALED (this very namespace is, or where it stands cannot be read), or BELOW a sealed one."""
        if channel is None or self._root is None:
            return SEALED
        try:
            above = [int(c) for c in self._chain.namespace_ancestors(channel)]
        except Exception:  # noqa: BLE001
            return SEALED
        if self._root not in above:                    # the chain does not have it below the root, whatever a record says
            return SEALED
        if any(self._sealed(c) for c in above[:above.index(self._root)]):
            return BELOW
        return SEALED if namespace and self._sealed(channel) else OPEN


def _fresh(book: Any) -> None:
    """Freshen a READ of `book` to the root the chain anchored (a fresh Databook starts empty)."""
    refresh = getattr(book, "refresh", None)
    if refresh is not None:
        refresh()


def _read_text(book: Any, path: str) -> Optional[str]:
    """A FILE's text, or None when there is no leaf at `path` (`has_path` is true for files only)."""
    if not book.has_path(path):
        return None
    return book.retrieve(path).decode("utf-8", errors="replace")


def _tag_names(book: Any) -> list:
    """Every tag under `/git/refs/tags/`, by its LEAF PATH (nested `release/1` keeps its slash). Read from the
    in-memory leaf map, as the remote helper reads its refs: `has_path` on a folder is false on a real Databook,
    and `list()` names a child by its NORMALISED segment (`v0.19.0` → `v0_19_0`), so neither can list tags."""
    return sorted(p[len(_GIT_TAGS):] for p in book.leaf_map() if p.startswith(_GIT_TAGS) and len(p) > len(_GIT_TAGS))


def _branch_of(ref: str) -> Optional[str]:
    if not ref.startswith("refs/heads/"):
        return None
    branch = ref[len("refs/heads/"):]
    ok = _BRANCH.fullmatch(branch) and ".." not in branch and "//" not in branch and not branch.endswith(("/", "."))
    return branch if ok else None


def read_git(book: Any) -> dict:
    """`{"head": {"branch", "sha"} | None, "tags": [...], "tags_more": int, "note": str | None}` of a codebook
    (read-only). What the book holds is validated before it can reach the page: HEAD must name
    `refs/heads/<branch>` and the ref must hold a 40- or 64-hex sha; anything else is a NOTE (never the leaf's
    contents), and the head is None."""
    _fresh(book)
    tags = _tag_names(book)
    more = max(0, len(tags) - MAX_TAGS)
    out = {"head": None, "tags": tags[:MAX_TAGS], "tags_more": more, "note": None}
    head_text = _read_text(book, _GIT_HEAD)
    if head_text is None:
        return {**out, "note": "no git history in this book yet"}
    head_text = head_text.strip()
    ref = head_text[len("ref:"):].strip() if head_text.startswith("ref:") else ""
    branch = _branch_of(ref)
    if branch is None:
        return {**out, "note": "HEAD does not name a branch under refs/heads/"}
    sha = _read_text(book, f"/git/{ref}")
    if sha is None:
        return {**out, "note": f"HEAD names a branch the book does not hold ({branch})"}
    sha = sha.strip()
    if not _SHA.fullmatch(sha):
        return {**out, "note": f"the {branch} ref does not hold a commit sha"}
    return {**out, "head": {"branch": branch, "sha": sha}}


def _address(kids: list, child: dict) -> tuple:
    """`("name", None)` when `mnem::<chain>/<path>/<name>` resolves to `child` by K3's own rule
    (`content.git_remote._named`: exactly one child of that name, of ANY role or lifecycle, and it is an active
    repo), else `("channel", why)` — the page then shows the channel form, which needs no name. A child with
    no `name` (missing or empty) always gets the channel form."""
    from content.git_remote import NameUnresolved, _named  # noqa: PLC0415 — the resolver's own rule, reused

    name = child.get("name")
    if not isinstance(name, str) or not name.strip():
        # no name on its children/ entry: there is no name form to print (the reader would label it ch<N>, and
        # `mnem::<chain>/<path>/ch<N>` resolves to nothing), so the channel form, with a note
        return "channel", "its children/ entry has no name"
    try:
        rec = _named(kids, name, "repo", f"the name {name!r}")
    except NameUnresolved as exc:
        return "channel", str(exc)
    if rec is not child:
        return "channel", f"the name {name!r} resolves to another book"
    return "name", None


def _repo_entry(stack: Any, child: dict, kids: list, seals: "_Seals") -> dict:
    cid, bk = _ns_channel(child.get("channel_id")), child.get("book_uuid")
    address, why = _address(kids, child)
    if why and any(seals.place(_ns_channel(k.get("channel_id")), namespace=False) != OPEN for k in kids):
        why = "the name does not lead to this book alone"         # the reason could name one that is below a seal
    entry = {"name": str(child.get("name") or "").strip() or f"ch{cid}", "channel_id": cid, "book_uuid": bk,
             "address": address, "head": None, "tags": [], "tags_more": 0, "note": None}
    try:
        git = read_git(stack.open_book(bk, cid))
        entry.update(head=git["head"], tags=git["tags"], tags_more=git["tags_more"], note=git["note"])
    except Exception as exc:  # noqa: BLE001 — one unreadable book never hides the rest
        entry["note"] = f"could not read this book ({type(exc).__name__})"
    notes = [f"not addressable by name ({why}); use the channel form" if why else None, entry["note"]]
    if entry["tags_more"]:
        notes.append(f"+{entry['tags_more']} more tags")
    entry["note"] = "; ".join(n for n in notes if n) or None
    return entry


def _namespace_entry(stack: Any, reg: dict, root: str, seals: _Seals) -> dict:
    from physical.namespace_book import list_children  # noqa: PLC0415 — lazy

    path = str(reg.get("path"))
    rel = path[len(root):].strip("/") if path != root else ""
    ns = {"name": rel or path.strip("/").rsplit("/", 1)[-1], "path": path,
          "display": reg.get("display") or (reg.get("label") if reg.get("label") not in (None, path) else None),
          "channel_id": _ns_channel(reg.get("channel_id")), "repos": [], "note": None}
    if path != root and seals.place(ns["channel_id"], namespace=True) != OPEN:
        return {**ns, "display": None, "note": "sealed: what is in it is not shown here", "sealed": True}
    try:
        book = stack.open_book(reg["book_uuid"], int(reg["channel_id"]))
        kids = list_children(book)
    except Exception as exc:  # noqa: BLE001
        ns["note"] = f"could not read this namespace's book ({type(exc).__name__})"
        return ns
    kids = [k for k in kids if isinstance(k, dict)]
    ns["repos"] = [_repo_entry(stack, k, kids, seals) for k in kids if k.get("role") == "repo"
                   and seals.place(_ns_channel(k.get("channel_id")), namespace=False) == OPEN]
    ns["repos"].sort(key=lambda r: (r["name"], r["channel_id"] or 0))
    return ns


def build_tree(stack: Any, inv: Any, path: str) -> tuple:
    """`(tree, root_registration | None, reason | None)`: the renderer's input for the subtree at `path`."""
    roots = _active_ns(inv, path)
    if len(roots) != 1 or not roots[0].get("book_uuid"):
        return None, None, f"namespace {path} is not (uniquely) in the ledger with its book"
    under = sorted((n for n in inv.list_namespace_registrations()
                    if str(n.get("path") or "").startswith(path.rstrip("/") + "/")
                    and (n.get("status") or "active") == "active"),
                   key=lambda n: str(n.get("path")))
    seals = _Seals(stack, _ns_channel(roots[0].get("channel_id")))
    shut: list = []                                    # paths of sealed ones: nothing the ledger has below them is named
    shown: list = []
    for n in under:
        at, place = str(n.get("path")), seals.place(_ns_channel(n.get("channel_id")), namespace=True)
        if place == BELOW or any(at.startswith(s + "/") for s in shut):
            continue
        if place == SEALED:
            shut.append(at)
        shown.append(n)
    root = _namespace_entry(stack, roots[0], path, seals)
    tree = {"path": path, "display": root["display"], "note": root["note"], "repos": root["repos"],
            "namespaces": [_namespace_entry(stack, n, path, seals) for n in shown]}
    return tree, roots[0], None


def index_page_ever_filed(stack: Any, book_uuid: str, channel: Any) -> Optional[str]:
    """Why the key of this namespace's own book is a person's to give, or None: the book holds an index page, or any
    version of it ever did. Pages filed before the seals were kept name what is inside sealed namespaces, and a key opens
    every old version. A history that cannot be read back to its beginning counts as one that did. Reads only. It cannot
    see a page that a revert of the book took out of its history."""
    from bootstrap.home_move import _ever_filed  # noqa: PLC0415 — the one reader of a book's whole history
    from content.cascade import normalize_path  # noqa: PLC0415
    try:
        chain, cid, page = stack.mnembook, int(channel), normalize_path(INDEX_PATH)
        if not chain.channel_custodian_metadata(cid) and not chain.channel_commit_head(cid):
            return None                                # nothing was ever filed in it
        found = _ever_filed(stack, (cid, str(book_uuid)), lambda p: p == page)
    except Exception as exc:  # noqa: BLE001
        return f"its history could not be read to the end ({type(exc).__name__}), so it may have held an index page"
    return "it holds, or once held, an index page, which can name repos inside sealed namespaces below it" if found else None


@tool(_KIND)
def render_kilai_index(ctx: Any, *, path: Any = "/kilai", chain: Optional[str] = None, dry_run: Any = False,
                       inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                       committed_at: Optional[str] = None) -> dict:
    """Render kilai's `index.html` for the namespace subtree at `path` on `chain` and file it at `/index.html` in
    that namespace's own book, anchored once and only when the page changed.

    `params`:
      - `path`                                      : the kilai namespace (default `/kilai`)
      - `chain`                                     : the chain's name, for the `mnem::<chain>/…` remotes  [required]
      - `dry_run`                                   : true → return `html` and `tree`, write nothing
      - `inventory_book_uuid` / `inventory_channel` : the ch1 LEDGER (see `list_projects`)              [optional]
      - `committed_at`                              : the anchor's time and the page's stamp (default now)

    Emits `{"tool", "status": planned|done|unchanged, "ledger", "path", "chain", "tree", "html"?, "anchor"?}`."""
    from physical.app_registry import validate_namespace_path  # noqa: PLC0415
    from content.kilai_index import generated_at_of, render_index  # noqa: PLC0415

    if not isinstance(chain, str) or not chain.strip() or any(c in chain for c in "/: \t\n"):
        return _refuse(_KIND, "pass `chain`: the chain's name, as the repos' mnem:: remotes spell it — nothing changed",
                       code="invalid")
    try:
        path = validate_namespace_path(path)
    except ValueError as exc:
        return _refuse(_KIND, f"{exc} — nothing changed", code="invalid")
    stack, inv, routed, stamp = _ledger(ctx, _KIND, inventory_book_uuid=inventory_book_uuid,
                                        inventory_channel=inventory_channel)
    if routed:
        return routed
    stack = _raw(ctx)
    tree, root_reg, why = build_tree(stack, inv, path)
    if why:
        return _refuse(_KIND, f"{why} — nothing changed", code="not_found", ledger=stamp)
    now = committed_at or _now()
    page = render_index(tree, chain=chain, generated_at=now)
    out = {"tool": _KIND, "ledger": stamp, "path": path, "chain": chain, "tree": tree}
    if dry_run:
        return {**out, "status": "planned", "html": page, "bytes": len(page.encode())}

    if getattr(ctx, "signer", None) is None:
        return _refuse(_KIND, "no signer: the custodian's key is not armed on this hand — nothing changed")
    # The namespace book's own anchoring discipline: pin the CAS base to the root it was opened on, so another
    # writer's commit in between refuses this anchor rather than being dropped.
    from physical.namespace_book import _anchor, _open  # noqa: PLC0415

    from .governance import _namespace_act_refusal, _signer_address, _write_on_namespace  # noqa: PLC0415 — lazy

    book = stack.open_book(root_reg["book_uuid"], int(root_reg["channel_id"]))
    _open(book)
    filed = book.retrieve(INDEX_PATH) if book.has_path(INDEX_PATH) else None
    if filed is not None:
        then = generated_at_of(filed)
        if then is not None and render_index(tree, chain=chain, generated_at=then).encode() == filed:
            return {**out, "status": "unchanged", "anchor": None, "generated_at": then}
    ns_ch = int(root_reg["channel_id"])
    why = _namespace_act_refusal(stack.mnembook, inv, ns_ch, _signer_address(ctx.signer))
    if why:
        return _refuse(_KIND, f"{why} — nothing changed", code="namespace_not_writable", ledger=stamp)

    def write() -> Any:
        book.file_leaf(INDEX_PATH, page.encode(), signer=ctx.signer, anchor=False, committed_at=now)
        return _anchor(book, signer=ctx.signer, committed_at=now)

    anchor = _write_on_namespace(stack, inv, ns_ch, write, signer=ctx.signer, audit=[], committed_at=now)
    return {**out, "status": "done", "anchor": anchor, "generated_at": now, "file": INDEX_PATH,
            "namespace_channel": int(root_reg["channel_id"]), "bytes": len(page.encode())}

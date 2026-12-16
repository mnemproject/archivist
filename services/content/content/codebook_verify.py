"""The custodian-side verifier for author != approver (machine-agents design §3.3 layer 3, WK4).

A READER: it re-reads a codebook's pull-request records (and, when it can, `main`'s history) and returns
findings. It writes nothing and cannot undo anything; the remedy for a finding is a person revoking the seat
and reverting. Findings (`severity` "violation" unless noted):

    self_approved      the approving review at the landed head was by the pull's opener
    self_landed        the lander is the opener
    wrote_and_approved / wrote_and_landed
                       the approver or lander is a commit author of the branch (needs `authors_of`)
    agent_without_reviewer
                       an agent-kind address approved or landed without the reviewer capability
    latest_review_not_approve
                       an approval of the merged head exists but the latest review is not one
    override_not_person
                       an override by an address the roster does not list as a person, or any override when no
                       roster was given (the tool refuses it; a VIOLATION)
    agent_override     an agent-kind address under a person's self-review override (a VIOLATION: the tool refuses it)
    unreviewed_land    a merged record with no approving review at its merged head
    main_outside_land  main moved by something other than a recorded land: its tip is past (or not on) the
                       last land's head, or a land's `target_before` is not the previous land's head
    override           (severity "override") a person (not an agent) overrode author != approver; reported, not a violation
    main_unverified    (severity "unverified") main could not be compared with the lands (no `is_ancestor`)

Same limits as the tool (codebook_separation): it reads book data, so a writer who rewrites the records AND
the refs consistently is not caught; `by` is the tool's `who`, not the flip signer's address.
"""
from __future__ import annotations

from typing import Callable, Iterable, Optional

from .codebook_pr import PULLS, _numbers, read_pull
from .codebook_separation import AGENT, Roster, agent_lacks_reviewer, clash, labels_of, listed_person, standing
from .git_remote import DEFAULT_REF, RemoteError, View


def _f(pull, code, detail, severity="violation") -> dict:
    return {"pull": pull, "code": code, "severity": severity, "detail": detail}


def verify_pulls(view: View, *, roster: Optional[Roster] = None,
                 authors_of: Optional[Callable[[dict], Iterable[str]]] = None,
                 is_ancestor: Optional[Callable[[str, str], bool]] = None,
                 main_ref: str = DEFAULT_REF) -> list[dict]:
    out: list[dict] = []
    lands: list[dict] = []
    for n in _numbers(view):
        try:
            rec = read_pull(view, n)
        except RemoteError:
            continue
        m = rec.get("merged")
        if rec.get("status") != "merged" or not isinstance(m, dict):
            continue
        head, opener = m.get("head"), rec.get("opened_by", "")
        if rec.get("target") == main_ref:
            lands.append(rec)
        reviews = rec.get("reviews", [])
        approving = [rv for rv in reviews if rv.get("head") == head and rv.get("verdict") == "approve"]
        if not approving:
            out.append(_f(n, "unreviewed_land", f"#{n} merged {str(head)[:12]} with no approving review of it"))
        last = reviews[-1] if reviews else None
        if approving and (last.get("verdict") != "approve" or last.get("head") != head):
            out.append(_f(n, "latest_review_not_approve",
                          f"#{n}: the latest review is '{last.get('verdict')}' at {str(last.get('head'))[:12]}, "
                          f"not an approval of the merged head {str(head)[:12]}"))
        authors = set(authors_of(rec)) if authors_of else set()
        # EVERY approval of the merged head counts as an approver (an earlier one by the author is still one)
        actors = [("approved", rv.get("by", ""), bool(rv.get("override"))) for rv in approving]
        actors.append(("landed", m.get("by", ""), bool(m.get("override"))))
        seen = set()
        for verb, who, overridden in actors:
            if (verb, who, overridden) in seen:
                continue
            seen.add((verb, who, overridden))
            code_self = "self_approved" if verb == "approved" else "self_landed"
            code_wrote = "wrote_and_approved" if verb == "approved" else "wrote_and_landed"
            kind = standing(roster, who)[0]
            if agent_lacks_reviewer(roster, who):
                out.append(_f(n, "agent_without_reviewer", f"#{n} {verb} by agent {who} without the reviewer capability"))
            if overridden and kind == AGENT:
                # the tool refuses this; a record that has it was written by a tool with no roster, or by hand
                out.append(_f(n, "agent_override", f"#{n} {verb} by agent {who} under a person's self-review override"))
                continue
            if overridden and not listed_person(roster, who):
                # the tool refuses an override from anyone a roster does not list as a person; with no roster
                # at all an agent's override would be invisible, so it is a violation too (give verify the roster)
                why = "no roster was given" if roster is None else "the roster does not list the actor as a person"
                out.append(_f(n, "override_not_person", f"#{n} {verb} by {who} under a self-review override, but {why}"))
                continue
            why = clash(labels_of(roster, who), opener, authors)
            if why == "opened it":
                if overridden:
                    out.append(_f(n, "override", f"#{n} {verb} by its own author {who} (person override)", "override"))
                else:
                    out.append(_f(n, code_self, f"#{n} {verb} by its own author {who}"))
            elif why:
                if overridden:
                    out.append(_f(n, "override", f"#{n} {verb} by a commit author {who} (person override)", "override"))
                else:
                    out.append(_f(n, code_wrote, f"#{n} {verb} by {who}, who wrote commits on its branch"))
    out.extend(_main(view, lands, is_ancestor, main_ref))
    return out


def _chain_order(lands: list[dict]) -> list[dict]:
    """Lands in the order main moved: each land's `target_before` is the previous land's head. The landers' own
    clocks are only used to order independent chains (and so a clock running behind cannot reorder one)."""
    by_head: dict = {}
    for r in lands:
        by_head.setdefault(r["merged"]["head"], r)
    nxt: dict = {}
    for r in lands:
        pred = by_head.get(r["merged"].get("target_before"))
        if pred is not None and pred is not r:
            nxt.setdefault(id(pred), []).append(r)
    roots = [r for r in lands if by_head.get(r["merged"].get("target_before")) in (None, r)]
    roots.sort(key=lambda r: (r["merged"].get("at", ""), r["number"]))
    ordered, seen = [], set()
    for root in roots:
        stack = [root]
        while stack:
            r = stack.pop(0)
            if id(r) in seen:
                continue
            seen.add(id(r))
            ordered.append(r)
            stack = sorted(nxt.get(id(r), []), key=lambda x: (x["merged"].get("at", ""), x["number"])) + stack
    ordered += [r for r in sorted(lands, key=lambda r: r["number"]) if id(r) not in seen]   # a cycle: still judged
    return ordered


def _main(view: View, lands: list[dict], is_ancestor, main_ref: str) -> list[dict]:
    if not lands:
        return []                                   # nothing to compare main with: only lands are judged
    if is_ancestor is None:
        return [_f(None, "main_unverified", "main was not compared with the recorded lands (no git history here)",
                   "unverified")]
    found: list[dict] = []
    ordered = _chain_order(lands)
    prev = None
    for r in ordered:
        m = r["merged"]
        before = m.get("target_before")
        if prev is not None and before != prev["merged"]["head"]:
            found.append(_f(r["number"], "main_outside_land",
                            f"main was at {str(before)[:12]} when #{r['number']} landed, not at the previous "
                            f"land's head {str(prev['merged']['head'])[:12]} (#{prev['number']})"))
        prev = r
    tip = view.refs().get(main_ref)
    last_head = ordered[-1]["merged"]["head"]
    if tip != last_head:
        if tip and is_ancestor(last_head, tip):
            found.append(_f(ordered[-1]["number"], "main_outside_land",
                            f"main is at {tip[:12]}, past the last land (#{ordered[-1]['number']} at "
                            f"{last_head[:12]}) by something that is not a land"))
        else:
            found.append(_f(ordered[-1]["number"], "main_outside_land",
                            f"main is at {str(tip)[:12]}, not at or past the last land's head {last_head[:12]} "
                            f"(rewritten or moved back)"))
    return found


__all__ = ["verify_pulls"]

"""The prompt cards of docs/local-console-and-move-up-plan.md §4.2, and the step cards of wizard steps 7-9.

Two kinds of card, both built from data and never hand-written per template:

* `prompt_cards()`: the four STATIC cards the UI shows wherever it touches namespaces, people or actants. A card
  is a short prompt with a Copy button. It carries nothing of the archive (no names, no emails, no paths), so copying
  one is safe anywhere; the shapes it offers come from the template catalogue (`templates.describe()`), so a new
  template appears in the first card without a line changing here.
* `step_card(kind, data)`: what the console or Claude SHOWS for step 7 (the organization), 8 (the first people) or 9
  (the intake and the links), read from the plan itself (`founding.propose`, `people.propose`, `people.handover`): the
  lines, the fingerprint the yes is given to, who signs, and the exact command to run on the yes. It speaks of the
  archive, so it is shown in the person's own session, never offered as a copyable prompt.

Every card says what it will NOT do without the person's yes. Nothing here calls a tool or touches a chain.
"""
from __future__ import annotations

from typing import Callable, Optional

from . import founding, people, templates
from . import plan as pl

PASTE_INTO = "Paste this into a Claude session in the Archivist environment."


def prompt_cards() -> list:
    """The four cards of §4.2: `[{id, title, step, prompt, note}]`. `step` is the wizard step they belong to (None where
    they belong to the Overview after setup)."""
    shapes = ", ".join(f"{t['name']} ({t['summary'].rstrip('.')})" for t in templates.describe())
    return [
        {"id": "namespaces", "title": "Lay out my namespaces", "step": 7,
         "prompt": ("Help me lay out my organization's namespaces. Ask me what the organization does, propose one of "
                    f"the starting shapes ({shapes}) or a tree of your own, and show me the plan with its "
                    "fingerprint. Make nothing until I say yes to that plan."),
         "note": PASTE_INTO},
        {"id": "people", "title": "Add these people and send them invites", "step": 8,
         "prompt": ("I want to add my first people and agents. Ask me, for each: their name, their email if they "
                    "have one, and the namespaces their invite should grant (and whether to write or only read). "
                    "Show me the people plan with its fingerprint (who is added, and what each invite grants), and "
                    "add them and make their invites only when I say yes to that plan. Then give me the links, to "
                    "hand over myself."),
         "note": PASTE_INTO},
        {"id": "who", "title": "Who holds a seat where?", "step": None,
         "prompt": ("Tell me who holds a seat on which namespace of my archive: read the namespaces and their seats "
                    "and answer in plain words. Write nothing."),
         "note": PASTE_INTO},
        {"id": "laptop", "title": "Take this laptop off", "step": None,
         "prompt": ("Take one of my people's laptops off my archive. Ask me which, find the machine and the seats it "
                    "holds, show me what would be removed, and remove it only when I say yes. Tell me anything "
                    "that cannot be taken back, such as a key already given."),
         "note": PASTE_INTO},
    ]


def _lines(text: str) -> list:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def step_card(kind: str, data: dict, *, command: Optional[str] = None, intake_base: Optional[str] = None) -> dict:
    """The card for one wizard step, from its plan. `kind`: `organization` (step 7; `data` is `founding.propose`'s
    answer), `people` (step 8; `people.propose`'s), `handover` (step 9; `people.apply`'s result, with `intake_base`).
    Returns `{step, title, state, lines, fingerprint?, signs?, command?, ask?}`; `state` is `blocked` (cannot be made
    yet), `nothing_to_do` (already there), `ready` (waiting for the person's yes) or `done`."""
    if kind == "organization":
        plan = data["plan"]
        tool_steps = [s for s in plan["steps"] if s["kind"] == "tool"]
        refused = any(s["state"] == pl.REFUSED for s in tool_steps) or not plan["validation"]["ok"]
        done = all(s["state"] == pl.EXISTS for s in tool_steps)
        state = "blocked" if refused else ("nothing_to_do" if done else "ready")
        return {"step": 7, "title": "Your organization's namespaces", "state": state,
                "lines": _lines(founding.render(data)), "fingerprint": data["fingerprint"],
                "signs": "the custodian key, once per namespace made or activated",
                "command": command if state == "ready" else None,
                "ask": "Make these, and activate any that are archived?" if state == "ready" else None}
    if kind == "people":
        plan = data["plan"]
        steps = plan["steps"]
        refused = any(s["state"] == pl.REFUSED for s in steps) or not plan["validation"]["ok"]
        done = bool(steps) and all(s["state"] in (pl.EXISTS, pl.SKIPPED) for s in steps)
        state = "blocked" if (data["blocked"] or refused) else ("nothing_to_do" if done else "ready")
        return {"step": 8, "title": "Your first people", "state": state, "lines": _lines(people.render(data)),
                "fingerprint": data["fingerprint"], "blocked_by": data["blocked"],
                "signs": "the custodian key, for each person and each invite",
                "command": command if state == "ready" else None,
                "ask": "Add these people and make their invites?" if state == "ready" else None}
    if kind == "handover":
        h = people.handover(data, intake_base or "")
        return {"step": 9, "title": "The intake and the invites", "state": "done" if h["links"] else "nothing_to_do",
                "lines": _lines(people.render_handover(h)), "links": h["links"], "intake": h["intake"]}
    raise ValueError(f"no card for {kind!r}")


def render_card(card: dict) -> str:
    """A card as text for a terminal or a chat."""
    out = [f"Step {card['step']}: {card['title']} [{card['state']}]"] + [f"  {ln}" for ln in card["lines"]]
    if card.get("ask"):
        out.append(f"  {card['ask']} It signs: {card['signs']}.")
    if card.get("command"):
        out.append(f"  On your yes:  {card['command']}")
    return "\n".join(out)


__all__ = ["prompt_cards", "step_card", "render_card", "PASTE_INTO"]

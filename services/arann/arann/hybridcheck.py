"""The sleep test of shape A (hybrid H5, docs/hybrid-mode-plan.md §5, docs/hybrid-h5-runbook.md): one validator on the
cloud and this machine a plain node, so a sleeping laptop must NOT stop finality.

The person takes two readings, `arann chain nodes <dep> --json > before.json` just before the laptop sleeps and
`... > after.json` after it has woken, and says how long it slept. This module judges them; it reads no chain, runs
nothing and signs nothing. Four checks:

  same-chain    both readings name the same chain
  shape         exactly the shape: the chain has one validator and it is not this machine
  finality      the finalized block moved on while the laptop slept, by at least `min_share` of the blocks the sleep
                should have made (an asleep laptop that stalled finality fails here)
  caught-up     this machine's node is back within `max_lag` blocks of the chain's finalized block (not yet is "waiting",
                never a pass: take the reading again a little later). When the chain runs HERE and the VM is only
                "not seen", the figures are this machine's own view and count only once its node has synced
"""
from __future__ import annotations

from typing import Any, Optional

SLOT_SECONDS = 6.0
MIN_SHARE = 0.5
MAX_LAG = 5
HERE = "this machine"


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _check(name: str, ok: Optional[bool], detail: str) -> dict:
    return {"name": name, "ok": ok, "detail": detail}


def _validators(rep: dict) -> Optional[list]:
    v = rep.get("validators")
    return v if isinstance(v, list) and v else None


def _here(rep: dict) -> Optional[dict]:
    for n in rep.get("nodes") or []:
        if isinstance(n, dict) and n.get("where") == HERE:
            return n
    return None


def _answering(rep: dict) -> Optional[dict]:
    for n in rep.get("nodes") or []:
        if isinstance(n, dict) and n.get("answering") is True:
            return n
    return None


def sleep_test(before: dict, after: dict, *, slept_seconds: float, slot_seconds: float = SLOT_SECONDS,
               min_share: float = MIN_SHARE, max_lag: int = MAX_LAG) -> dict:
    """{"ok": True|False|None, "checks": [...]}: True when every check passed, False when one failed, None when the
    readings cannot yet be judged (this machine's node has not caught up, or a fact is not visible from here).

    Two kinds of reading. On a chain that runs HERE with a cloud node added (shape A as H3 builds it) the node
    answering is THIS machine's own, and the VM is only listed as "not seen": the figures are this machine's own
    view, so they mean something only once its node is synced (else WAIT, never a pass or a fail), and "caught up" is
    its own sync state, never a comparison of the node with itself. On a chain placed on GCP (`--local-rpc`) the VM
    answers and this machine's node is compared with it."""
    if slept_seconds is None or isinstance(slept_seconds, bool) or slept_seconds <= 0:
        raise ValueError("say how long the laptop slept, in seconds (more than 0)")
    checks = []
    for name, rep in (("before", before), ("after", after)):
        if not isinstance(rep, dict) or not isinstance(rep.get("nodes"), list):
            raise ValueError(f"the {name} reading is not `arann chain nodes --json` output")

    same = before.get("chain") == after.get("chain") and before.get("chain")
    checks.append(_check("same-chain", bool(same), f"{before.get('chain')!r} then {after.get('chain')!r}"
                         if not same else f"{after.get('chain')}"))

    vals, vals_after = _validators(before), _validators(after)
    here = _here(before)
    if vals is None:
        checks.append(_check("shape", False, "the validator set could not be read in the before reading"))
    elif len(vals) != 1:
        checks.append(_check("shape", False, f"the chain has {len(vals)} validators, not one: this test is shape A's "
                                             f"(see docs/hybrid-mode-plan.md §2 for what {len(vals)} need)"))
    elif vals_after is not None and sorted(vals_after) != sorted(vals):
        checks.append(_check("shape", False, "the validator set changed between the two readings"))
    elif here is None:
        checks.append(_check("shape", False, "this machine's node is not in the before reading"))
    elif here.get("role") == "validator":
        checks.append(_check("shape", False, "this machine is the validator: when it sleeps the chain stops, which "
                                             "is shape B. Shape A's validator is on the cloud"))
    elif here.get("role") == "node":
        checks.append(_check("shape", True, "one validator, and this machine is a plain node"))
    else:
        checks.append(_check("shape", None, "one validator, but this machine's role is not visible in the before "
                                            "reading (its node did not say): cannot tell it is a plain node"))

    ans = _answering(after)
    own_view = ans is not None and ans.get("where") == HERE
    node = _here(after)
    caught: Optional[bool]
    if node is None:
        caught, why = None, "this machine's node is not in the after reading yet"
    elif own_view:
        synced = after.get("syncing") is not True and node.get("health") != "syncing"
        n_best, n_fin = _int(node.get("best")), _int(node.get("finalized"))
        if not synced:
            caught, why = None, "this machine's node is still syncing: read again in a minute"
        elif n_best is None or n_fin is None:
            caught, why = None, f"this machine's node reports no best/finalized block yet ({node.get('health')})"
        elif n_best - n_fin > max_lag:
            caught, why = None, f"this machine's node finalized {n_fin}, {n_best - n_fin} behind its best {n_best}: still catching up"
        elif node.get("health") != "ok":
            caught, why = None, f"this machine's node says {node.get('health')!r}"
        else:
            caught, why = True, (f"this machine's node is synced (finalized {n_fin}, best {n_best}); judged from its own "
                                 f"view, since the VM is 'not seen from here'")
    else:
        n_fin, c_fin = _int(node.get("finalized")), _int(after.get("finalized"))
        if n_fin is None or c_fin is None:
            caught, why = None, f"this machine's node reports no finalized block yet ({node.get('health')})"
        elif c_fin - n_fin <= max_lag:
            caught, why = True, f"this machine's node is at {n_fin}, the chain at {c_fin}"
        else:
            caught, why = None, (f"this machine's node is at {n_fin}, {c_fin - n_fin} behind {c_fin}: still catching "
                                 f"up; read again in a minute")

    f0, f1 = _int(before.get("finalized")), _int(after.get("finalized"))
    if f0 is None or f1 is None:
        checks.append(_check("finality", False, "a reading has no finalized block"))
    elif own_view and caught is not True:
        checks.append(_check("finality", None, "cannot judge: the after figure is this machine's own view, which is "
                                               "stale until its node has caught up"))
    else:
        should = slept_seconds / slot_seconds
        need = max(1, int(should * min_share))
        got = f1 - f0
        ok = got >= need
        checks.append(_check("finality", ok, f"finalized moved {got} blocks while the laptop slept "
                                             f"{slept_seconds:.0f} s (about {should:.0f} blocks); at least {need} needed"
                                             + ("" if ok else ": FINALITY STALLED while the laptop was away")))
    checks.append(_check("caught-up", caught, why))

    failed = [c for c in checks if c["ok"] is False]
    waiting = [c for c in checks if c["ok"] is None]
    return {"ok": False if failed else (None if waiting else True), "checks": checks}


def render(res: dict) -> str:
    mark = {True: "PASS", False: "FAIL", None: "WAIT"}
    lines = [f"  {mark[c['ok']]:<5} {c['name']:<11} {c['detail']}" for c in res["checks"]]
    head = {True: "The sleep test passed: finality did not stop while this laptop slept, and its node is back.",
            False: "The sleep test FAILED.",
            None: "Not decided yet: every check that could fail passed, but this machine's node has not caught up. "
                  "Read again in a minute."}[res["ok"]]
    return "\n".join([head, *lines])

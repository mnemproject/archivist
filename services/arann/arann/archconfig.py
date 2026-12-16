"""P6a: where each service of an archive runs, as data, and the validator that refuses the impossible
(docs/design/archive-setup-and-local-custodian.md §6A).

  - `SERVICES` is the service inventory (§6A.1): what each service is, which sides it may run on, whether it
    holds a key, and who may reach it on each side.
  - `PRESETS` are the three shapes of §6A.2 (1 Localhost, 2 Local custodian + cloud archive, 3 Completely cloud);
    `custom` is the same table with a per-service choice.
  - A config record (`$data/config.json`, names only, never a key) says, per service, `local`, `cloud`, `off` or
    `both`, plus the few things the person declares (a secure channel, an authenticator, a recorded encrypted
    key backup, the console's exposure).
  - `validate(cfg)` returns REFUSALS (cannot proceed) and WARNINGS (can, with the person's word), each with a
    stable `rule` id and a plain message. Q19b: a mix the table does not allow is refused by default; a rule is
    added only when a real need appears.
  - `plan(current, requested)` and `render_*` only READ. Nothing here writes a record, starts, stops or moves a
    service: a change is planned here and executed by a later row (P6c).
  - P6b: `offer()` is the setup's choice (three presets and Custom, each with its table); `apply_setup` is the ONE
    door that writes the record, and only on the person's yes bound to the plan's digest. It writes a record and
    nothing else: no service is started, stopped or moved by it.
"""
from __future__ import annotations

import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import gcpplace, journal, keyscan

FORMAT = "arann-config/1"
RECORD = Path("config.json")                  # in the deployment's data folder, beside gcp/placement.json's folder
LOCAL, CLOUD, OFF, BOTH = "local", "cloud", "off", "both"
VALUES = (LOCAL, CLOUD, OFF, BOTH)
EXPOSURES = ("localhost", "lan", "internet")


@dataclass(frozen=True)
class Service:
    name: str
    what: str
    holds: str = ""                           # the key it holds, "" for none
    sides: tuple = (LOCAL, CLOUD)             # where it may run
    optional: bool = False                    # may be `off`
    hosted_only: bool = False                 # mnem.com's own: never part of a self-run archive
    needs_chain: bool = False                 # a cloud copy must reach the chain
    never_both: bool = False                  # running twice means two actors for one key or one request book


def _s(name, what, **kw):
    return Service(name, what, **kw)


SERVICES = (
    _s("chain", "the Metarium chain node(s)", holds="validator seeds in the node keystore"),
    _s("object-store", "content bytes"),
    _s("datastore", "the index's database"),
    _s("index", "lookup brain", needs_chain=True),
    _s("media", "serves sealed content", holds="capability key", needs_chain=True),
    _s("intake", "public join and restore door", optional=True, needs_chain=True),
    _s("processor", "runs rule-matched requests", needs_chain=True, never_both=True),
    _s("watcher", "wakes on the chain", needs_chain=True, never_both=True),
    _s("ticker", "scheduled wake-ups", needs_chain=True, never_both=True),
    _s("hand", "custodian toolbox: holds and uses the custodian key", holds="custodian key and book keyring",
       needs_chain=True, never_both=True),
    _s("custodian-signer", "the cloud signing gateway in front of the key", holds="custodian key",
       sides=(CLOUD,), optional=True, never_both=True),
    _s("custodian-session", "the console's gateway to the hand"),
    _s("auth", "console logins (password and authenticator)", holds="session secrets"),
    _s("console", "the custodian console (web and API)"),
    _s("chain-relay", "submits extrinsics for sessions without a node", sides=(CLOUD,), optional=True,
       needs_chain=True),
    _s("door", "the LAN-only gate (opt-in)", sides=(LOCAL,), optional=True),
    _s("control-api", "mnem.com's control plane", hosted_only=True, optional=True),
    _s("billing", "mnem.com's billing", hosted_only=True, optional=True),
    _s("concierge-hands", "mnem.com's concierge hands", hosted_only=True, optional=True),
    _s("domains-edge", "mnem.com's domains edge", hosted_only=True, optional=True),
)
BY_NAME = {s.name: s for s in SERVICES}
CONTENT_PLANE = gcpplace.CONTENT_PLANE
PIPELINE = ("processor", "watcher", "ticker")         # woken by the chain and acting with the hand's key
SELF_RUN = tuple(s.name for s in SERVICES if not s.hosted_only)


def _preset(**over):
    cfg = {s.name: OFF for s in SERVICES}
    cfg.update(over)
    return cfg


def _all(side, names):
    return {n: side for n in names}


PRESETS = {
    "1": _preset(**_all(LOCAL, ("chain", "object-store", "datastore", "index", "media", "intake", "processor",
                                "watcher", "ticker", "hand", "custodian-session", "auth", "console"))),
    "2": _preset(**_all(CLOUD, ("chain", "object-store", "datastore", "index", "media", "intake", "chain-relay")),
                 **_all(LOCAL, ("processor", "watcher", "ticker", "hand", "custodian-session", "auth", "console"))),
    "3": _preset(**_all(CLOUD, ("chain", "object-store", "datastore", "index", "media", "intake", "chain-relay",
                                "processor", "watcher", "ticker", "hand", "custodian-signer", "custodian-session",
                                "auth", "console"))),
}
PRESET_NAMES = {"1": "Localhost", "2": "Local custodian + cloud archive (GCP)", "3": "Completely cloud (GCP)",
                "custom": "Custom"}
#: what a preset declares for itself (the key backup is never assumed: the setup records it)
PRESET_DECLARED = {"1": {"console_exposure": "localhost"}, "2": {"console_exposure": "localhost"},
                   "3": {"console_exposure": "internet", "authenticator": True}}


class ConfigError(ValueError):
    """The config record is unreadable, or a request names something that is not there."""


def blank_declared() -> dict:
    return {"secure_channel": False, "authenticator": False, "key_backup": False, "console_exposure": ""}


def from_preset(preset: str, deployment: str = "", **declared) -> dict:
    if preset not in PRESETS:
        raise ConfigError(f"unknown preset {preset!r}: one of 1, 2, 3 (or start from the current config for custom)")
    d = {**blank_declared(), **PRESET_DECLARED[preset], **declared}
    return {"format": FORMAT, "deployment": deployment, "preset": preset, "services": dict(PRESETS[preset]),
            "declared": d}


TOP_KEYS = {"format", "deployment", "preset", "services", "declared"}
FLAGS = ("secure_channel", "authenticator", "key_backup")


def _norm(cfg) -> dict:
    """A config as validated, or ConfigError: the record is strict (a malformed or padded record is never trusted)."""
    if not isinstance(cfg, dict):
        raise ConfigError("the config is not a record")
    extra = set(cfg) - TOP_KEYS
    if extra:
        raise ConfigError(f"the config has unknown fields: {', '.join(sorted(map(str, extra)))}")
    if cfg.get("format") != FORMAT:
        raise ConfigError(f"the config is not an {FORMAT} record")
    if not isinstance(cfg.get("preset"), str) or cfg["preset"] not in PRESET_NAMES:
        raise ConfigError("the config's `preset` is missing or is not one of 1, 2, 3, custom")
    from .manifest import valid_deployment
    dep = cfg.get("deployment", "")
    if not isinstance(dep, str) or (dep and not valid_deployment(dep)):
        raise ConfigError("the config's `deployment` is not a deployment name (lower-case letters, digits and '-')")
    if not isinstance(cfg.get("services"), dict):
        raise ConfigError("the config has no `services` table")
    for n, v in cfg["services"].items():
        if not isinstance(n, str) or not isinstance(v, str) or v not in VALUES:
            raise ConfigError(f"service {n!r}: {v!r} is not one of {', '.join(VALUES)}")
    d = cfg.get("declared", {})
    if not isinstance(d, dict) or set(d) - set(blank_declared()):
        raise ConfigError("`declared` holds only: " + ", ".join(blank_declared()))
    for k in FLAGS:
        if k in d and not isinstance(d[k], bool):
            raise ConfigError(f"declared.{k} must be true or false")
    if "console_exposure" in d and (not isinstance(d["console_exposure"], str)
                                    or d["console_exposure"] not in ("",) + EXPOSURES):
        raise ConfigError(f"declared.console_exposure must be one of {', '.join(EXPOSURES)}")
    out = dict(cfg)
    out["services"] = dict(cfg["services"])
    out["declared"] = {**blank_declared(), **d}
    return out


# ---- the validator --------------------------------------------------------------------------------------------------

def _row(rule, message, *services):
    return {"rule": rule, "message": message, "services": list(services)}


def validate(cfg) -> dict:
    """`{"refusals": [...], "warnings": [...]}`; each row is `{rule, message, services}`. Pure: reads `cfg` only."""
    cfg = _norm(cfg)
    sv, dec = cfg["services"], cfg["declared"]
    ref, warn = [], []

    # ---- the shape of the record ----
    for name in sv:
        if name == "sudo":
            ref.append(_row("sudo-not-a-service", "sudo is never a service: it stays on your own machine, signed by "
                            "you, in every configuration", name))
        elif name not in BY_NAME:
            ref.append(_row("unknown-service", f"{name} is not a service of an archive", name))
    if ref:
        return {"refusals": ref, "warnings": warn}

    def at(n):
        return sv.get(n, OFF)

    for s in SERVICES:
        v = at(s.name)
        if s.hosted_only and v != OFF:
            ref.append(_row("hosted-only", f"{s.name} is mnem.com's own service; it is not available in an archive "
                            "you run yourself", s.name))
        elif not s.hosted_only and v == OFF and not s.optional:
            ref.append(_row("service-missing", f"{s.name} is needed ({s.what}) and cannot be off", s.name))
        elif v in (LOCAL, CLOUD) and v not in s.sides:
            where = "only in the cloud" if s.sides == (CLOUD,) else "only on this machine"
            ref.append(_row("wrong-side", f"{s.name} runs {where}; it cannot be set to {v}", s.name))
        elif v == BOTH and s.never_both:
            ref.append(_row("two-actors-one-key", f"{s.name} would run both here and in the cloud: that is two "
                            f"{'signers for one key' if s.holds else 'actors on one request book'}. "
                            "Pick one side", s.name))
        elif v == BOTH and len(s.sides) < 2:
            ref.append(_row("wrong-side", f"{s.name} runs only {'in the cloud' if s.sides == (CLOUD,) else 'on this machine'}"
                            "; it cannot run in both places", s.name))
    if ref:
        return {"refusals": ref, "warnings": warn}      # the cross-service rules read clean values

    # content plane: together, local or cloud (gcpplace.placeable)
    plane = [at(n) for n in CONTENT_PLANE]
    bad = gcpplace.placeable({n for n in CONTENT_PLANE if at(n) == CLOUD})
    if bad or BOTH in plane:
        ref.append(_row("content-plane-split", (bad or "the object store, Datastore, index and media server run on "
                        "one side, not both") + " (a local index cannot sign for a cloud bucket)", *CONTENT_PLANE))

    # a cloud service that needs the chain, with the chain on this machine
    if at("chain") == LOCAL:
        for s in SERVICES:
            if s.needs_chain and at(s.name) in (CLOUD, BOTH):
                ref.append(_row("cloud-cannot-reach-chain", f"{s.name} would run in the cloud but the chain runs on "
                                "this machine, which the cloud cannot reach. Move the chain to the cloud, or "
                                f"{s.name} to this machine", s.name, "chain"))

    # Q19b, by default: the pipeline and the console's own stack are not split
    if len({at(n) for n in PIPELINE}) > 1:
        ref.append(_row("pipeline-split", "the processor, watcher and ticker run together on one side: the watcher "
                        "wakes the processor and the ticker feeds both. Mixed placements are refused until a real "
                        "need appears", *PIPELINE))
    for n in ("custodian-session", "auth"):
        if at(n) != at("console"):
            ref.append(_row("console-stack-split", f"{n} runs on the same side as the console, not apart from it "
                            "(a mix beyond the table is refused until a real need appears)", n, "console"))

    # the key and the console
    hand, console = at("hand"), at("console")
    if hand == CLOUD and (console in (LOCAL, BOTH) or at("custodian-session") in (LOCAL, BOTH)) \
            and not dec["secure_channel"]:
        ref.append(_row("approvals-over-open-internet", "the hand (which holds the key) is in the cloud but the "
                        "console or its session is on this machine: your approvals would travel to the key holder "
                        "over the open internet. Declare a secure channel, or put them together", "hand", "console"))
    if hand == LOCAL and any(at(n) in (CLOUD, BOTH) for n in PIPELINE):
        ref.append(_row("processor-without-key", "the hand (the key) is on this machine but the processor runs in "
                        "the cloud: it would have no key to act with", "hand", "processor"))
    signer = at("custodian-signer")
    if signer == CLOUD and hand != CLOUD:
        ref.append(_row("two-signers-one-key", "a cloud signer is set but the hand is on this machine: two "
                        "signers for one key. Run the signer with a cloud hand, or turn it off", "custodian-signer",
                        "hand"))
    internet = console in (CLOUD, BOTH) or dec["console_exposure"] == "internet"
    if internet:
        if at("auth") != console:
            ref.append(_row("open-console", "the console is reachable from the internet but there is no auth "
                            "service on its side: that is an open custodian console", "console", "auth"))
        if not dec["authenticator"]:
            ref.append(_row("open-console", "the console is reachable from the internet and no authenticator is "
                            "set: logins would be a password alone", "console", "auth"))
    if hand in (CLOUD, BOTH) and not dec["key_backup"]:
        ref.append(_row("key-without-backup", "the key would live in the cloud with no encrypted backup recorded: "
                        "a lost secret has no recovery. Record the backup first", "hand"))

    if not ref:                                       # Q19b: what the table does not allow is refused, by default
        core = (at("chain"), plane[0], at("processor"), hand, at("console"))
        allowed = set()
        for p in "123":
            c = PRESETS[p]
            base = (c["chain"], c["index"], c["processor"], c["hand"], c["console"])
            allowed.add(base)
            allowed.add((BOTH,) + base[1:])                     # hybrid chain nodes (H3), here and in the cloud
        if dec["secure_channel"]:                               # a cloud hand, the console stack on this machine (preset 3's local read-only console is this case)
            allowed |= {(ch, CLOUD, CLOUD, CLOUD, side) for ch in (CLOUD, BOTH) for side in (LOCAL, BOTH)}
        if core not in allowed:
            ref.append(_row("beyond-the-table", "this mix of where the chain, the content plane, the processor "
                            "group, the hand and the console run is not one of the three presets or a variant the "
                            "plan allows. Mixes beyond the table are refused until a real need appears",
                            "chain", *CONTENT_PLANE, *PIPELINE, "hand", "console"))

    # ---- warnings ----
    if at("intake") == CLOUD and at("processor") == LOCAL:
        warn.append(_row("intake-waits-for-laptop", "the intake is in the cloud but the processor runs on this "
                         "machine: joins wait unseen while it sleeps or is off", "intake", "processor"))
    if hand == LOCAL and not dec["key_backup"]:
        warn.append(_row("local-key-without-backup", "the key lives only on this machine and no encrypted backup is "
                         "recorded: a lost disk is a lost key", "hand"))
    if at("door") in (LOCAL, BOTH):
        warn.append(_row("lan-door-open", "the LAN door is on: other machines on your network can reach what it "
                         "fronts", "door"))
    if dec["secure_channel"] and hand == CLOUD and console in (LOCAL, BOTH):
        warn.append(_row("secure-channel-declared", "you declared a secure channel between the console and the "
                         "cloud hand; arann cannot check it, so it is your word", "hand", "console"))
    return {"refusals": ref, "warnings": warn}


# ---- reading ---------------------------------------------------------------------------------------------------------

def path(data: Path) -> Path:
    return Path(data) / RECORD


def read(data: Path) -> Optional[dict]:
    p = path(data)
    if not os.path.lexists(p):
        return None
    try:
        plain = stat.S_ISREG(os.lstat(p).st_mode)
    except OSError as e:
        raise ConfigError(f"{p} is unreadable ({type(e).__name__})") from None
    if not plain:                                     # outside the try: its own sentence, never "unreadable (ConfigError)"
        raise ConfigError(f"{p} is not a plain file (a link, folder or device): remove it")
    try:
        body = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"{p} is unreadable ({type(e).__name__})") from None
    return _norm(body)


def reaches(name: str, cfg: dict) -> str:
    """Who can reach one service, as the person is told."""
    sv, dec = cfg["services"], cfg["declared"]
    v = sv.get(name, OFF)
    if v == OFF:
        return "not running"
    if v == BOTH:
        return "here (127.0.0.1) and in the cloud"
    if v == LOCAL:
        if name in ("intake", "console") and sv.get("door") == LOCAL:
            return "this machine, and your LAN through the door"
        if name == "console" and dec["console_exposure"] == "lan":
            return "declared for the LAN, but the door is off: this machine only (127.0.0.1)"
        if name == "console" and dec["console_exposure"] == "internet":
            return "the internet, behind login + authenticator"
        return "this machine only (127.0.0.1)"
    if name == "console":
        return "the internet, behind login + authenticator"
    if name in ("intake", "index", "media", "chain-relay"):
        return "the internet, gated (signed requests, tokens)"
    return "the cloud project only (not public)"


def key_place(cfg: dict) -> str:
    h = cfg["services"].get("hand", OFF)
    return {LOCAL: "this machine", CLOUD: "Secret Manager (the cloud)", BOTH: "TWO places (refused)",
            OFF: "nowhere (no hand)"}[h]


def summary(cfg) -> list:
    cfg = _norm(cfg)
    rows = []
    for s in SERVICES:
        if s.hosted_only and cfg["services"].get(s.name, OFF) == OFF:
            continue
        v = cfg["services"].get(s.name, OFF)
        rows.append({"service": s.name, "runs": v, "reach": reaches(s.name, cfg), "holds": s.holds if v != OFF else ""})
    return rows


# ---- plan: a request applied to the current config; writes nothing -----------------------------------------------------

def parse_sets(items) -> dict:
    """`service=value` pairs, exactly as typed: no folding of case or spaces, no service twice."""
    out = {}
    for item in items or ():
        name, eq, val = item.partition("=")
        if not eq:
            raise ConfigError(f"--set wants service=local|cloud|off|both, not {item!r}")
        if name in out:
            raise ConfigError(f"--set names {name} twice; say it once")
        out[name] = val
    return out


def apply_request(current: Optional[dict], *, preset: str = "", sets: Optional[dict] = None,
                  declared: Optional[dict] = None, deployment: str = "") -> dict:
    """The config the person asks for: a preset, or the current one, then per-service choices (`custom`) and declarations."""
    if preset and preset != "custom":
        cfg = from_preset(preset, deployment or (current or {}).get("deployment", ""))
    elif current is not None:
        cfg = _norm(current)
        if preset == "custom":
            cfg["preset"] = "custom"
    else:
        raise ConfigError("there is no config record yet: start from a preset (--preset 1|2|3)")
    cfg["services"] = dict(cfg["services"])
    for n, v in (sets or {}).items():
        if n not in BY_NAME and n != "sudo":
            raise ConfigError(f"{n} is not a service of an archive")
        cfg["services"][n] = v
        cfg["preset"] = "custom"
    cfg["declared"] = {**cfg["declared"], **{k: v for k, v in (declared or {}).items() if v is not None}}
    for k in cfg["declared"]:
        if k not in blank_declared():
            raise ConfigError(f"{k} is not something a config declares")
    return cfg


#: what a later RUN of a change must handle, by what the change touches (§6A.5); the plan only names them
CONSEQUENCES = (
    ("hand", "the custodian key moves between this machine and the cloud: only as the encrypted backup, the "
             "passphrase typed by you on your own screen, never in a chat"),
    ("intake", "the intake's address changes: open invites either keep forwarding or stop working; the plan will "
               "list every open invite"),
    ("chain", "the chain's validator seeds move only with the chain's own handover, never copied"),
    ("console", "the console's address changes: a domain change is a separate act of yours; DNS is never edited here"),
)


def digest(current: Optional[dict], requested: dict) -> str:
    """What the person's yes is bound to: the record as it is now and the record asked for. A record that moved, or a
    different request, is a different digest."""
    return journal.fingerprint({"from": current, "to": requested})


def plan(current: Optional[dict], requested: dict) -> dict:
    cur = _norm(current) if current is not None else None
    req = _norm(requested)
    changes = []
    for s in SERVICES:
        a = (cur["services"].get(s.name, OFF) if cur else None)
        b = req["services"].get(s.name, OFF)
        if cur is None or a != b:
            if cur is None and b == OFF:
                continue
            changes.append({"service": s.name, "from": a, "to": b})
    moved = {c["service"] for c in changes}
    notes = [t for n, t in CONSEQUENCES if n in moved and cur is not None]
    dec = [{"declared": k, "from": cur["declared"][k] if cur else None, "to": v}
           for k, v in req["declared"].items() if cur is None or cur["declared"][k] != v]
    return {"deployment": req.get("deployment", ""), "digest": digest(cur, req), "from_preset": cur.get("preset") if cur else None,
            "to_preset": req["preset"], "changes": changes, "declarations": dec, "when_run": notes,
            "validator": validate(req), "summary": summary(req), "key": key_place(req), "writes": "nothing"}


# ---- rendering ---------------------------------------------------------------------------------------------------------

def _table(cfg: dict) -> list:
    rows = summary(cfg)
    w = max(len(r["service"]) for r in rows)
    return [f"  {r['service']:<{w}}  {r['runs']:<6}  {r['reach']}" for r in rows]


def _verdict(v: dict) -> list:
    out = []
    for r in v["refusals"]:
        out.append(f"  REFUSED  [{r['rule']}] {r['message']}")
    for r in v["warnings"]:
        out.append(f"  warning  [{r['rule']}] {r['message']}")
    if not out:
        out.append("  no refusals, no warnings")
    return out


def render_show(cfg: Optional[dict], deployment: str) -> str:
    if cfg is None:
        return (f"{deployment}: no config record ({RECORD}). Nothing is assumed about where its services run.\n"
                "Plan one with: arann config plan " + deployment + " --preset 1|2|3")
    cfg = _norm(cfg)
    lines = [f"{deployment}: {PRESET_NAMES.get(cfg['preset'], cfg['preset'])}", *_table(cfg),
             f"  the custodian key lives: {key_place(cfg)}"]
    lines += ["validator:", *_verdict(validate(cfg))]
    return "\n".join(lines)


def render_plan(p: dict, deployment: str) -> str:
    lines = [f"{deployment}: plan (nothing is written or changed)",
             f"  from {p['from_preset'] or 'no record'} to {PRESET_NAMES.get(p['to_preset'], p['to_preset'])}"]
    if p["changes"]:
        lines.append("  moves:")
        lines += [f"    {c['service']}: {c['from'] if c['from'] is not None else '(none)'} -> {c['to']}"
                  for c in p["changes"]]
    else:
        lines.append("  moves: none")
    for d in p["declarations"]:
        lines.append(f"  declares {d['declared']}: {d['from']} -> {d['to']}")
    for t in p["when_run"]:
        lines.append(f"  when run: {t}")
    lines += ["after the change:", *[f"  {r['service']:<18} {r['runs']:<6} {r['reach']}" for r in p["summary"]],
              f"  the custodian key lives: {p['key']}", "validator:", *_verdict(p["validator"])]
    if p["validator"]["refusals"]:
        lines.append("this change cannot proceed as asked.")
    else:
        lines.append("it can proceed" + (" with your word on the warnings." if p["validator"]["warnings"] else "."))
    lines.append("To run it later is a separate step; this plan changed nothing.")
    return "\n".join(lines)


# ---- P6b: the setup's choice, and the one door that writes the record ------------------------------------------------------

#: per option, what §6A.2's last rows say; the table itself is read from the preset, never typed twice
OFFER_NOTES = {
    "1": {"exposure": "127.0.0.1; optionally your LAN through the door",
          "mandatory_local": "all of it", "optional": "the LAN door",
          "cost": "free: nothing runs in the cloud, no Google Cloud account needed"},
    "2": {"exposure": "console, hand and session: 127.0.0.1 only; intake, index, media and relay: the internet, gated "
                      "(signed requests, tokens)",
          "mandatory_local": "the hand, the console, the processor and the key",
          "optional": "which cloud services carry the intake and the index (custom)",
          "cost": "a Google Cloud project, billed to you"},
    "3": {"exposure": "everything on the internet; the console behind a login AND an authenticator",
          "mandatory_local": "nothing (and sudo is never a service anywhere)",
          "optional": "a local read-only console",
          "cost": "a Google Cloud project, billed to you"},
    "custom": {"exposure": "whatever you choose, per service; the validator refuses what cannot work",
               "mandatory_local": "decided by the validator", "optional": "every choice",
               "cost": "depends on the choices"},
}
DEFAULT_PRESET = "3"                                   # §6A.3, decided (D-tenant)
#: placed by nothing built yet (§6A.6 "Not built"): a cloud choice for these is recorded and PLANNED, never run here
NOT_BUILT_IN_CLOUD = ("console", "hand", "custodian-session", "auth", "processor", "watcher", "ticker", "custodian-signer")


def offer() -> list:
    """The setup's chat step: each option with its own table. Reads nothing of any archive."""
    out = []
    for pid in ("1", "2", "3"):
        cfg = from_preset(pid)
        out.append({"id": pid, "title": PRESET_NAMES[pid], "default": pid == DEFAULT_PRESET, "table": summary(cfg),
                    "key": key_place(cfg), **OFFER_NOTES[pid]})
    out.append({"id": "custom", "title": PRESET_NAMES["custom"], "default": False,
                "table": [{"service": s.name, "runs": "/".join(x for x in s.sides) + (" or off" if s.optional else ""),
                           "reach": s.what, "holds": s.holds} for s in SERVICES if not s.hosted_only],
                "key": "wherever the hand runs", **OFFER_NOTES["custom"]})
    return out


def render_offer(deployment: str = "<archive>") -> str:
    lines = ["Where should this archive run? Each service runs on this machine or in the cloud (Google Cloud is the "
             "default cloud). Choose one; you can change it later, as a plan first and a run after.", ""]
    for o in offer():
        lines.append(f"{o['id']}  {o['title']}" + ("   (the default for a new archive)" if o["default"] else ""))
        for r in o["table"]:
            lines.append(f"     {r['service']:<18} {r['runs']:<14} {r['reach']}")
        lines += [f"     the custodian key lives: {o['key']}", f"     exposure: {o['exposure']}",
                  f"     must stay on this machine: {o['mandatory_local']}", f"     optional: {o['optional']}",
                  f"     you need: {o['cost']}", ""]
    lines.append(f"Plan one (nothing is written): arann config plan {deployment} --preset 1|2|3")
    return "\n".join(lines)


def setup_card(deployment: str = "<archive>") -> dict:
    """The Archivist's chat step, in the shape of the other step cards (`state: ready`, an `ask`, no command until a plan
    exists: the command carries the plan's digest)."""
    return {"step": "where", "title": "Where your archive runs", "state": "ready", "options": offer(),
            "lines": render_offer(deployment).splitlines(),
            "ask": "Which: 1 Localhost, 2 Local custodian + cloud archive, 3 Completely cloud, or Custom?",
            "signs": "nothing: it writes a record of your choice, and moves no service"}


class SetupRefused(ConfigError):
    """The apply door will not write this record; nothing was written."""


def enforce_setup(cfg: dict) -> None:
    """What setup insists on beyond the validator. A preset is what it says it is, and preset 3 carries its
    authenticator: it cannot be declared away."""
    cfg = _norm(cfg)
    p = cfg["preset"]
    if p in PRESETS and cfg["services"] != {**{s.name: OFF for s in SERVICES}, **PRESETS[p]}:
        raise SetupRefused(f"the record says preset {p} but its services are not preset {p}'s: say `custom`, or ask for "
                           f"the preset as it is")
    if p == "3" and cfg["declared"]["authenticator"] is not True:
        raise SetupRefused("preset 3 puts the console on the internet: its authenticator is part of the preset and "
                           "cannot be declared away")
    if p in ("1", "2") and cfg["declared"]["console_exposure"] not in ("", "localhost", "lan"):
        raise SetupRefused(f"preset {p} keeps the console on this machine; an internet console is preset 3 or custom")


def write_record(data: Path, cfg: dict) -> Path:
    """The only writer of `config.json`. Atomic (a temp file, flushed, then renamed), 0600, never through a link, and
    refuses a record the validator refuses or one holding key material. Callers go through `apply_setup`."""
    cfg = _norm(cfg)
    v = validate(cfg)
    if v["refusals"]:
        raise SetupRefused("the validator refuses this record: " + "; ".join(f"[{r['rule']}]" for r in v["refusals"]))
    found = keyscan.scan_value(cfg)
    if found:
        raise SetupRefused("refusing to write the config: it would hold key material at " + "; ".join(map(str, found)))
    target = path(data)
    if os.path.lexists(target) and not stat.S_ISREG(os.lstat(target).st_mode):
        raise SetupRefused(f"{target} is not a plain file (a link, folder or device): remove it")
    Path(data).mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")      # ours alone: never another writer's
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as e:
        raise SetupRefused(f"cannot make a private temp file beside the record ({type(e).__name__})") from None
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(cfg, indent=2, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        with __import__("contextlib").suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def apply_setup(data: Path, requested: dict, *, yes: bool, expect: Optional[str]) -> dict:
    """The apply door. Writes `config.json` only on `yes` and the plan's digest; plans afresh from what is on disk now, so a
    record that moved since the plan is refused. A first record, or the same services with other declarations: a change of
    where a service runs is `config run` (P6c), never this."""
    req = _norm(requested)
    with journal._locked(Path(data)):               # read, check and write as one: no run or second apply in between
        return _apply_locked(Path(data), req, yes, expect)


def _apply_locked(data: Path, req: dict, yes: bool, expect: Optional[str]) -> dict:
    cur = read(data)
    pl = plan(cur, req)
    j = journal.open_move(data)
    if j is not None:
        raise SetupRefused(f"{j.body.get('direction')} {j.move_id} is open for this archive: finish or undo it first; "
                           "nothing was written")
    if not yes:
        raise SetupRefused("writing the record needs your yes: --yes, with the plan's digest (--expect)")
    if not expect or expect != pl["digest"]:
        raise SetupRefused("that is not the plan you were shown (the record or the request changed): plan again and "
                           "say yes to the new digest; nothing was written")
    enforce_setup(req)                                # first: its sentence is the specific one (preset 3's authenticator)
    if pl["validator"]["refusals"]:
        raise SetupRefused("the validator refuses this: " + "; ".join(f"[{r['rule']}]" for r in pl["validator"]["refusals"]))
    if cur is not None and pl["changes"]:
        raise SetupRefused("this would move where a service runs: that is `arann config run` (plan it, then run it); "
                           "this door only writes a first record or a declaration")
    if cur is not None and not pl["declarations"] and cur["preset"] == req["preset"]:
        return {"status": "already", "digest": pl["digest"], "path": str(path(data))}
    p = write_record(data, req)
    return {"status": "written", "digest": pl["digest"], "path": str(p), "moved": "nothing"}


def planned_cloud_steps(cfg: dict, deployment: str) -> list:
    """For a cloud choice: the steps that WOULD put it there, printed, never run by this module or by setup."""
    cfg = _norm(cfg)
    cloud = [n for n, v in cfg["services"].items() if v in (CLOUD, BOTH)]
    if not cloud:
        return []
    steps = [f"PLANNED, not run: {n} would run in the cloud" for n in cloud]
    steps.append(f"PLANNED, not run: arann apply {deployment} plans the Google Cloud items one at a time, each on your "
                 "yes; this setup touches no project, domain or tenant")
    gap = [n for n in cloud if n in NOT_BUILT_IN_CLOUD]
    if gap:
        steps.append("not built yet (P6d): " + ", ".join(gap) + " cannot be placed in the cloud by arann today")
    return steps

#!/usr/bin/env python3
"""The chain report: a 60-second narrated video about a mnem chain's health and its books.

    chain_report.py --config <deployment.json> [--out DIR] [--facts-only]

Everything deployment-specific comes from the config (see ../examples/deployment.example.json and SKILL.md):
the content index, the Reading Room and its archive, the channels and their books, the genesis hash, the target
block time, the brand (logo, fonts, palette, music bed), the voice, the pronunciation lexicon, the check-in log,
and an optional catalogue hook.

Read-only. Facts come from public or local sources only:
  - the content index's /acl/status (public): chain head, finalized head, the index's own lag threshold;
  - the Reading Room on this machine: each joined book's head commit and size history.
Network reads go through curl, not urllib: some Pythons ship without a certificate store.

HEALTH. Each run is a CHECK-IN. It compares this check-in with the last one at least `checkin_every_s` old
(default 300 s): blocks moved and seconds passed give the average block time, against the target.
  healthy     blocks moving, average within slow_factor x target, finality lag within the index's threshold
  concerning  slower than slow_factor x target, or finality lagging, or the index says not ok
  stalled     no new block since the last check-in
A check-in is recorded at most once every `checkin_every_s`, one JSON line each in `checkin_log`.

--facts-only prints the facts (with the health verdict) as JSON and renders nothing. A full run needs Pillow and
numpy in this Python, ffmpeg/ffprobe on PATH, and the voice engine from the config: Kokoro or macOS `say` for
`language: en` (the default), Indic-TTS (tts_tamil.py, through the tamil_normalise.py diction layer) for `language: ta`.
"""
import argparse
import json
import math
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
W, H, FPS, DUR = 1280, 720, 25, 60.0
NUMBER_WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve"]
DEFAULT_SAY_VOICES = ["Ava (Premium)", "Zoe (Premium)", "Ava (Enhanced)", "Zoe (Enhanced)", "Allison (Enhanced)",
                      "Susan (Enhanced)", "Serena (Premium)", "Kate (Enhanced)", "Samantha (Enhanced)", "Samantha"]


# ---------------- config ----------------
def load_config(path):
    path = Path(path).expanduser().resolve()
    cfg = json.loads(path.read_text())
    cfg["_dir"] = path.parent
    return cfg


def cpath(cfg, p):
    """A config path: `~` expanded, relative paths taken from the config file's folder."""
    if not p:
        return None
    q = Path(str(p)).expanduser()
    return q if q.is_absolute() else (cfg["_dir"] / q).resolve()


def tz(cfg):
    name = cfg.get("timezone")
    if not name:
        return datetime.now().astimezone().tzinfo
    if name.upper() == "UTC":
        return timezone.utc
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def now_local(cfg):
    return datetime.now(tz(cfg))


# ---------------- facts ----------------
def _get(url, timeout):
    r = subprocess.run(["curl", "-sS", "-f", "-m", str(timeout), "--", url], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"curl {r.returncode}: {r.stderr.strip()[:120]}")
    return json.loads(r.stdout)


def _checkins(log):
    if not log.exists():
        return []
    return [json.loads(ln) for ln in log.read_text().splitlines() if ln.strip()]


def health(cfg, st, record=True):
    target = float(cfg.get("target_block_seconds", 6.0))
    every = float(cfg.get("checkin_every_s", 300))
    slow = float(cfg.get("slow_factor", 1.25))
    log = cpath(cfg, cfg.get("checkin_log") or "chain-checkins.jsonl")
    now = time.time()
    rows = _checkins(log)
    prev = next((r for r in reversed(rows) if now - r["at"] >= every), None)
    if record and (not rows or now - rows[-1]["at"] >= every):   # a check-in at most every `every` seconds
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            f.write(json.dumps({"at": round(now), "block": st["chain_head"], "finalized": st["finalized_head"]}) + "\n")
    out = {"now_block": st["chain_head"], "finalized": st["finalized_head"], "finality_lag": st.get("finality_lag"),
           "target": target, "index_ok": st.get("ok")}
    if not prev:
        out.update(state="first check-in",
                   say=f"First check-in: block #{st['chain_head']:,}. The next report compares against it.")
        return out
    db, dt = st["chain_head"] - prev["block"], now - prev["at"]
    avg = dt / db if db > 0 else None
    since = datetime.fromtimestamp(prev["at"], tz(cfg)).strftime("%H:%M")
    out.update(last_block=prev["block"], last_at=since, blocks=db, seconds=round(dt), avg=round(avg, 2) if avg else None)
    lag_bad = (st.get("finality_lag") or 0) > st.get("max_finality_lag_blocks", 20)
    if db <= 0:
        state, why = "stalled", f"no new block since {since} (still #{prev['block']:,})"
    elif avg > target * slow or lag_bad or not st.get("ok"):
        state = "concerning"
        why = "; ".join(x for x in [
            f"blocks are slow: {avg:.2f} s on average against {target:g} s" if avg > target * slow else "",
            f"finality is {st.get('finality_lag')} blocks behind" if lag_bad else "",
            _index_trouble(st) if not st.get("ok") else ""] if x)
    else:
        state, why = "healthy", (f"{avg:.2f} s per block against the {target:g} s target; "
                                 f"finality {st.get('finality_lag')} blocks behind")
    out.update(state=state, say=f"Last check-in {since} was block #{prev['block']:,}; now #{st['chain_head']:,}: "
                                f"{db:,} blocks in {dt / 60:.0f} min. {state.capitalize()}: {why}.")
    return out


def _index_trouble(st):
    """Why the index is not ok, in words — never "reports: None"."""
    if "ok" not in st:
        return "the index did not say whether it is ok"
    return f"the index reports: {st['reason']}" if st.get("reason") else "the index reports a problem"


def facts(cfg, record=True):
    """Everything the report shows about the chain. `record=False` (--facts-only) reads without logging a check-in,
    so asking "is it healthy" never moves the baseline the next report compares against."""
    target = float(cfg.get("target_block_seconds", 6.0))
    index = cfg["index_url"].rstrip("/")
    out = {"chain": cfg.get("chain_name", "the"), "genesis": cfg.get("genesis", ""), "target": target,
           "at": now_local(cfg).strftime("%H:%M %Z · %a %d %b")}
    try:
        try:
            st = _get(index + "/acl/status", 20)
        except Exception:      # the index may be waking up (a scale-to-zero host): one more try
            time.sleep(3)
            st = _get(index + "/acl/status", 30)
        out["status"] = st
        out["health"] = health(cfg, st, record=record)
        out["age_hours"] = round(st["chain_head"] * target / 3600, 1)   # the chain's age from its head and target
    except Exception as e:
        out["status"] = None
        out["health"] = {"state": "unknown",
                         "say": f"The content index did not answer ({type(e).__name__}); no block reading this time."}
    room = cfg.get("room") or {}
    base = f"{room['base_url'].rstrip('/')}/api/archives/{room['archive']}" if room.get("base_url") else None
    books = {}
    if base:
        try:
            for b in _get(base + "/books", 30):
                books[b["uuid"]] = b
        except Exception:
            pass
    chans = []
    for c in cfg.get("channels", []):
        uuid = c.get("book_uuid") or ""
        row = {"channel": c.get("channel"), "name": c["name"], "what": c.get("what", ""), "book": uuid[:8]}
        if uuid in books:
            try:
                s = _get(f"{base}/books/{uuid}/stats", 30)
                h = s.get("history") or {}
                tot = h.get("totals") or {}
                size = (h.get("size_series") or [[0, 0]])[-1][1]
                row.update(commits=tot.get("commits", 0), files=tot.get("added", 0) - tot.get("removed", 0),
                           bytes=size, head=(s.get("head") or "")[9:17] or None, last=h.get("last_at"))
            except Exception:
                row["note"] = "book read timed out"
        chans.append(row)
    out["channels"] = chans
    out["anchored_bytes"] = sum(c.get("bytes") or 0 for c in chans)
    out["commits"] = sum(c.get("commits") or 0 for c in chans)
    out["catalogue"] = catalogue(cfg)
    return out


def catalogue(cfg):
    """The optional catalogue hook: a JSON file, or a command printing JSON, of the shape
    {"items": int, "hours": float, "latest": [title, ...], "themes": [name, ...], "stats": [{"value", "label"}]}.
    Absent or failing -> None, and the catalogue scenes are left out."""
    hook = cfg.get("catalogue") or {}
    try:
        if hook.get("json"):
            data = json.loads(cpath(cfg, hook["json"]).read_text())
        elif hook.get("command"):
            cmd = hook["command"]
            cmd = shlex.split(cmd) if isinstance(cmd, str) else [str(Path(x).expanduser()) if x.startswith("~") else x
                                                                   for x in cmd]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=int(hook.get("timeout_s", 120)))
            if r.returncode:
                raise RuntimeError(r.stderr.strip()[:200])
            data = json.loads(r.stdout)
        else:
            return None
    except Exception as e:
        print(f"catalogue hook failed, its scenes are left out: {e}", file=sys.stderr)
        return None
    return {"items": int(data.get("items") or 0), "hours": float(data.get("hours") or 0),
            "latest": list(data.get("latest") or []), "themes": list(data.get("themes") or []),
            "stats": list(data.get("stats") or [])}


# ---------------- the script, from the facts ----------------
def n_words(k):
    return NUMBER_WORDS[k] if 0 <= k < len(NUMBER_WORDS) else f"{k:,}"


def size(b):
    return f"{b / 1e9:.2f} GB" if b > 1e9 else f"{b / 1e6:.1f} MB" if b > 1e6 else f"{b / 1e3:.1f} KB"


def script(cfg, c):
    h, st = c.get("health") or {}, c.get("status") or {}
    name = cfg.get("chain_name", "the")
    target = float(cfg.get("target_block_seconds", 6.0))
    target_said = f"{n_words(int(target)).lower()}-second" if target == int(target) and target < 13 else f"{target:g}-second"
    now = now_local(cfg)
    part = "morning" if now.hour < 12 else "afternoon" if now.hour < 17 else "evening"
    lines = [("title", f"Good {part}. This is the {name} chain report for {now.strftime('%-I:%M %p').lower()}, "
                       f"{now.strftime('%A %-d %B')}.")]
    state = h.get("state", "unknown")
    if h.get("last_block") is not None:
        lines.append(("health", f"The chain is {state}. Since the last check-in at {h['last_at']}, it moved from block "
                                f"{h['last_block']:,} to {h['now_block']:,}: {h['blocks']:,} blocks in "
                                f"{round(h['seconds'] / 60)} minutes."))
        if h.get("avg"):
            lag = h.get("finality_lag")
            lines.append(("pace", f"That is {h['avg']:.2f} seconds a block, against a {target_said} target, and finality "
                                  f"is {lag} block{'s' if lag != 1 else ''} behind."))
    elif st:
        lines.append(("health", f"The chain is at block {st['chain_head']:,}, finalized at {st['finalized_head']:,}. "
                                f"This is the first check-in; the next report compares against it."))
    else:
        lines.append(("health", "The content index did not answer this time, so there is no block reading in this report."))
    if c.get("age_hours") is not None:
        lines.append(("age", f"The {name} chain is {c['age_hours']:.0f} hours old."))
    chans = c.get("channels", [])
    if chans:
        full = [x for x in chans if x.get("commits")]
        big = max(full, key=lambda x: x.get("bytes") or 0, default=None)
        live = f"{n_words(len(chans))} channel{'s are' if len(chans) != 1 else ' is'} live."
        if full:
            live += (f" {size(c.get('anchored_bytes') or 0)} is anchored in {c.get('commits', 0)} signed commits"
                     + (f", most of it in {' '.join(big['name'].replace('·', ' ').split())}." if big else "."))
        lines.append(("channels", live))
    cat = c.get("catalogue")
    hook = cfg.get("catalogue") or {}
    if cat is not None:
        noun = hook.get("noun", "items")
        lines.append(("archive", f"The catalogue holds {cat['items']} {noun}, {cat['hours']:.1f} hours of programming."))
        if cat["latest"]:
            lines.append(("latest", f"{hook.get('latest_said', 'Latest')}: {cat['latest'][0].split('|')[0].strip()}."))
        if cat["themes"]:
            th = cat["themes"][:3]
            lines.append(("themes", "Themes: " + (", ".join(th[:-1]) + " and " + th[-1] if len(th) > 1 else th[0]) + "."))
    lines.append(("end", cfg.get("sign_off", "That's the chain for now. Back at the top of the hour.")))
    return lines


def language(cfg):
    """The narration language: "en" (default; Kokoro) or "ta" (Tamil; the diction layer + Indic-TTS)."""
    return (cfg.get("language") or "en").lower()


WEEKDAY_TA = ["திங்கட்கிழமை", "செவ்வாய்க்கிழமை", "புதன்கிழமை", "வியாழக்கிழமை", "வெள்ளிக்கிழமை", "சனிக்கிழமை",
              "ஞாயிற்றுக்கிழமை"]
MONTH_TA = ["", "ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்",
            "நவம்பர்", "டிசம்பர்"]
STATE_TA = {"healthy": "சீராக இயங்குகிறது", "concerning": "கவனிக்க வேண்டிய நிலையில் உள்ளது", "stalled": "நின்றுவிட்டது",
            "first check-in": "முதல் சரிபார்ப்பில் உள்ளது", "unknown": "நிலை தெரியவில்லை"}


def size_ta(b):
    return f"{b / 1e9:.1f} ஜிகாபைட்" if b > 1e9 else f"{b / 1e6:.1f} மெகாபைட்" if b > 1e6 else f"{b / 1e3:.1f} கிலோபைட்"


def script_ta(cfg, c):
    """The same facts as script(), in Tamil. Kept short: Tamil numbers run long and the report is 60 seconds, so the
    voice gives the current figures and the screen keeps the rest (from-block, finality, per-channel rows). Digits
    stay digits: the diction layer (tamil_normalise.py, run by tts_tamil.py) says them, and the caption shows them
    as written. No greeting word: the title says what and when (a greeting is the person's call, agreed by ear)."""
    h, st = c.get("health") or {}, c.get("status") or {}
    name = cfg.get("chain_name_ta") or cfg.get("chain_name", "")
    title = cfg.get("title_ta", "சங்கிலி அறிக்கை")
    target = float(cfg.get("target_block_seconds", 6.0))
    now = now_local(cfg)
    part = "காலை" if now.hour < 12 else "மதியம்" if now.hour < 17 else "மாலை"
    clock = f"{now.strftime('%-I')} மணி" + (f" {now.minute} நிமிடம்" if now.minute else "")
    lines = [("title", f"{name} {title}. {part} {clock}, {WEEKDAY_TA[now.weekday()]}, "
                       f"{MONTH_TA[now.month]} {now.day}.".strip())]
    state = STATE_TA.get(h.get("state", "unknown"), h.get("state", ""))
    if h.get("last_block") is not None:
        lines.append(("health", f"சங்கிலி {state}. {h['last_at']} மணியிலிருந்து {round(h['seconds'] / 60)} நிமிடங்களில் "
                                f"{h['blocks']:,} தொகுதிகள்."))
        if h.get("avg"):
            lines.append(("pace", f"ஒரு தொகுதிக்குச் சராசரி {h['avg']:.1f} வினாடி; இலக்கு {target:g}. இறுதி உறுதிப்பாடு "
                                  f"{h.get('finality_lag')} தொகுதி பின்னால்."))
    elif st:
        lines.append(("health", f"சங்கிலி {st['chain_head']:,}-ஆம் தொகுதியில் உள்ளது. இது முதல் சரிபார்ப்பு; "
                                f"அடுத்த அறிக்கை இதனுடன் ஒப்பிடும்."))
    else:
        lines.append(("health", "இந்த முறை உள்ளடக்க அட்டவணை பதில் தரவில்லை; தொகுதி அளவீடு இல்லை."))
    if c.get("age_hours") is not None:
        lines.append(("age", f"{name} சங்கிலிக்கு வயது {c['age_hours']:.0f} மணி நேரம்.".strip()))
    chans = c.get("channels", [])
    if chans:
        live = "ஒரு அலைவரிசை இயங்குகிறது" if len(chans) == 1 else f"{len(chans)} அலைவரிசைகள் இயங்குகின்றன"
        if any(x.get("commits") for x in chans):
            live += f"; {c.get('commits', 0)} பதிவுகளில் {size_ta(c.get('anchored_bytes') or 0)} நங்கூரமிடப்பட்டுள்ளது"
        lines.append(("channels", live + "."))
    cat = c.get("catalogue")
    hook = cfg.get("catalogue") or {}
    if cat is not None:
        noun = hook.get("noun_ta", "பதிவுகள்")
        lines.append(("archive", f"பட்டியலில் {cat['items']} {noun}, {cat['hours']:.1f} மணி நேரம்."))
        if cat["latest"]:
            lines.append(("latest", f"{hook.get('latest_said_ta', 'சமீபத்தியது')}: {cat['latest'][0].split('|')[0].strip()}."))
        if cat["themes"]:
            th = cat["themes"][:3]
            lines.append(("themes", "கருப்பொருள்கள்: " + (", ".join(th[:-1]) + " மற்றும் " + th[-1] if len(th) > 1 else th[0])
                          + "."))
    lines.append(("end", cfg.get("sign_off_ta", "இப்போதைக்கு இவ்வளவுதான். அடுத்த மணி நேரத்தில் சந்திப்போம்.")))
    return lines


def script_for(cfg, c):
    return script_ta(cfg, c) if language(cfg) == "ta" else script(cfg, c)


# ---------------- the voice ----------------
def lexicon(cfg):
    p = cpath(cfg, cfg.get("lexicon"))
    if not p or not p.exists():
        return {}, None
    return {w: v for w, v in json.loads(p.read_text()).items() if not w.startswith("_")}, p


def _wordish(ch):
    """A character that continues a word: a letter, digit, `_`, or a combining mark (Python's `\\w` leaves marks
    out, so a Tamil vowel sign would read as a word edge under a plain `\\b`)."""
    import unicodedata
    return ch.isalnum() or ch == "_" or unicodedata.category(ch).startswith("M")


def name_spans(words, text):
    """[(start, end)] of every lexicon word in `text` as a WHOLE word (longest first, case-insensitive), so an entry
    `ann` never changes "channels". Kept in step with tts_kokoro.name_spans (that file runs in its own venv)."""
    import re
    if not words:
        return []
    pat = re.compile("|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)), re.I)
    out, i = [], 0
    while (m := pat.search(text, i)):
        a, b = m.span()
        if (a == 0 or not _wordish(text[a - 1])) and (b == len(text) or not _wordish(text[b])):
            out.append((a, b))
            i = b
        else:
            i = a + 1
    return out


def say_as(text, lex=None, respell=False):
    """How a sentence is SPOKEN (the caption keeps the written form). With Kokoro the lexicon's IPA is applied by
    tts_kokoro.py; for the macOS fallback a lexicon entry's optional `respell` is substituted here, whole words only."""
    text = text.replace("#", "number ")
    if respell and lex:
        by_word = {w.lower(): v["respell"] for w, v in lex.items() if v.get("respell")}
        for a, b in reversed(name_spans(by_word, text)):
            text = text[:a] + by_word[text[a:b].lower()] + text[b:]
    return text


def pick_say_voice(cfg):
    v = cfg.get("voice") or {}
    want = ([v["say_voice"]] if v.get("say_voice") else []) + v.get("say_voices", DEFAULT_SAY_VOICES)
    have = subprocess.run(["say", "-v", "?"], capture_output=True, text=True).stdout
    names = {ln.split("  ")[0].strip() for ln in have.splitlines()}
    return next((x for x in want if x in names), "Samantha")


def speak(cfg, lines, tmp):
    """Each sentence to its own clip, so scenes can follow the voice; returns [(scene, text, wav, dur)].
    Kokoro when configured and installed; macOS `say` only as the fallback."""
    v = cfg.get("voice") or {}
    if language(cfg) == "ta":
        return speak_ta(cfg, lines, tmp)
    lex, lex_path = lexicon(cfg)
    raw = tmp / "tts"
    kpy = cpath(cfg, v.get("kokoro_python"))
    use_kokoro = v.get("engine", "kokoro") == "kokoro" and kpy and kpy.exists()
    if use_kokoro:
        spoken = [say_as(t) for _, t in lines]
        cmd = [str(kpy), str(HERE / "tts_kokoro.py"), v.get("voice", "af_bella"), v.get("lang", "en-us"), str(raw),
               "--model-dir", str(cpath(cfg, v.get("kokoro_model_dir") or "~/.models/kokoro"))]
        if lex_path:
            cmd += ["--lexicon", str(lex_path)]
        if v.get("speed"):
            cmd += ["--speed", str(v["speed"])]
        r = subprocess.run(cmd, input=json.dumps(spoken), text=True, capture_output=True)
        if r.returncode:
            print(f"Kokoro failed, falling back to say: {r.stderr.strip()[-300:]}", file=sys.stderr)
    say_voice = None
    out = []
    for k, (scene, text) in enumerate(lines):
        src, wav = raw / f"{k}.wav", tmp / f"{k}.wav"
        if not src.exists():   # the fallback
            if not shutil.which("say"):
                raise SystemExit(
                    "no TTS engine available: Kokoro is not configured or did not produce audio (voice.engine "
                    "'kokoro' needs voice.kokoro_python — see SKILL.md, \"Install Kokoro\"), and the macOS `say` "
                    "fallback is not on this machine. Install Kokoro, or run --facts-only for the text verdict.")
            say_voice = say_voice or pick_say_voice(cfg)
            src = tmp / f"{k}.aiff"
            subprocess.run(["say", "-v", say_voice, "-r", str(v.get("say_rate", 172)), "-o", str(src),
                            say_as(text, lex, respell=True)], check=True)
        out.append(_clip(scene, text, src, wav))
    return out


def _clip(scene, text, src, wav):
    """A voice clip as 48 kHz stereo, with its length."""
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-ar", "48000", "-ac", "2", str(wav)], check=True)
    d = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
                             capture_output=True, text=True).stdout)
    return scene, text, wav, d


def speak_ta(cfg, lines, tmp):
    """Tamil: tts_tamil.py (Indic-TTS) in its own venv, every sentence through the diction layer with the deployment's
    Tamil lexicon. There is no `say` fallback: an English voice reading Tamil would not match the Tamil captions."""
    v = cfg.get("voice") or {}
    py = cpath(cfg, v.get("indictts_python"))
    if not py or not py.exists():
        raise SystemExit("language 'ta' needs the Indic-TTS voice: set voice.indictts_python (see SKILL.md, \"Install "
                         "Indic-TTS for Tamil\"), or run --facts-only for the text verdict.")
    raw = tmp / "tts"
    cmd = [str(py), str(HERE / "tts_tamil.py"), v.get("speaker", "female"), str(raw),
           "--model-dir", str(cpath(cfg, v.get("indictts_model_dir") or "~/.models/indictts/ta"))]
    lex = cpath(cfg, cfg.get("tamil_lexicon"))
    if lex:
        cmd += ["--lexicon", str(lex)]
    if cfg.get("tamil_unknown_log"):
        cmd += ["--unknown-log", str(cpath(cfg, cfg["tamil_unknown_log"]))]
    r = subprocess.run(cmd, input=json.dumps([t for _, t in lines], ensure_ascii=False), text=True, capture_output=True)
    if r.returncode:
        raise SystemExit(f"the Tamil voice failed: {r.stderr.strip()[-400:]}")
    return [_clip(scene, text, raw / f"{k}.wav", tmp / f"{k}.wav") for k, (scene, text) in enumerate(lines)]


# ---------------- the picture ----------------
class Look:
    """The brand, resolved from the config: fonts, palette, the mark."""

    def __init__(self, cfg):
        from PIL import Image, ImageFont
        b = cfg.get("brand") or {}
        fonts = b.get("fonts") or {}
        fdir = cpath(cfg, fonts.get("dir") or ".")
        self._font = lambda name, s: ImageFont.truetype(str(fdir / name), s)
        self.fd, self.ft, self.fm = fonts["display"], fonts["text"], fonts["mono"]
        pal = b.get("palette") or {}
        rgb = lambda x: tuple(int(x.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        self.six = [rgb(x) for x in pal.get("six", ["#ff2ec4", "#00f0ff", "#b8ff2e", "#ffc800", "#a06eff", "#ff6e40"])]
        self.ink = rgb(pal.get("ink", "#efe6ff"))
        self.dim = rgb(pal.get("dim", "#a993d6"))
        self.stop = rgb(pal.get("stop", "#ff5a7a"))
        self.night = [rgb(x) for x in pal.get("night", ["#100026", "#3a0c6e"])]
        self.field = rgb(pal.get("field", "#3a1e6e"))
        self.panel = rgb(pal.get("panel", "#0d041d"))
        self.track = rgb(pal.get("track", "#22123f"))
        self.num, self.ok, self.warn = self.six[2], self.six[1], self.six[3]
        self.title = b.get("title", "chain report")
        self.end_card = b.get("end_card", "back at the top of the hour")
        self.runtime = cfg.get("runtime_label", "")
        self.genesis = cfg.get("genesis", "")
        self.target = float(cfg.get("target_block_seconds", 6.0))
        logo = cpath(cfg, b.get("logo_png"))
        mk = cpath(cfg, b.get("mark_png")) or logo
        self.logo = Image.open(logo).convert("RGBA") if logo and logo.exists() else None
        self.markimg = Image.open(mk).convert("RGBA") if mk and mk.exists() else self.logo

    def DISPLAY(self, s):
        return self._font(self.fd, s)

    def TEXT(self, s):
        return self._font(self.ft, s)

    def MONO(self, s):
        return self._font(self.fm, s)


def background(L):
    import numpy as np
    from PIL import Image, ImageDraw
    y, x = np.mgrid[0:H, 0:W]
    t = ((x / W) + (y / H)) / 2
    a, b = np.array(L.night[0]), np.array(L.night[1])
    img = Image.fromarray((a + (b - a) * t[..., None]).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)
    hx = (L.genesis[2:] if L.genesis.startswith("0x") else L.genesis) or "0"
    hx = (hx * (300 // len(hx) + 1))[:300]
    f = L.MONO(15)
    for row in range(0, H, 22):   # the genesis-hash field, faint
        d.text((-((row * 7) % 60), row), hx, font=f, fill=L.field)
    return img


def scaled(img, width):
    from PIL import Image
    if img is None:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    return img.resize((width, int(img.height * width / img.width)), Image.LANCZOS)


def rule(L, d, x, y, w):
    for i, c in enumerate(L.six):
        d.rectangle([x + i * w / 6, y, x + (i + 1) * w / 6 - 1, y + 4], fill=c)


def dtext(L, d, xy, s, size_, fill, center=False):
    """Display text; each " · " is drawn as a centred dot (display faces often have no middle dot)."""
    parts, x, y = s.split(" · "), xy[0], xy[1]
    fd = L.DISPLAY(size_)
    widths = [d.textlength(p_, font=fd) for p_ in parts]
    sep = size_ * 0.7
    total = sum(widths) + sep * (len(parts) - 1)
    if center:
        x -= total / 2
    for i, p_ in enumerate(parts):
        d.text((x, y), p_, font=fd, fill=fill)
        x += widths[i]
        if i < len(parts) - 1:
            r_ = max(2, size_ * 0.07)
            cx, cy = x + sep / 2, y + size_ * 0.62
            d.ellipse([cx - r_, cy - r_, cx + r_, cy + r_], fill=fill)
            x += sep


def ease(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def caption(L, d, text, alpha):
    if alpha <= 0:
        return
    f = L.TEXT(25)
    lines, cur = [], ""
    for w_ in text.split():
        if d.textlength(cur + " " + w_, font=f) > W * 0.78:
            lines.append(cur)
            cur = w_
        else:
            cur = (cur + " " + w_).strip()
    lines.append(cur)
    y = H - 40 - 34 * len(lines)
    for ln in lines:
        tw = d.textlength(ln, font=f)
        d.rounded_rectangle([W / 2 - tw / 2 - 12, y - 4, W / 2 + tw / 2 + 12, y + 30], 6, fill=L.panel)
        d.text((W / 2 - tw / 2, y), ln, font=f, fill=L.ink)
        y += 34


def frame(L, t, plan, c, base, small, big, stamp_line):
    from PIL import ImageDraw
    img = base.copy()
    d = ImageDraw.Draw(img, "RGBA")
    scene, text, s0, s1 = next(((s, tx, a, b) for s, tx, a, b in plan if a <= t < b), plan[-1])
    k = (t - s0) / max(0.01, s1 - s0)
    h, st = c.get("health") or {}, c.get("status") or {}
    cat = c.get("catalogue") or {}
    hc = {"healthy": L.ok, "concerning": L.warn, "stalled": L.stop}.get(h.get("state"), L.dim)
    if scene not in ("title", "end"):
        img.paste(small, (36, 28), small)
        dtext(L, d, (36 + small.width + 18, 40), L.title, 30, L.ink)
        rule(L, d, 36, 28 + small.height + 10, W - 72)
    if scene == "title":
        a = ease(k * 3)
        bm = big.copy()
        bm.putalpha(bm.getchannel("A").point(lambda p: int(p * a)))
        img.paste(bm, (int(W / 2 - bm.width / 2), 120), bm)
        rule(L, d, W / 2 - 300, 120 + bm.height + 24, 600)
        dtext(L, d, (W / 2, 120 + bm.height + 44), L.title, 44, L.ink, center=True)
        d.text((W / 2 - d.textlength(stamp_line, font=L.TEXT(26)) / 2, 120 + bm.height + 110), stamp_line,
               font=L.TEXT(26), fill=L.dim)
    elif scene in ("health", "pace"):
        lb, nb = h.get("last_block", st.get("chain_head", 0)), h.get("now_block", st.get("chain_head", 0))
        cur = int(lb + (nb - lb) * ease(k * 1.6)) if scene == "health" else nb
        d.text((60, 150), (h.get("state") or "reading").upper(), font=L.DISPLAY(40), fill=hc)
        d.text((60, 205), f"#{cur:,}", font=L.MONO(110), fill=L.num)
        d.text((64, 345), f"from #{lb:,} at {h.get('last_at', '–')}  ·  {h.get('blocks', 0):,} blocks  ·  "
                          f"{round(h.get('seconds', 0) / 60)} min", font=L.MONO(24), fill=L.dim)
        off = (t * 60) % 92   # the chain: blocks sliding by, one hexagon per block
        for i in range(-1, 15):
            x, y = 60 + i * 92 - off, 440
            col = L.six[(i + int(t * 60 // 92)) % 6]
            pts = [(x + 34 + 32 * math.cos(math.pi / 3 * j), y + 34 + 32 * math.sin(math.pi / 3 * j)) for j in range(6)]
            d.polygon(pts, outline=col + (230,), width=4)
            if i < 14:
                d.line([(x + 66, y + 34), (x + 92, y + 34)], fill=L.dim + (120,), width=3)
        if scene == "pace":
            avg = h.get("avg") or L.target
            span = L.target * 1.5
            d.rounded_rectangle([60, 540, 60 + 1100, 560], 10, fill=L.track)
            d.rounded_rectangle([60, 540, 60 + max(20, 1100 * min(1, avg / span) * ease(k * 2)), 560], 10, fill=hc)
            tx = 60 + 1100 / 1.5
            d.line([(tx, 528), (tx, 572)], fill=L.ink, width=3)
            d.text((tx - 40, 576), f"{L.target:g} s target", font=L.TEXT(20), fill=L.ink)
            d.text((60, 576), f"{avg:.2f} s per block · finality {h.get('finality_lag', '–')} behind",
                   font=L.MONO(22), fill=hc)
    elif scene == "age":
        d.text((60, 170), f"{c.get('age_hours', 0):.0f} h", font=L.MONO(150), fill=L.num)
        d.text((64, 350), "since genesis", font=L.TEXT(32), fill=L.dim)
        if L.genesis:
            d.text((64, 400), L.genesis[:34] + ("…" if len(L.genesis) > 34 else ""), font=L.MONO(24), fill=L.ok)
        d.text((64, 440), f"{L.target:g} s blocks" + (f" · runtime {L.runtime}" if L.runtime else ""),
               font=L.MONO(22), fill=L.dim)
    elif scene == "channels":
        rows = c.get("channels", [])[:8]
        mx = max([math.log10((x.get("bytes") or 0) + 10) for x in rows] + [1])
        for i, x in enumerate(rows):
            y = 150 + i * 62
            d.text((60, y), f"ch{x['channel']}" if x.get("channel") is not None else "·", font=L.MONO(26), fill=L.ok)
            d.text((150, y), x["name"], font=L.TEXT(24), fill=L.ink)
            w_ = 380 * ease(k * 2 - i * 0.08) * (math.log10((x.get("bytes") or 0) + 10) / mx if x.get("bytes") else 0.02)
            d.rounded_rectangle([590, y + 6, 590 + max(6, w_), y + 30], 8, fill=L.six[i % 6] + (220,))
            if x.get("commits") is not None:
                lab = f"{size(x.get('bytes') or 0)} · {x['commits']} commits" if x.get("commits") else "empty"
                d.text((1220 - d.textlength(lab, font=L.MONO(19)), y + 6), lab, font=L.MONO(19), fill=L.dim)
    elif scene in ("archive", "latest", "themes"):
        stats = [(str(cat.get("items", 0)), (c.get("_noun") or "items")), (f"{cat.get('hours', 0):.1f} h", "on air")]
        stats += [(str(s.get("value")), str(s.get("label"))) for s in cat.get("stats", [])][:1]
        for i, (num, lab) in enumerate(stats):
            x = 60 + i * 400
            d.text((x, 160), num, font=L.MONO(90), fill=L.six[(i * 2) % 6])
            d.text((x + 4, 270), lab, font=L.TEXT(28), fill=L.dim)
        listing = cat.get("latest", []) if scene == "latest" else cat.get("themes", []) if scene == "themes" else []
        for i, x in enumerate(listing[:4]):
            a = ease(k * 3 - i * 0.4)
            d.text((64, 360 + i * 46), "▸ " + str(x)[:70], font=L.TEXT(28), fill=L.ink + (int(255 * a),))
    elif scene == "end":
        img.paste(big, (int(W / 2 - big.width / 2), 150), big)
        rule(L, d, W / 2 - 300, 150 + big.height + 24, 600)
        dtext(L, d, (W / 2, 150 + big.height + 50), L.end_card, 38, L.ink, center=True)
    caption(L, d, text, 1.0 if scene != "title" or k > 0.15 else 0)
    return img


def encoder():
    """h264_videotoolbox on a Mac, libx264 elsewhere."""
    have = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return ["-c:v", "h264_videotoolbox", "-b:v", "4M"] if "h264_videotoolbox" in have else \
           ["-c:v", "libx264", "-preset", "medium", "-crf", "20"]


def render(cfg, out_dir, c=None):
    c = c or facts(cfg)
    c["_noun"] = (cfg.get("catalogue") or {}).get("noun", "items")
    L = Look(cfg)
    if language(cfg) == "ta":
        from PIL import features
        if not features.check("raqm"):    # without complex-script shaping, Tamil vowel signs land in the wrong place
            print("warning: this Pillow has no raqm, so the Tamil captions will not shape correctly "
                  "(install libraqm, then reinstall Pillow)", file=sys.stderr)
    out_dir.mkdir(parents=True, exist_ok=True)
    bed = cpath(cfg, (cfg.get("brand") or {}).get("music_bed"))
    bed = bed if bed and bed.exists() else None
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        clips = speak(cfg, script_for(cfg, c), tmp)
        # lay the sentences out from 1.5 s, 0.45 s apart; if too long, the voice speeds up a little (at most 1.25x)
        total = sum(d for *_, d in clips) + 0.45 * len(clips)
        tempo = min(1.25, max(1.0, total / (DUR - 4)))
        plan, t = [], 1.5
        for scene, text, wav, d in clips:
            plan.append((scene, text, t, t + d / tempo + 0.45))
            t += d / tempo + 0.45
        plan[-1] = (plan[-1][0], plan[-1][1], plan[-1][2], DUR)
        plan[0] = (plan[0][0], plan[0][1], 0.0, plan[0][3])
        filt, inputs = [], []
        for i, ((scene, text, wav, d), (_, _, s0, _)) in enumerate(zip(clips, plan)):
            inputs += ["-i", str(wav)]
            start = s0 if i else 1.5
            filt.append(f"[{i}:a]atempo={tempo:.3f},adelay={int(start * 1000)}|{int(start * 1000)}[a{i}]")
        voice = tmp / "voice.wav"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex",
                        ";".join(filt) + ";" + "".join(f"[a{i}]" for i in range(len(clips)))
                        + f"amix=inputs={len(clips)}:normalize=0,apad,atrim=0:{DUR}[v]",
                        "-map", "[v]", str(voice)], check=True)
        base, small, big = background(L), scaled(L.markimg, 150), scaled(L.logo, 560)
        now = now_local(cfg)
        stamp = now.strftime("%Y%m%d-%H%M")
        stamp_line = now.strftime("%H:%M %Z · %A %d %B")
        out = out_dir / f"report-{stamp}.mp4"
        if bed:
            audio_in = ["-i", str(voice), "-i", str(bed)]
            mix = (f"[2:a]volume={float((cfg.get('brand') or {}).get('music_volume', 0.13))},afade=t=in:d=1.5,"
                   f"afade=t=out:st={DUR - 3}:d=3,atrim=0:{DUR}[bed];"
                   f"[1:a][bed]amix=inputs=2:normalize=0,loudnorm=I=-16:TP=-1.5[a]")
        else:
            audio_in = ["-i", str(voice)]
            mix = "[1:a]loudnorm=I=-16:TP=-1.5[a]"
        enc = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-", *audio_in, "-filter_complex", mix,
                                "-map", "0:v", "-map", "[a]", *encoder(), "-pix_fmt", "yuv420p",
                                "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-t", str(DUR), "-movflags", "+faststart", str(out)],
                               stdin=subprocess.PIPE)
        for i in range(int(DUR * FPS)):
            enc.stdin.write(frame(L, i / FPS, plan, c, base, small, big, stamp_line).tobytes())
        enc.stdin.close()
        if enc.wait():
            raise SystemExit(f"ffmpeg failed ({enc.returncode})")
    (out_dir / "latest.json").write_text(json.dumps(
        {"file": out.name, "made_at": stamp, "script": [x[1] for x in plan],
         "health": (c.get("health") or {}).get("state")}, ensure_ascii=False, indent=1))
    for old in prune(out_dir, out, int(cfg.get("keep", 6))):
        old.unlink()
    print(out)
    return out


def prune(out_dir, made, keep):
    """The reports to delete so `keep` remain (default six). The one just made always stays: `keep: 0` keeps none of
    the earlier ones (a bare `[:-0]` slice would have kept them all)."""
    older = [p for p in sorted(out_dir.glob("report-*.mp4")) if p != made]
    return older if keep <= 1 else older[:-(keep - 1)]


def main(argv=None):
    ap = argparse.ArgumentParser(description="A 60-second narrated chain report video.")
    ap.add_argument("--config", required=True, help="the deployment's chain-report config (JSON)")
    ap.add_argument("--out", help="output folder (default: the config's out_dir, else ./reports)")
    ap.add_argument("--facts-only", action="store_true", help="print the facts and the health verdict; render nothing")
    a = ap.parse_args(argv)
    cfg = load_config(a.config)
    c = facts(cfg, record=not a.facts_only)
    if a.facts_only:
        print(json.dumps(c, indent=1, ensure_ascii=False))
        print("\n" + (c.get("health") or {}).get("say", ""), file=sys.stderr)
        return 0
    out_dir = Path(a.out).expanduser() if a.out else (cpath(cfg, cfg.get("out_dir")) or Path("reports").resolve())
    render(cfg, out_dir, c)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Subtitles for a kept video — the standard in skills/mnem-concierge/SKILL.md ("Video subtitles").

A video `<stem>.<ext>` carries its subtitles as SIBLING WebVTT files, one per language:
`<stem>.<lang>.vtt` (lang a BCP-47 tag: `ta`, `en`, `zh-Hans`). Every kept video has at least its SPOKEN
language and English. Any other language is made on request. A cue the maker could not read is kept,
marked `[unclear]`, and counted in the video's yObj, so a later model knows where to try again.

  deroll  IN.srt|IN.vtt OUT.vtt [--fix A=B ...]   YouTube "rolling" auto-captions -> clean, non-overlapping cues
  export  SRC.vtt                                 cues as JSON [{i, start, end, text}] for a translator
  build   SRC.vtt TEXTS.json OUT.vtt              a translation, cue for cue: same count, same timings, or refused
  stats   FILE.vtt [--path P] [--lang L] [--source S] [--from-lang L] [--made-by M]
                                                  one `subtitles[]` entry for the video/audio yObj (yettagam
                                                  video/audio 2.1.0): path, lang, cues, unclear, covers, ...
  check   VIDEO [--spoken L] [--need L ...]       which required languages a video is missing (exit 1 if any)

Pure stdlib. Writes only the OUT path it is given.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

UNCLEAR = "[unclear]"
LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
TIME_RE = re.compile(r"(\d+:)?(\d{1,2}):(\d{2})[.,](\d{3})")
SOURCES = ("creator", "auto", "translated", "transcribed")


# ------------------------------------------------------------------ time + parsing
def to_ms(s: str) -> int:
    m = TIME_RE.search(s)
    if not m:
        raise ValueError(f"not a timestamp: {s!r}")
    h = int(m.group(1)[:-1]) if m.group(1) else 0
    return ((h * 60 + int(m.group(2))) * 60 + int(m.group(3))) * 1000 + int(m.group(4))


def vt(ms: int) -> str:
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def parse(path: str | Path) -> list[dict]:
    """SRT or WebVTT -> [{start, end, lines}] (ms). Index lines and VTT settings are dropped."""
    text = Path(path).read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    # split only where a NEW cue begins (an index line and/or a timestamp line): YouTube's rolling SRT puts a
    # blank line INSIDE a cue (timestamp, blank, text), and a plain blank-line split loses that cue's text
    # A NOTE / STYLE / REGION block is a comment or a header, never cue text: it starts a new block too, and is dropped
    for block in re.split(r"\n\s*\n(?=(?:[^\n]*\n)?[\d:.,]+[ \t]*-->|(?:NOTE|STYLE|REGION)(?:[ \t\n]|$))", text.strip()):
        lines = block.split("\n")
        if re.match(r"(?:NOTE|STYLE|REGION)(?:[ \t]|$)", lines[0]):
            continue
        k = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if k is None:
            continue
        a, b = lines[k].split("-->", 1)
        rest = lines[k + 1:]
        bad = next((l for l in rest if "-->" in l), None)
        if bad is not None:
            raise ValueError(f"a cue's text holds a timing line ({bad.strip()!r}): a malformed file, not one cue")
        cues.append({"start": to_ms(a), "end": to_ms(b.strip().split()[0]), "lines": rest})
    return cues


def write_vtt(cues: list[dict], path: str | Path) -> None:
    body = "\n\n".join(f"{vt(c['start'])} --> {vt(c['end'])}\n{c['text'].strip()}" for c in cues)
    Path(path).write_text("WEBVTT\n\n" + body + "\n", encoding="utf-8")


def validate(cues: list[dict]) -> list[str]:
    errs = []
    for i, c in enumerate(cues):
        if c["end"] <= c["start"]:
            errs.append(f"cue {i + 1}: ends before it starts")
        if i and c["start"] < cues[i - 1]["end"]:
            errs.append(f"cue {i + 1}: overlaps cue {i}")
        if not "\n".join(c.get("lines") or [c.get("text", "")]).strip():
            errs.append(f"cue {i + 1}: empty")
    return errs


# ------------------------------------------------------------------ deroll
MAXC, MAXD, MIND, GAP, ROLL = 80, 6000, 1500, 1200, 20
END_PUNCT = (".", "?", "!", "।", "。")


def _wrap(t: str, width: int = 42) -> str:
    if len(t) <= width:
        return t
    words = t.split(" ")
    best = min(((abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))), i) for i in range(1, len(words))),
               default=None)
    return t if best is None else " ".join(words[:best[1]]) + "\n" + " ".join(words[best[1]:])


_TAG = re.compile(r"<[^>]*>")


def plain(line: str) -> str:
    """A caption line without WebVTT inline markup: YouTube's auto-captions carry per-word timing tags
    (`<00:00:00.640><c> everybody</c>`), which are not text and must never reach a kept file."""
    import html
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", line))).strip()   # `&gt;&gt;` (a speaker change) → >>


def deroll(cues: list[dict], fixes: list[tuple[str, str]] = ()) -> list[dict]:
    """YouTube's rolling captions repeat each phrase: a cue holding (previous line, new line) plus a ~10 ms
    copy. Keep each phrase's NEW line once, end it when the next begins, then merge into readable cues.
    Works on SRT and on WebVTT with inline timing tags (stripped)."""
    ph = []
    for c in cues:
        if c["end"] - c["start"] <= ROLL:
            continue
        lines = [plain(l) for l in c["lines"] if plain(l)]
        if not lines:
            continue
        new = lines[-1]
        for a, b in fixes:
            new = new.replace(a, b)
        if ph and ph[-1][2] == new:
            ph[-1][1] = c["end"]
            continue
        ph.append([c["start"], c["end"], new])
    for i in range(len(ph) - 1):
        if ph[i + 1][0] - ph[i][1] < 1500:
            ph[i][1] = ph[i + 1][0]
    out, cur = [], None
    for s, e, t in ph:
        if cur is not None:
            too_big = len(cur[2] + " " + t) > MAXC or e - cur[0] > MAXD
            boundary = cur[2].endswith(END_PUNCT) and cur[1] - cur[0] >= MIND
            if s - cur[1] > GAP or too_big or boundary:
                out.append(cur)
                cur = None
        if cur is None:
            cur = [s, e, t]
        else:
            cur[1], cur[2] = e, cur[2] + " " + t
    if cur:
        out.append(cur)
    for i in range(len(out) - 1):
        out[i][1] = min(out[i][1], out[i + 1][0])
    return [{"start": s, "end": e, "text": _wrap(t)} for s, e, t in out if e > s]


# ------------------------------------------------------------------ build (cue for cue)
def build(src: str, texts_path: str, out: str) -> int:
    cues = parse(src)
    texts = json.loads(Path(texts_path).read_text(encoding="utf-8"))
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
        raise SystemExit("TEXTS.json must be a JSON list of strings, one per source cue")
    if len(texts) != len(cues):
        raise SystemExit(f"cue count mismatch: source has {len(cues)}, translation has {len(texts)}")
    empty = [i + 1 for i, t in enumerate(texts) if not t.strip()]
    if empty:
        raise SystemExit(f"empty translations at cues {empty[:10]} — write {UNCLEAR} rather than nothing")
    # a blank line ENDS a cue in every player, and `-->` starts one: either inside a text would cut the cue short
    broken = [i + 1 for i, t in enumerate(texts) if re.search(r"\n\s*\n", t.strip()) or "-->" in t]
    if broken:
        raise SystemExit(f"translations at cues {broken[:10]} hold a blank line or '-->', which would break the cue")
    write_vtt([{"start": c["start"], "end": c["end"], "text": t} for c, t in zip(cues, texts)], out)
    again = parse(out)
    if [(c["start"], c["end"]) for c in again] != [(c["start"], c["end"]) for c in cues]:
        raise SystemExit("timings drifted — refusing")
    if ["\n".join(c["lines"]).strip() for c in again] != [t.strip() for t in texts]:
        raise SystemExit("a cue's text did not survive the round trip — refusing")
    return len(again)


# ------------------------------------------------------------------ stats + check
def stats(path: str, lang: str = "", source: str = "", from_lang: str = "", made_by: str = "",
          ypath: str = "") -> dict:
    """One `subtitles[]` entry of a video/audio yObj (yettagam video/audio 2.1.0). `ypath` is the file's
    LOGICAL lookup path in the book (default: its file name). `unclear` counts CUES marked [unclear]; it is a
    fact about this exact file (its CID), so it cannot drift: a retry is a new file with its own count."""
    cues = parse(path)
    errs = validate(cues)
    if errs:
        raise SystemExit(f"{path}: " + "; ".join(errs[:5]))
    name = Path(path).name
    m = re.match(r"^(.+)\.([^.]+)\.vtt$", name)
    lang = lang or (m.group(2) if m else "")
    if not LANG_RE.match(lang):
        raise SystemExit(f"{name}: language {lang!r} is not a BCP-47 tag — name it <stem>.<lang>.vtt")
    if from_lang and not LANG_RE.match(from_lang):
        raise SystemExit(f"--from-lang {from_lang!r} is not a BCP-47 tag")
    if source and source not in SOURCES:
        raise SystemExit(f"source must be one of {SOURCES}")
    entry = {
        "path": ypath or name, "lang": lang,
        "cues": len(cues),
        "unclear": sum(1 for c in cues if UNCLEAR in "\n".join(c["lines"])),
    }
    if cues:
        entry["covers"] = {"start": vt(cues[0]["start"]), "end": vt(cues[-1]["end"])}
    if source:
        entry["source"] = source
    if from_lang:
        entry["from_lang"] = from_lang
    if made_by:
        entry["made_by"] = made_by
        entry["made_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return entry


def check(video: str, spoken: str = "", extra: list[str] | tuple = ()) -> dict:
    """Which languages a video still needs. Always its spoken language and English; `extra` adds the tenant's
    other languages (the chores record's `video_subtitles.languages`). Files are matched by name, never by glob:
    yt-dlp names carry `[id]`, which a glob reads as a character class."""
    v = Path(video)
    pat = re.compile(re.escape(v.stem) + r"\.(.+)\.vtt$")
    have = sorted(m.group(1) for f in v.parent.iterdir()
                  if (m := pat.match(f.name)) and LANG_RE.match(m.group(1)))
    bad = [l for l in [spoken, *extra] if l and not LANG_RE.match(l)]
    if bad:
        raise SystemExit(f"not BCP-47 tags: {bad}")
    need = [l for l in dict.fromkeys([spoken, "en", *extra]) if l]
    missing = [l for l in need if l not in have]
    out = {"video": v.name, "have": have, "need": need, "missing": missing}
    if not spoken:
        out["note"] = "spoken language unknown — read it from the audio or captions, never trust a platform field blindly"
    if not have:
        out["needs_transcription"] = True
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("deroll"); d.add_argument("src"); d.add_argument("out")
    d.add_argument("--fix", action="append", default=[], help="A=B text fix applied to each phrase")
    e = sub.add_parser("export"); e.add_argument("src")
    b = sub.add_parser("build"); b.add_argument("src"); b.add_argument("texts"); b.add_argument("out")
    s = sub.add_parser("stats"); s.add_argument("file")
    for f in ("path", "lang", "source", "from-lang", "made-by"):
        s.add_argument("--" + f, default="")
    c = sub.add_parser("check"); c.add_argument("video"); c.add_argument("--spoken", default="")
    c.add_argument("--need", action="append", default=[], help="another required language (repeatable)")
    a = ap.parse_args(argv)
    if a.cmd == "deroll":
        fixes = [tuple(x.split("=", 1)) for x in a.fix]
        cues = deroll(parse(a.src), fixes)
        write_vtt(cues, a.out)
        print(f"wrote {a.out}: {len(cues)} cues")
    elif a.cmd == "export":
        json.dump([{"i": i, "start": vt(c["start"]), "end": vt(c["end"]), "text": "\n".join(c["lines"]).strip()}
                   for i, c in enumerate(parse(a.src))], sys.stdout, ensure_ascii=False, indent=1)
        print()
    elif a.cmd == "build":
        print(f"wrote {a.out}: {build(a.src, a.texts, a.out)} cues, timings identical to {Path(a.src).name}")
    elif a.cmd == "stats":
        print(json.dumps(stats(a.file, a.lang, a.source, a.from_lang, a.made_by, a.path), ensure_ascii=False))
    elif a.cmd == "check":
        r = check(a.video, a.spoken, a.need)
        print(json.dumps(r, ensure_ascii=False))
        return 1 if r["missing"] else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

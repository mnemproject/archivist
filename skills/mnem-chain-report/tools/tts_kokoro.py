#!/usr/bin/env python3
"""Speak sentences with Kokoro (local neural TTS, Apache-2.0). Runs in its own venv (see SKILL.md, "Install Kokoro").

    <kokoro-venv>/bin/python tts_kokoro.py <voice> <lang> <out-dir> [--model-dir DIR] [--lexicon FILE] [--speed X] \
        < sentences.json
    sentences.json = ["first sentence", "second", ...]  ->  <out-dir>/0.wav, 1.wav, ... (24 kHz mono)

The model dir holds kokoro-v1.0.onnx and voices-v1.0.bin. The lexicon is the deployment's agreed name sounds:
    {"_note": "...", "<word>": {"ipa": "<IPA>", "say": "<how it sounds, for people>"}, ...}
Every sentence that contains a lexicon word is spoken from phonemes (is_phonemes=True): each lexicon word by its
IPA, the rest phonemized by Kokoro's own tokenizer. Names are never guessed from their spelling.
"""
import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path


def _wordish(ch):
    """A character that continues a word: a letter, digit, `_`, or a combining mark. `\\b` alone is not enough,
    since Python's `\\w` leaves out combining marks — a Tamil vowel sign would read as a word edge."""
    return ch.isalnum() or ch == "_" or unicodedata.category(ch).startswith("M")


def name_spans(words, text):
    """[(start, end)] of every lexicon word in `text` as a WHOLE word (longest first, case-insensitive), so an entry
    `ann` never changes "channels". Kept in step with chain_report.name_spans (this file runs in its own venv)."""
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


def phonemes(k, text, lang, lex):
    """The sentence as phonemes, with every lexicon word replaced by its agreed IPA; None if no word matches."""
    spans = name_spans(lex, text)
    if not spans:
        return None
    pieces, at = [], 0
    for a, b in spans:
        pieces += [(text[at:a], False), (text[a:b], True)]
        at = b
    pieces.append((text[at:], False))
    out = [lex[p.lower()] if is_name else k.tokenizer.phonemize(p.replace("-", " "), lang)
           for p, is_name in pieces if p]
    return " ".join(x.strip() for x in out if x.strip())


def load_lexicon(path):
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.exists():
        print(f"lexicon not found: {p}", file=sys.stderr)
        return {}
    return {w.lower(): v["ipa"] for w, v in json.loads(p.read_text()).items() if not w.startswith("_") and v.get("ipa")}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("voice")
    ap.add_argument("lang")
    ap.add_argument("out")
    ap.add_argument("--model-dir", default="~/.models/kokoro")
    ap.add_argument("--lexicon")
    ap.add_argument("--speed", type=float, default=1.0)
    a = ap.parse_args(argv)
    import soundfile as sf
    from kokoro_onnx import Kokoro
    m = Path(a.model_dir).expanduser()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    k = Kokoro(str(m / "kokoro-v1.0.onnx"), str(m / "voices-v1.0.bin"))
    lex = load_lexicon(a.lexicon)
    for i, text in enumerate(json.loads(sys.stdin.read())):
        ph = phonemes(k, text, a.lang, lex)
        audio, sr = (k.create(ph, voice=a.voice, speed=a.speed, lang=a.lang, is_phonemes=True) if ph
                     else k.create(text, voice=a.voice, speed=a.speed, lang=a.lang))
        sf.write(out / f"{i}.wav", audio, sr)
    print(out)


if __name__ == "__main__":
    main()

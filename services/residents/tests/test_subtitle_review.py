"""The subtitle review screen's pure logic, run under node (no browser in the gate).

The component keeps its parsing, serialising and checking in plain functions exported on
``window.SubtitleReview._internals`` and, under node, ``module.exports``; these tests drive them with
``node -e`` and read back JSON. The fixtures are SYNTHETIC: 24 aligned cues of made-up Tamil lines and
their English (cues 6, 20 and 22 carry ``[unclear]`` in English). The Tamil file has a NOTE block, the
English file has CRLF line endings, and only the first cue has an id.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
STATIC = HERE.parent / "residents" / "static"
JS = STATIC / "subtitle_review.js"
CSS = STATIC / "subtitle_review.css"
DEMO = STATIC / "subtitle_review_demo.html"
TA = HERE / "fixtures" / "sample.ta.vtt"
EN = HERE / "fixtures" / "sample.en.vtt"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def run(script: str, **inputs) -> object:
    """Run ``script`` under node with ``R`` = the internals and ``I`` = the inputs; return its JSON."""
    prelude = f"const R = require({json.dumps(str(JS))}); const I = JSON.parse(process.argv[1]);\n"
    out = subprocess.run(
        [NODE, "-e", prelude + script, json.dumps(inputs)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def read(p: Path) -> str:
    """The file's exact text (newline="" keeps CRLF, so the parser sees what is on disk)."""
    with p.open(encoding="utf-8", newline="") as f:
        return f.read()


def canonical(p: Path) -> str:
    """What the serialiser should give back for a fixture: LF endings, NOTE blocks dropped."""
    blocks = read(p).replace("\r\n", "\n").rstrip("\n").split("\n\n")
    return "\n\n".join(b for b in blocks if not b.startswith("NOTE")) + "\n"


# ------------------------------------------------------------------ the file itself


@needs_node
def test_node_check():
    out = subprocess.run([NODE, "--check", str(JS)], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr


def test_no_markup_injection_eval_or_external_urls():
    src = read(JS)
    assert "innerHTML" not in src
    assert "outerHTML" not in src
    assert "insertAdjacentHTML" not in src
    assert "document.write" not in src
    assert "eval(" not in src
    assert "new Function" not in src
    assert not re.search(r"https?://", src)


def test_css_and_demo_load_nothing_external():
    css = read(CSS)
    assert not re.search(r"https?://", css)
    assert "url(" not in css
    for var in ("--bg", "--fg", "--muted", "--line", "--accent"):
        assert var in css
    assert "prefers-color-scheme:dark" in css
    assert not re.search(r"https?://", read(DEMO))


@needs_node
def test_exports_the_internals():
    names = run("console.log(JSON.stringify(Object.keys(R).sort()))")
    for name in ("parseVtt", "serialiseVtt", "countUnclear", "alignCheck", "validateEdit", "buildSaveResult"):
        assert name in names


# ------------------------------------------------------------------ parsing and round trip


@needs_node
def test_fixture_round_trips_byte_for_byte():
    got = run(
        """
        const out = {};
        for (const k of ['ta', 'en']) {
          const p = R.parseVtt(I[k]);
          out[k] = {ok: p.ok, n: p.cues.length, back: R.serialiseVtt(p.cues, p.header), first: p.cues[0]};
        }
        console.log(JSON.stringify(out));
        """,
        ta=read(TA), en=read(EN),
    )
    for k, path in (("ta", TA), ("en", EN)):
        assert got[k]["ok"] is True
        assert got[k]["n"] == 24
        assert got[k]["back"] == canonical(path)
    first = got["en"]["first"]
    assert first["id"] == "intro"
    assert first["timing"] == "00:00:00.500 --> 00:00:03.840"
    assert (first["startMs"], first["endMs"]) == (500, 3840)
    assert first["text"] == "Hello, everyone."
    assert "NOTE" not in got["ta"]["back"] and "\r" not in got["en"]["back"]


@needs_node
def test_crlf_and_bom_are_tolerated():
    crlf = "\ufeff" + canonical(EN).replace("\n", "\r\n")
    got = run(
        "const p = R.parseVtt(I.v); console.log(JSON.stringify({ok: p.ok, n: p.cues.length,"
        " back: R.serialiseVtt(p.cues, p.header)}))",
        v=crlf,
    )
    assert got["ok"] and got["n"] == 24
    assert got["back"] == canonical(EN)


@needs_node
def test_note_dropped_style_and_region_kept_before_cues():
    vtt = (
        "WEBVTT - with extras\nKind: captions\n\n"
        "STYLE\n::cue { color: yellow }\n\n"
        "NOTE this is a note\nspanning two lines\n\n"
        "REGION\nid:fred\n\n"
        "00:00:01.000 --> 00:00:02.000 align:start\nno id here\n\n"
        "NOTE\n\n"
        "intro\n00:01:02.500 --> 01:00:03.250\nwith an id\nand two lines\n"
    )
    got = run(
        "const p = R.parseVtt(I.v);"
        " console.log(JSON.stringify({p, back: R.serialiseVtt(p.cues, p.header, null, p.preamble)}))",
        v=vtt,
    )
    p = got["p"]
    assert p["ok"] is True
    assert p["header"] == ["WEBVTT - with extras", "Kind: captions"]
    assert p["preamble"] == ["STYLE\n::cue { color: yellow }", "REGION\nid:fred"]
    assert [c["text"] for c in p["cues"]] == ["no id here", "with an id\nand two lines"]
    assert p["cues"][0]["id"] is None
    assert p["cues"][0]["timing"] == "00:00:01.000 --> 00:00:02.000 align:start"
    assert p["cues"][1]["id"] == "intro"
    assert p["cues"][1]["startMs"] == 62500
    assert p["cues"][1]["endMs"] == 3603250
    assert got["back"] == (
        "WEBVTT - with extras\nKind: captions\n\n"
        "STYLE\n::cue { color: yellow }\n\n"
        "REGION\nid:fred\n\n"
        "00:00:01.000 --> 00:00:02.000 align:start\nno id here\n\n"
        "intro\n00:01:02.500 --> 01:00:03.250\nwith an id\nand two lines\n"
    )


@needs_node
@pytest.mark.parametrize("bad", [
    "",
    "not a vtt\n\n00:00:01.000 --> 00:00:02.000\nx\n",
    "WEBVTT\n\nan id\nnot a timing\ntext\n",
    "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nx\n00:00:02.000 --> 00:00:03.000\n",
])
def test_malformed_files_are_refused(bad):
    got = run("console.log(JSON.stringify(R.parseVtt(I.v)))", v=bad)
    assert got["ok"] is False and got["error"]


# ------------------------------------------------------------------ the two tracks must line up


@needs_node
def test_fixture_pair_aligns():
    got = run(
        "console.log(JSON.stringify(R.alignCheck(R.parseVtt(I.ta).cues, R.parseVtt(I.en).cues)))",
        ta=read(TA), en=read(EN),
    )
    assert got == {"ok": True}


@needs_node
def test_mismatched_timings_are_refused():
    shifted = read(EN).replace("00:00:19.380 --> 00:00:21.260", "00:00:19.390 --> 00:00:21.260")
    assert shifted != read(EN)
    got = run(
        "console.log(JSON.stringify(R.alignCheck(R.parseVtt(I.ta).cues, R.parseVtt(I.en).cues)))",
        ta=read(TA), en=shifted,
    )
    assert got["ok"] is False
    assert got["index"] == 7
    assert "line 8" in got["reason"]


@needs_node
def test_mismatched_cue_count_is_refused():
    blocks = canonical(EN).rstrip("\n").split("\n\n")
    short = "\n\n".join(blocks[:-1]) + "\n"
    got = run(
        "console.log(JSON.stringify(R.alignCheck(R.parseVtt(I.ta).cues, R.parseVtt(I.en).cues)))",
        ta=read(TA), en=short,
    )
    assert got["ok"] is False
    assert "24 and 23" in got["reason"]


@needs_node
def test_same_times_written_differently_still_align():
    a = "WEBVTT\n\n00:01.000 --> 00:02.500\nx\n"
    b = "WEBVTT\n\n00:00:01.000 --> 00:00:02.500\ny\n"
    got = run("console.log(JSON.stringify(R.alignCheck(R.parseVtt(I.a).cues, R.parseVtt(I.b).cues)))", a=a, b=b)
    assert got == {"ok": True}


# ------------------------------------------------------------------ edits


@needs_node
@pytest.mark.parametrize("text,reason", [
    ("first line\n\nsecond line", "blank line"),
    ("first line\n   \nsecond line", "blank line"),
    ("first\r\n\r\nsecond", "blank line"),
    ("we go 00:00:01.000 --> 00:00:02.000", "-->"),
    ("an arrow --> here", "-->"),
    ("", "empty"),
    ("  \n \n", "empty"),
])
def test_bad_edits_are_refused(text, reason):
    got = run("console.log(JSON.stringify(R.validateEdit(I.t)))", t=text)
    assert got["ok"] is False
    assert reason in got["reason"]


@needs_node
def test_good_edits_are_normalised():
    got = run(
        "console.log(JSON.stringify([R.validateEdit(I.a), R.validateEdit(I.b), R.validateEdit(I.c)]))",
        a="two\nlines", b="trailing enter\n", c="\r\ncrlf\r\ninside\r\n\r\n",
    )
    assert got == [
        {"ok": True, "text": "two\nlines"},
        {"ok": True, "text": "trailing enter"},
        {"ok": True, "text": "crlf\ninside"},
    ]


@needs_node
def test_save_refuses_and_names_the_bad_lines():
    got = run(
        """
        const ta = R.parseVtt(I.ta), en = R.parseVtt(I.en);
        const tt = ta.cues.map(c => c.text), et = en.cues.map(c => c.text);
        et[3] = 'one\\n\\ntwo'; tt[5] = 'sneaky --> arrow';
        console.log(JSON.stringify(R.buildSaveResult([
          {lang: 'ta', header: ta.header, cues: ta.cues, texts: tt},
          {lang: 'en', header: en.header, cues: en.cues, texts: et}], [1])));
        """,
        ta=read(TA), en=read(EN),
    )
    assert got["ok"] is False
    assert sorted((b["lang"], b["index"]) for b in got["bad"]) == [("en", 3), ("ta", 5)]


@needs_node
def test_serialise_refuses_a_bad_text():
    got = run(
        """
        const p = R.parseVtt(I.en);
        const texts = p.cues.map(c => c.text); texts[2] = 'a\\n\\nb';
        try { R.serialiseVtt(p.cues, p.header, texts); console.log(JSON.stringify({threw: false})); }
        catch (e) { console.log(JSON.stringify({threw: true, index: e.index, msg: e.message})); }
        """,
        en=read(EN),
    )
    assert got["threw"] is True and got["index"] == 2


@needs_node
def test_save_recounts_unclear_and_keeps_timings():
    got = run(
        """
        const ta = R.parseVtt(I.ta), en = R.parseVtt(I.en);
        const before = {ta: R.countUnclear(ta.cues), en: R.countUnclear(en.cues)};
        const tt = ta.cues.map(c => c.text), et = en.cues.map(c => c.text);
        et[19] = et[19].replace('[unclear]', 'A kite.');   // resolve one
        tt[0] = tt[0] + ' [unclear]';                       // flag a spoken line
        tt[4] = tt[4] + '\\n';                              // a stray Enter: not a change
        const out = R.buildSaveResult([
          {lang: 'ta', header: ta.header, cues: ta.cues, texts: tt},
          {lang: 'en', header: en.header, cues: en.cues, texts: et}], [7, 2, 19]);
        const back = {ta: R.parseVtt(out.result.tracks[0].vtt), en: R.parseVtt(out.result.tracks[1].vtt)};
        console.log(JSON.stringify({before, out, timingsSame:
          back.en.cues.every((c, i) => c.timing === en.cues[i].timing) &&
          back.ta.cues.every((c, i) => c.timing === ta.cues[i].timing),
          align: R.alignCheck(back.ta.cues, back.en.cues)}));
        """,
        ta=read(TA), en=read(EN),
    )
    assert got["before"] == {"ta": 0, "en": 3}
    res = got["out"]["result"]
    assert [(t["lang"], t["cues"], t["unclear"]) for t in res["tracks"]] == [("ta", 24, 1), ("en", 24, 2)]
    assert res["reviewed"] == [2, 7, 19]
    assert [(c["index"], c["lang"]) for c in res["changed"]] == [(0, "ta"), (19, "en")]
    ch = res["changed"][1]
    assert "[unclear]" in ch["before"] and "A kite." in ch["after"] and "[unclear]" not in ch["after"]
    assert got["timingsSame"] is True
    assert got["align"] == {"ok": True}
    assert res["tracks"][1]["vtt"].startswith("WEBVTT\n\nintro\n00:00:00.500 --> 00:00:03.840\n")


@needs_node
def test_unchanged_save_reproduces_the_files_canonically():
    got = run(
        """
        const ta = R.parseVtt(I.ta), en = R.parseVtt(I.en);
        console.log(JSON.stringify(R.buildSaveResult([
          {lang: 'ta', header: ta.header, cues: ta.cues, texts: ta.cues.map(c => c.text)},
          {lang: 'en', header: en.header, cues: en.cues, texts: en.cues.map(c => c.text)}], [])));
        """,
        ta=read(TA), en=read(EN),
    )
    res = got["result"]
    assert res["changed"] == [] and res["reviewed"] == []
    assert res["tracks"][0]["vtt"] == canonical(TA)
    assert res["tracks"][1]["vtt"] == canonical(EN)


@needs_node
def test_cue_count_cannot_change():
    got = run(
        """
        const en = R.parseVtt(I.en);
        try { R.buildSaveResult([{lang: 'en', header: en.header, cues: en.cues,
              texts: en.cues.slice(1).map(c => c.text)}], []); console.log('false'); }
        catch (e) { console.log('true'); }
        """,
        en=read(EN),
    )
    assert got is True


@needs_node
def test_count_unclear_counts_cues_not_occurrences():
    got = run(
        "console.log(JSON.stringify(R.countUnclear(['[unclear] and [unclear]', 'fine', 'x [unclear]'])))",
    )
    assert got == 2


def test_fixtures_are_synthetic_and_keep_their_shape():
    """The fixtures must stay made-up text, and keep the NOTE / CRLF / one-id cases the tests rely on."""
    ta, en = read(TA), read(EN)
    assert "synthetic test fixture" in ta
    assert "\nNOTE " in ta and "\r" not in ta
    assert "\r\n" in en and "\n" not in en.replace("\r\n", "")
    assert ta.count("-->") == en.count("-->") == 24
    assert ta.startswith("WEBVTT\n\nNOTE") and "\n\nintro\n00:00:00.500 --> " in ta
    assert en.startswith("WEBVTT\r\n\r\nintro\r\n00:00:00.500 --> ")


@needs_node
@pytest.mark.parametrize("word", ["NOTE", "NOTE 1", "STYLE", "REGION", "STYLE intro"])
def test_a_cue_whose_id_starts_with_a_block_word_is_a_cue(word):
    vtt = (
        "WEBVTT\n\n"
        f"{word}\n00:00:01.000 --> 00:00:02.000\nhello\n\n"
        "00:00:02.000 --> 00:00:03.000\nworld\n"
    )
    got = run(
        "const p = R.parseVtt(I.v); console.log(JSON.stringify({p, back: R.serialiseVtt(p.cues, p.header,"
        " null, p.preamble)}))",
        v=vtt,
    )
    p = got["p"]
    assert p["ok"] is True
    assert [(c["id"], c["text"]) for c in p["cues"]] == [(word, "hello"), (None, "world")]
    assert p["preamble"] == []
    assert got["back"] == vtt


@needs_node
def test_a_real_note_is_skipped_and_style_after_a_cue_is_dropped():
    vtt = (
        "WEBVTT\n\n"
        "NOTE 1\nthis is a comment, not a cue\n\n"
        "00:00:01.000 --> 00:00:02.000\nhello\n\n"
        "STYLE\n::cue { color: red }\n\n"
        "NOTE\n\n"
        "00:00:02.000 --> 00:00:03.000\nworld\n"
    )
    got = run(
        "const p = R.parseVtt(I.v); console.log(JSON.stringify({p, back: R.serialiseVtt(p.cues, p.header,"
        " null, p.preamble)}))",
        v=vtt,
    )
    p = got["p"]
    assert [c["text"] for c in p["cues"]] == ["hello", "world"]
    assert p["preamble"] == []
    assert got["back"] == (
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n\n00:00:02.000 --> 00:00:03.000\nworld\n"
    )


@needs_node
def test_save_keeps_style_preamble_and_names_the_bad_track_by_position():
    vtt = "WEBVTT\n\nSTYLE\n::cue { color: lime }\n\n00:00:01.000 --> 00:00:02.000\nhello\n"
    got = run(
        """
        const p = R.parseVtt(I.v);
        const good = R.buildSaveResult([{lang: 'en', header: p.header, preamble: p.preamble, cues: p.cues,
          texts: ['hi']}], []);
        const bad = R.buildSaveResult([
          {lang: 'en', header: p.header, preamble: p.preamble, cues: p.cues, texts: ['fine']},
          {lang: 'en', header: p.header, preamble: p.preamble, cues: p.cues, texts: ['a\\n\\nb']}], []);
        console.log(JSON.stringify({good, bad}));
        """,
        v=vtt,
    )
    assert got["good"]["result"]["tracks"][0]["vtt"] == vtt.replace("hello", "hi")
    assert [(b["track"], b["index"]) for b in got["bad"]["bad"]] == [(1, 0)]


def test_editing_a_line_clears_its_reviewed_mark():
    """Structural: the screen drops a reviewed mark when the line's text changes, and says so."""
    src = read(JS)
    assert "if (edited && reviewed[i])" in src
    assert "Editing either line clears this mark" in src
    assert "setText(b.index, b.track," in src

"""The licence record for what the tree carries from others (public-split plan P7): fonts, the vendored skills'
showcase PDF, the BIP-39 word list, and the libraries (p5.js, three.js) that must not be copied in."""
import hashlib
import os
import re
import subprocess

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_AS = os.path.join("third_party", "anthropic-skills")
_FONTS = os.path.join(_AS, "skills", "canvas-design", "canvas-fonts")
_EXTRA = os.path.join(_AS, "font-licences")
_BIP39 = os.path.join("services", "content", "content", "wordlists", "bip39_english.txt")
BIP39_SHA256 = "2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda"   # bitcoin/bips bip-0039/english.txt


def _p(*a):
    return os.path.join(_ROOT, *a)  # ship-closure: optional (a path under this repo named by the caller; every caller in this file names a shipped or recorded file)


def _tracked():
    out = subprocess.run(["git", "-C", _ROOT, "ls-files", "-z"], capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p]


def _families():
    fams = {}
    for f in os.listdir(_p(_FONTS)):
        if f.lower().endswith((".ttf", ".otf")):
            fams.setdefault(f.split("-")[0], []).append(f)
    return fams


def test_every_font_family_has_its_ofl_text():
    missing = []
    for fam in _families():
        if not (os.path.exists(_p(_FONTS, f"{fam}-OFL.txt")) or os.path.exists(_p(_EXTRA, f"{fam}-OFL.txt"))):
            missing.append(fam)
    assert not missing, f"font families with no OFL text next to them or in {_EXTRA}: {missing}"


def test_the_supplied_ofl_texts_are_the_licence():
    for fam in ("IBMPlexSerif", "InstrumentSerif"):
        text = open(_p(_EXTRA, f"{fam}-OFL.txt"), encoding="utf-8").read()
        assert text.startswith("Copyright") and "SIL OPEN FONT LICENSE Version 1.1" in text
        assert "PERMISSION & CONDITIONS" in text and "DISCLAIMER" in text


def test_the_supplied_texts_sit_outside_the_synced_folder():
    # ops/sync-anthropic-skills.sh rsyncs --delete into skills/, spec/ and template/ only.
    assert os.path.isdir(_p(_EXTRA)) and not os.path.abspath(_p(_EXTRA)).startswith(os.path.abspath(_p(_AS, "skills")))


BIP39_GIT_BLOB = "942040ed50f7205cafc465496229128ba4f78e75"   # bitcoin/bips bip-0039/english.txt, checked with gh api


def test_the_bip39_list_is_the_upstream_file_and_its_licence_basis_is_recorded():
    data = open(_p(_BIP39), "rb").read()
    assert hashlib.sha256(data).hexdigest() == BIP39_SHA256
    # the git blob id is what upstream publishes: recomputed here, so the pin is checked against something outside this repo
    assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == BIP39_GIT_BLOB
    rec = open(_p("third_party", "LICENSES.md"), encoding="utf-8").read()
    assert BIP39_GIT_BLOB in rec and BIP39_SHA256 in rec
    assert "python-mnemonic" in rec and ("no header" in rec or "carries no header" in rec)
    assert "decision for them" in rec            # the record says plainly that the basis is not settled
    notice = open(_p("third_party", "NOTICE-bip39.txt"), encoding="utf-8").read()
    assert "BIP-39" in notice and "LICENSES.md" in notice
    assert "Permission is hereby granted, free of charge" in notice and "THE SOFTWARE IS PROVIDED" in notice   # the MIT text itself


def test_the_record_covers_the_showcase_pdf_and_both_libraries():
    rec = open(_p("third_party", "LICENSES.md"), encoding="utf-8").read()
    pdf = os.path.join(_AS, "skills", "theme-factory", "theme-showcase.pdf")
    assert os.path.exists(_p(pdf)) and "theme-showcase.pdf" in rec and "Apache-2.0" in rec
    assert "p5.js" in rec and "three.js" in rec
    # that skill's own licence is Apache-2.0, which is what the record rests on
    assert "Apache License" in open(_p(_AS, "skills", "theme-factory", "LICENSE.txt"), encoding="utf-8").read()


_P5 = re.compile(rb"p5\.js v\d|p5\.min\.js v\d|\bp5\.prototype\.")
_THREE = re.compile(rb"THREE\.REVISION|three\.js authors|\bconst REVISION\s*=\s*['\"]\d+['\"]")


def test_p5_and_three_are_not_copied_into_the_tree():
    bad = []
    for rel in _tracked():
        base = os.path.basename(rel).lower()
        if re.match(r"(p5|three)([.-].*)?\.(min\.)?(m?js|cjs)$", base):
            bad.append(rel)
            continue
        full = _p(rel)
        if not os.path.isfile(full) or os.path.islink(full) or os.path.getsize(full) < 20_000:
            continue                                         # a library is big; a mention is small
        with open(full, "rb") as fh:
            head = fh.read(4000)
        if _P5.search(head) or _THREE.search(head):
            bad.append(rel)
    assert not bad, f"a copy of p5.js or three.js is in the tree: {bad}"

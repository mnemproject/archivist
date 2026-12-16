"""Tamil diction layer: written Tamil (with digits, dates, times, ₹, %, abbreviations, Latin words) -> what a reader says.

    python3 tamil_normalise.py [--lexicon FILE] "G.O. எண் 123-இன்படி ₹2,450 கோடி"    # prints the spoken form
    from tamil_normalise import normalise, load_lexicon; normalise(text, load_lexicon(path))

Standard-library Python, so the TTS venv and the renderer can both import it. It does:
  numbers in the Indian system with spoken joins (1,247 -> ஆயிரத்து இருநூற்று நாற்பத்தேழு; 23,000 -> இருபத்து மூவாயிரம்),
  ordinals (3-வது, 12-ஆம்), dates (dd.mm.yyyy, dd/mm/yyyy), clock times (6:30 -> ஆறரை), ₹ / Rs. amounts, %, decimals,
  case suffixes after a hyphen (123-இன்படி -> ...மூன்றின்படி), acronyms letter by letter (ABC -> ஏபிசி).
The pronunciation lexicon is the DEPLOYMENT'S file (tab-separated: written, spoken in Tamil script, kind, note; see
../examples/tamil-lexicon.example.tsv). Latin words it lacks get a rough spelling and, if `unknown_log` is given, are
appended there so the lexicon can grow from real scripts.
"""
import re
import sys
import unicodedata
from pathlib import Path


VOWEL_SIGN = {"அ": "", "ஆ": "ா", "இ": "ி", "ஈ": "ீ", "உ": "ு", "ஊ": "ூ", "எ": "ெ", "ஏ": "ே",
              "ஐ": "ை", "ஒ": "ொ", "ஓ": "ோ", "ஔ": "ௌ"}
FRONT_SIGNS = set("ிீெேை")          # these take a ய glide before a vowel: கோடி + ஏ -> கோடியே
VALLINAM = set("கசதப")


def sandhi(a, b):
    """Join two Tamil words the way speech joins them (இருபத்து+ஒன்று -> இருபத்தொன்று, மூன்று+இன்படி -> மூன்றின்படி)."""
    if not a or not b:
        return a + b
    v = b[0]
    if v not in VOWEL_SIGN:
        return a + b
    rest = b[1:]
    if a[-1] in "ு்":                           # drop the u / dead consonant, the vowel rides on it
        return a[:-1] + VOWEL_SIGN[v] + rest
    if a[-1] in FRONT_SIGNS:
        return a + "ய" + VOWEL_SIGN[v] + rest
    return a + "வ" + VOWEL_SIGN[v] + rest


def join_words(words):
    """Space-join, doubling a வல்லினம் after a combining form: ஆயிரத்து + தொள்ளாயிரத்து -> ஆயிரத்துத் தொள்ளாயிரத்து."""
    out = []
    for w in words:
        if out and (out[-1].endswith("த்து") or out[-1].endswith("ற்று")) and w[0] in VALLINAM:
            out[-1] += w[0] + "்"
        out.append(w)
    return " ".join(out)


# ---------------------------------------------------------------- numbers
ONES = ["பூஜ்ஜியம்", "ஒன்று", "இரண்டு", "மூன்று", "நான்கு", "ஐந்து", "ஆறு", "ஏழு", "எட்டு", "ஒன்பது"]
TEENS = ["பத்து", "பதினொன்று", "பன்னிரண்டு", "பதின்மூன்று", "பதினான்கு", "பதினைந்து", "பதினாறு",
         "பதினேழு", "பதினெட்டு", "பத்தொன்பது"]
TENS = {2: "இருபது", 3: "முப்பது", 4: "நாற்பது", 5: "ஐம்பது", 6: "அறுபது", 7: "எழுபது", 8: "எண்பது", 9: "தொண்ணூறு"}
TENS_C = {2: "இருபத்து", 3: "முப்பத்து", 4: "நாற்பத்து", 5: "ஐம்பத்து", 6: "அறுபத்து", 7: "எழுபத்து",
          8: "எண்பத்து", 9: "தொண்ணூற்று"}
HUND = {1: "நூறு", 2: "இருநூறு", 3: "முந்நூறு", 4: "நானூறு", 5: "ஐந்நூறு", 6: "அறுநூறு", 7: "எழுநூறு",
        8: "எண்ணூறு", 9: "தொள்ளாயிரம்"}
HUND_C = {1: "நூற்று", 2: "இருநூற்று", 3: "முந்நூற்று", 4: "நானூற்று", 5: "ஐந்நூற்று", 6: "அறுநூற்று",
          7: "எழுநூற்று", 8: "எண்ணூற்று", 9: "தொள்ளாயிரத்து"}
THOUSAND_OF = {"மூன்று": "மூவாயிரம்", "நான்கு": "நாலாயிரம்", "ஐந்து": "ஐயாயிரம்"}   # also பதின்மூன்று -> பதின்மூவாயிரம்


def _lt100(n):
    if n < 10:
        return [ONES[n]]
    if n < 20:
        return [TEENS[n - 10]]
    t, u = divmod(n, 10)
    if u == 0:
        return [TENS[t]]
    if ONES[u][0] in VOWEL_SIGN:
        return [sandhi(TENS_C[t], ONES[u])]
    return [TENS_C[t], ONES[u]]


def _lt1000(n):
    h, r = divmod(n, 100)
    if not h:
        return _lt100(r)
    return [HUND[h]] if not r else [HUND_C[h]] + _lt100(r)


def _combining(word):
    """The form a number word takes when more follows: ஆயிரம் -> ஆயிரத்து, லட்சம் -> லட்சத்து, கோடி -> கோடியே."""
    if word.endswith("ம்"):
        return word[:-2] + "த்து"
    if word.endswith("கோடி"):
        return word + "யே"
    return word


def number_words(n):
    """A non-negative integer in Tamil words (Indian grouping: ஆயிரம், லட்சம், கோடி)."""
    if n < 1000:
        return _lt1000(n)
    for unit, name in ((10 ** 7, "கோடி"), (10 ** 5, "லட்சம்")):
        if n >= unit:
            q, r = divmod(n, unit)
            head = ["ஒரு", name] if q == 1 else number_words(q) + [name]
            if not r:
                return head
            return head[:-1] + [_combining(head[-1])] + number_words(r)
    q, r = divmod(n, 1000)
    if q == 1:
        head = ["ஆயிரம்"]
    else:
        ws = number_words(q)
        last = ws[-1]
        stem = next((k for k in THOUSAND_OF if last.endswith(k)), None)
        head = ws[:-1] + [last[: -len(stem)] + THOUSAND_OF[stem] if stem else sandhi(last, "ஆயிரம்")]
    if not r:
        return head
    return head[:-1] + [_combining(head[-1])] + _lt1000(r)


def num(n):
    return join_words(number_words(n))


def ordinal_aam(n):
    """15 -> பதினைந்தாம், 1947 -> ஆயிரத்துத் தொள்ளாயிரத்து நாற்பத்தேழாம்."""
    ws = number_words(n)
    return join_words(ws[:-1] + [sandhi(ws[-1], "ஆம்")])


def ordinal_vathu(n):
    if n == 1:
        return "முதலாவது"
    ws = number_words(n)
    return join_words(ws[:-1] + [sandhi(ws[-1], "ஆவது")])


def digits(s):
    return " ".join(ONES[int(c)] for c in s)


MONTHS = ["", "ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்",
          "அக்டோபர்", "நவம்பர்", "டிசம்பர்"]


def date_words(d, m, y):
    return f"{ordinal_aam(y)} ஆண்டு {MONTHS[m]} {ordinal_aam(d)} தேதி"


def time_words(h, m):
    hw = num(h)
    if m == 0:
        return hw
    if m == 30:
        return sandhi(hw, "அரை")
    if m == 15:
        return sandhi(hw, "ஏ") + " கால்"
    if m == 45:
        return sandhi(hw, "ஏ") + " முக்கால்"
    return f"{hw} {num(m)}"


# ---------------------------------------------------------------- lexicon + Latin
LETTER = {"A": "ஏ", "B": "பி", "C": "சி", "D": "டி", "E": "இ", "F": "எஃப்", "G": "ஜி", "H": "ஹெச்", "I": "ஐ",
          "J": "ஜே", "K": "கே", "L": "எல்", "M": "எம்", "N": "என்", "O": "ஓ", "P": "பி", "Q": "க்யூ", "R": "ஆர்",
          "S": "எஸ்", "T": "டி", "U": "யூ", "V": "வி", "W": "டபிள்யூ", "X": "எக்ஸ்", "Y": "வை", "Z": "இசட்"}


def load_lexicon(path=None):
    """{written: spoken} from a TSV lexicon (written<TAB>spoken[<TAB>kind<TAB>note]); `#` lines and a header row skipped."""
    lex = {}
    path = Path(path).expanduser() if path else None
    if path and path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) >= 2 and cols[0] != "written":
                lex[cols[0].strip()] = cols[1].strip()
    return lex


# A rough English-spelling -> Tamil-script rule, only for words the lexicon lacks. Longest pattern first.
_ROUGH = [("tion", "ஷன்"), ("sh", "ஷ்"), ("ch", "ச்"), ("th", "த்"), ("ph", "ஃப்"), ("ck", "க்"), ("ng", "ங்"),
          ("b", "ப்"), ("c", "க்"), ("d", "ட்"), ("f", "ஃப்"), ("g", "க்"), ("h", "ஹ்"), ("j", "ஜ்"), ("k", "க்"),
          ("l", "ல்"), ("m", "ம்"), ("n", "ன்"), ("p", "ப்"), ("q", "க்"), ("r", "ர்"), ("s", "ஸ்"), ("t", "ட்"),
          ("v", "வ்"), ("w", "வ்"), ("x", "க்ஸ்"), ("y", "ய்"), ("z", "ஸ்")]
# vowel spellings -> (sign after a consonant, letter on its own)
_ROUGH_V = [("ee", "ீ", "ஈ"), ("oo", "ூ", "ஊ"), ("ea", "ீ", "ஈ"), ("ai", "ே", "ஏ"), ("ay", "ே", "ஏ"),
            ("ou", "ௌ", "ஔ"), ("ow", "ோ", "ஓ"), ("a", "", "அ"), ("e", "ெ", "எ"), ("i", "ி", "இ"),
            ("o", "ொ", "ஒ"), ("u", "ு", "உ")]


def rough_tamil(word):
    out, w, i = "", word.lower(), 0
    while i < len(w):
        for pat, sign, letter in _ROUGH_V:
            if w.startswith(pat, i):
                out = out[:-1] + sign if out.endswith("்") else out + letter
                i += len(pat)
                break
        else:
            for pat, ta in _ROUGH:
                if w.startswith(pat, i):
                    out += ta
                    i += len(pat)
                    break
            else:
                i += 1
    return out


def latin_word(word, lex, unknown_log=None):
    hit = lex.get(word) or lex.get(word.lower()) or lex.get(word.capitalize())
    if hit:
        return hit
    if word.isupper() and 1 < len(word) <= 6:
        return "".join(LETTER[c] for c in word)
    if unknown_log:
        try:
            with Path(unknown_log).expanduser().open("a", encoding="utf-8") as f:
                f.write(word + "\n")
        except OSError:
            pass
    return rough_tamil(word)


# ---------------------------------------------------------------- the pass
def _attach(spoken, suffix):
    """A hyphen suffix: Thoothukudi-யில் -> தூத்துக்குடியில், 123-இன்படி -> ...மூன்றின்படி."""
    if not suffix:
        return spoken
    head, _, last = spoken.rpartition(" ")
    return (head + " " if head else "") + sandhi(last, suffix)


TA = "஀-௿"
SUF = rf"(?:-([{TA}]+))?"


def normalise(text, lex=None, unknown_log=None):
    """The spoken form of `text`. `lex` is a {written: spoken} dict (load_lexicon); None means no lexicon."""
    lex = lex or {}
    t = unicodedata.normalize("NFC", text)
    t = t.replace("—", ", ").replace("–", ", ").replace("“", "").replace("”", "").replace("‘", "").replace("’", "")

    # 1) lexicon entries that carry punctuation or spaces (G.O., Dr., Seoyon E-Hwa): longest first
    for w in sorted((k for k in lex if not re.fullmatch(r"[A-Za-z]+", k)), key=len, reverse=True):
        t = re.sub(r"(?<![A-Za-z])" + re.escape(w) + rf"(?:-(?=[{TA}]))?", lex[w], t)

    # 2) dates, times, money, percent, ordinals, decimals, integers
    t = re.sub(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b" + SUF,
               lambda m: _attach(date_words(int(m[1]), int(m[2]), int(m[3])), m[4]), t)
    t = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda m: time_words(int(m[1]), int(m[2])), t)
    t = re.sub(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d+)?)(?:\s*(கோடி|லட்சம்|ஆயிரம்))?",
               lambda m: " ".join(x for x in (_num_text(m[1]), m[2], "ரூபாய்") if x), t)
    t = re.sub(r"([\d,]+(?:\.\d+)?)\s*%", lambda m: _num_text(m[1]) + " விழுக்காடு", t)
    t = re.sub(r"(?<![\d,.])(\d[\d,]*)\s*-?\s*வது", lambda m: ordinal_vathu(int(m[1].replace(",", ""))), t)
    t = re.sub(r"(?<![\d,.])(\d[\d,]*)\s*-\s*ஆம்", lambda m: ordinal_aam(int(m[1].replace(",", ""))), t)
    t = re.sub(r"(\d[\d,]*(?:\.\d+)?)" + SUF, lambda m: _attach(_num_text(m[1]), m[2]), t)

    # 3) Latin words: lexicon, acronym letters, or a rough spelling (logged)
    t = re.sub(rf"([A-Za-z][A-Za-z']*)" + SUF, lambda m: _attach_plain(latin_word(m[1], lex, unknown_log), m[2]), t)

    t = re.sub(r"\s+([,.;:!?])", r"\1", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def _attach_plain(spoken, suffix):
    if not suffix:
        return spoken
    if suffix[0] in VOWEL_SIGN:
        return _attach(spoken, suffix)
    return spoken + suffix


def _num_text(s):
    s = s.replace(",", "")
    if "." in s:
        a, b = s.split(".", 1)
        return f"{num(int(a or 0))} புள்ளி {digits(b)}"
    return num(int(s))


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Tamil text -> its spoken form")
    ap.add_argument("--lexicon")
    ap.add_argument("text", nargs="*")
    a = ap.parse_args()
    print(normalise(" ".join(a.text) if a.text else sys.stdin.read(), load_lexicon(a.lexicon)))

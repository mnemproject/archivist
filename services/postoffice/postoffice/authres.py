"""The receiving provider's `Authentication-Results` (RFC 8601), read from the RAW message, server-side.

Why not the Worker's `verdicts`: the Email Worker reads `message.headers.get("authentication-results")`, which
JOINS every A-R field in the message (the provider's AND any the sender wrote), then takes the first
`dmarc=<token>` substring it finds, so a sender can put `dmarc=pass` in their own A-R field, a comment, a
quoted string or an `smtp.mailfrom` local part. Those verdicts are no longer used for any delivery decision
(they still feed the `quarantined` triage flag on a delivered leaf).

What this trusts instead, and only this:

  * the FIRST `Authentication-Results` field of the message's header block. The receiving provider prepends its
    own field, so anything the sender wrote comes after it and is ignored;
  * only when that field's authserv-id equals the provider's (`AUTHSERV_ID`, overridable with
    `POSTOFFICE_AUTHSERV_ID`); a field from any other authserv-id is not trusted;
  * parsed per RFC 8601 §2.2: comments `( … )` (nested, with quoted-pairs) are whitespace, quoted strings are
    single values, `;` separates resinfos, and only a well-formed `method=result` clause counts. A `dmarc=pass`
    inside a comment, a quoted string, or a property value is never a dmarc clause. A comment or quoted string
    that CONTAINS a `;` makes the whole field untrusted: an unbalanced `"` or `(` in one sender-controlled value
    closed in a later one would otherwise swallow the provider's own resinfos between them. So does ANY
    malformed resinfo — the field is never salvaged clause by clause;
  * from that field: the ONE `dmarc` clause's result and its `header.from` property. A field that does not
    parse, or holds more than one dmarc clause, or more than one `header.from` in it, is not trusted.

Residual risk, stated: if the provider ever does NOT add its own field, the first field is the sender's, and a
sender can write the provider's authserv-id. The authserv-id and the provider's placement must be confirmed
against a real delivery before the first deploy.
"""
from __future__ import annotations

import os
import re
from typing import Optional

# The authserv-id Cloudflare Email Routing writes on the A-R field it adds. NOT yet confirmed against a live
# delivery: confirm it (and that Cloudflare PREPENDS the field) before the first deploy.
AUTHSERV_ID = "mx.cloudflare.net"
AUTHSERV_ID_ENV = "POSTOFFICE_AUTHSERV_ID"


def expected_authserv_id() -> str:
    """The authserv-id to trust — `POSTOFFICE_AUTHSERV_ID` when set, else `AUTHSERV_ID`."""
    return (os.environ.get(AUTHSERV_ID_ENV) or AUTHSERV_ID).strip().lower()


def _head(raw_bytes: bytes) -> str:
    text = raw_bytes.decode("utf-8", errors="replace")
    return re.split(r"\r?\n\r?\n", text, maxsplit=1)[0]


def header_block_unsafe(raw_bytes: bytes) -> bool:
    """True when the header block holds a bare CR (one not followed by LF) or a NUL. Python's email parser
    (and other MTAs) split lines on a bare CR where `header_fields` does not, so such a block can hide a field
    (a second `From`) from one reader and not the other: a message like this has NO trusted sender."""
    head = _head(raw_bytes)
    return "\x00" in head or bool(re.search(r"\r(?!\n)", head))


def header_fields(raw_bytes: bytes, *, lenient: bool = False) -> list:
    """`[(name, unfolded_value), …]` for the message's header block, in message order — RFC 5322 unfolding
    (a line starting with SP/HTAB continues the previous field). A line that is not `name: value` is skipped;
    a continuation with no field before it is skipped. `lenient` also splits on a bare CR / NUL."""
    head = _head(raw_bytes)
    fields: list = []
    # lenient: ALSO split on a bare CR and on NUL — used only to FIND every From an unsafe block may hide (for
    # the deny check), never to trust anything
    for line in re.split(r"\r?\n|\r|\x00" if lenient else r"\r?\n", head):
        if line[:1] in (" ", "\t"):
            if fields:
                fields[-1][1] += line
            continue
        name, sep, value = line.partition(":")
        if not sep or not name or any(c in name for c in " \t"):
            continue
        fields.append([name, value])
    return [(n, v.strip()) for n, v in fields]


# RFC 8601 §2.2: method is a Keyword with an optional "/" version, result a Keyword (letters, digits, hyphen)
_KEYWORD = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_METHOD = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[0-9]+)?")


class _Malformed(ValueError):
    pass


def _lex(s: str) -> list:
    """Tokens `(kind, text, ws_before)`: kind `w` (a run of non-special characters), `q` (a quoted string's
    content), `;` or `=`. Comments and whitespace only set `ws_before` on the next token."""
    toks: list = []
    i, ws = 0, True
    while i < len(s):
        c = s[i]
        if c in " \t\r\n":
            ws, i = True, i + 1
            continue
        if c == "(":
            depth = 0
            while True:
                if i >= len(s):
                    raise _Malformed("unterminated comment")
                c = s[i]
                if c == ";":
                    # a `;` inside a comment is how a sender-controlled `(` in one value and `)` in a later one
                    # swallow the provider's own resinfo between them: the whole field is untrusted
                    raise _Malformed("';' inside a comment")
                if c == "\\":
                    i += 2
                    continue
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            ws = True
            continue
        if c == ")":
            raise _Malformed("stray )")
        if c == '"':
            j, buf = i + 1, []
            while True:
                if j >= len(s):
                    raise _Malformed("unterminated quoted string")
                if s[j] == "\\" and j + 1 < len(s):
                    buf.append(s[j + 1])
                    j += 2
                    continue
                if s[j] == '"':
                    break
                buf.append(s[j])
                j += 1
            if ";" in s[i:j]:
                # same swallow as above, with an unbalanced `"` in one sender value and another in a later one
                raise _Malformed("';' inside a quoted string")
            toks.append(("q", "".join(buf), ws))
            ws, i = False, j + 1
            continue
        if c in ";=":
            toks.append((c, c, ws))
            ws, i = False, i + 1
            continue
        j = i
        while j < len(s) and s[j] not in ' \t\r\n();="':
            j += 1
        toks.append(("w", s[i:j], ws))
        ws, i = False, j
    return toks


def _value(toks: list, i: int) -> tuple:
    """A value starting at `toks[i]`: that token plus every token glued to it with no whitespace between
    (`"local"@domain`, a base64 `header.b=abc=`). Returns `(text, next_index)`."""
    if i >= len(toks) or toks[i][0] == ";":
        raise _Malformed("missing value")
    parts = [toks[i][1]]
    i += 1
    while i < len(toks) and not toks[i][2] and toks[i][0] in ("w", "q", "="):
        parts.append(toks[i][1])
        i += 1
    return "".join(parts), i


def _resinfo(seg: list) -> Optional[dict]:
    """One resinfo `method[/version]=result [reason=…] *(ptype.property=value)` → `{method, result, props}`;
    `none` (no-result) → None. Anything else raises `_Malformed`."""
    if len(seg) == 1 and seg[0][0] == "w" and seg[0][1].lower() == "none":
        return None
    if len(seg) < 3 or seg[0][0] != "w" or seg[1][0] != "=" or seg[2][0] != "w":
        raise _Malformed("not method=result")
    if not _METHOD.fullmatch(seg[0][1]) or not _KEYWORD.fullmatch(seg[2][1]):
        raise _Malformed(f"not a method=result keyword pair: {seg[0][1]}={seg[2][1]}")
    method = seg[0][1].split("/", 1)[0].lower()
    result = seg[2][1].lower()
    props: dict = {}
    i = 3
    while i < len(seg):
        name = seg[i]
        if name[0] != "w" or i + 1 >= len(seg) or seg[i + 1][0] != "=":
            raise _Malformed(f"bad property near {name[1]!r}")
        value, i = _value(seg, i + 2)
        key = name[1].lower()
        if key == "reason":
            continue
        if "." not in key:
            raise _Malformed(f"property {key!r} is not ptype.property")
        props.setdefault(key, []).append(value)
    return {"method": method, "result": result, "props": props}


def parse_authres(value: str) -> dict:
    """`{authserv_id, resinfos}` for one A-R field value. Raises `_Malformed` (a ValueError)."""
    toks = _lex(value)
    segs, cur = [], []
    for t in toks:
        if t[0] == ";":
            segs.append(cur)
            cur = []
        else:
            cur.append(t)
    segs.append(cur)
    head = segs[0]
    if not head or head[0][0] not in ("w", "q") or len(head) > 2 or (len(head) == 2 and head[1][0] != "w"):
        raise _Malformed("bad authserv-id")
    resinfos = []
    for seg in segs[1:]:
        if not seg:
            raise _Malformed("empty resinfo")
        r = _resinfo(seg)
        if r is not None:
            resinfos.append(r)
    return {"authserv_id": head[0][1].strip().lower(), "resinfos": resinfos}


def provider_auth_results(fields: list, *, authserv_id: Optional[str] = None) -> dict:
    """What the receiving provider's A-R field says, from `header_fields(raw)` — always a dict:
    `{trusted, why, authserv_id, dmarc, header_from, count}`. `trusted` is True only for the FIRST A-R field,
    parsed cleanly, from the expected authserv-id; `dmarc` / `header_from` are set only then (and only from
    that field's one dmarc clause)."""
    expected = (authserv_id or expected_authserv_id()).strip().lower()
    ars = [v for n, v in fields if n.lower() == "authentication-results"]
    out = {"trusted": False, "why": "", "authserv_id": None, "dmarc": None, "header_from": None,
           "count": len(ars)}
    if not ars:
        return {**out, "why": "no Authentication-Results header"}
    try:
        parsed = parse_authres(ars[0])
    except ValueError as e:
        return {**out, "why": f"first Authentication-Results does not parse: {e}"}
    out["authserv_id"] = parsed["authserv_id"]
    if parsed["authserv_id"] != expected:
        return {**out, "why": f"first Authentication-Results is from {parsed['authserv_id']!r}, "
                              f"not the provider {expected!r}"}
    dmarcs = [r for r in parsed["resinfos"] if r["method"] == "dmarc"]
    if len(dmarcs) != 1:
        return {**out, "trusted": True, "why": f"{len(dmarcs)} dmarc clauses in the provider's field"}
    d = dmarcs[0]
    hf = d["props"].get("header.from") or []
    return {**out, "trusted": True, "why": "provider field", "dmarc": d["result"],
            "header_from": hf[0].strip().lower() if len(hf) == 1 else None}


__all__ = ["AUTHSERV_ID", "AUTHSERV_ID_ENV", "expected_authserv_id", "header_block_unsafe", "header_fields",
           "parse_authres",
           "provider_auth_results"]

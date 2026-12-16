"""Who sent this message, as far as the post office can PROVE it — the sender an inbox policy is applied to
(organization build plan D2).

`physical.inbox_policy.decide` trusts the string it is given, so the drain hands it only an AUTHENTICATED
sender. Every input here is something the ENDPOINT derived server-side from the raw message
(`postoffice.app._rebuild_packet`); nothing the Email Worker computed is trusted for this:

  * `auth_results` — the receiving provider's FIRST `Authentication-Results` field, parsed per RFC 8601 and
    trusted only for the provider's authserv-id (`postoffice.authres`). `dmarc=pass` there means an SPF or
    DKIM pass ALIGNED with the From domain, and its `header.from` names that domain;
  * `from_raw` — every `From` field exactly as written in the header block (no MIME decoding);
  * `from` — the first From header as the stdlib decodes it (only cross-checked here).

The sender is the address in the ONE raw `From` field when ALL of these hold, else None:

  0. the header block holds no bare CR and no NUL (`header_block_unsafe`; such a block can hide a field);
  1. the provider's field is trusted and its one dmarc clause says `pass`;
  2. the message has exactly one `From` field;
  3. that field holds exactly one address, written LITERALLY (no encoded-word that decodes to anything with an
     `@`; no group or route syntax — no `:` / `;` outside a quoted display name), and the decoded `From`
     yields the same address;
  4. the local part is ASCII and the domain is a domain the D1 matcher accepts (a plain IDN is fine);
  5. that domain, canonicalised the D1 way (`inbox_policy.canonical_domain`), EQUALS the provider's
     `header.from` — the domain DMARC actually evaluated.

The address is NFC-normalised. `envelope_from` is never used. DMARC authenticates the DOMAIN, not the local
part: an exact-address `allow` entry trusts the sending domain to keep its users from forging each other.
"""
from __future__ import annotations

import re
import unicodedata
from email.header import decode_header
from email.utils import getaddresses
from typing import Any, Optional, Tuple

_ENCODED_WORD = re.compile(r"=\?[^?\s]+\?[bBqQ]\?[^?\s]*\?=")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def _decoded(word: str) -> str:
    try:
        return "".join(p.decode(c or "utf-8", errors="replace") if isinstance(p, bytes) else p
                       for p, c in decode_header(word))
    except Exception:  # noqa: BLE001 — an encoded-word that will not decode is refused by the caller
        return "@"


def _one_address(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    found = getaddresses([value])
    if len(found) != 1:
        return None
    addr = found[0][1].strip()
    return addr if addr.count("@") == 1 and all(addr.split("@")) else None


def raw_from_address(raw: Any) -> Tuple[Optional[str], str]:
    """`(address, why)` — the one address written literally in a raw `From` field value, or `(None, why)`."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "no From header"
    for word in _ENCODED_WORD.findall(raw):
        if "@" in _decoded(word):
            return None, "an encoded-word in From decodes to an address"
    if re.search(r"[:;]", _QUOTED.sub('""', raw)):
        return None, "From uses group or route syntax"
    addr = _one_address(raw)
    if addr is None:
        return None, "From does not hold exactly one address"
    if addr not in raw or "=?" in addr:
        return None, "From address is not written literally"
    return addr, ""


def authenticated_sender(packet: dict) -> Tuple[Optional[str], str]:
    """`(address, basis)` for the provider-authenticated From address, or `(None, why)`. PURE."""
    from physical.inbox_policy import canonical_domain

    ar = packet.get("auth_results")
    if not isinstance(ar, dict) or ar.get("trusted") is not True:
        why = ar.get("why") if isinstance(ar, dict) else "none recorded"
        return None, f"no trusted provider Authentication-Results ({why})"
    if packet.get("header_block_unsafe") is not False:
        return None, "header block has a bare CR or NUL (or was not checked for one)"
    if ar.get("dmarc") != "pass":
        return None, f"provider dmarc={ar.get('dmarc')!r}"
    count = packet.get("from_header_count")
    raws = packet.get("from_raw")
    if isinstance(count, bool) or count != 1 or not isinstance(raws, list) or len(raws) != 1:
        return None, f"not exactly one From header (from_header_count={count!r})"
    addr, why = raw_from_address(raws[0])
    if addr is None:
        return None, why
    decoded = _one_address(packet.get("from"))
    if decoded is None or decoded.lower() != addr.lower():
        return None, "decoded From names a different address than the raw header"
    addr = unicodedata.normalize("NFC", addr)
    local, domain = addr.split("@")
    if not local.isascii():
        return None, "non-ASCII local part"
    dom = canonical_domain(domain)
    if dom is None:
        return None, "From domain is not a domain"
    hf = canonical_domain(ar.get("header_from"))
    if hf is None:
        return None, "provider dmarc clause has no usable header.from"
    if hf != dom:
        return None, f"From domain {dom!r} is not the provider's header.from {hf!r}"
    return addr, "provider dmarc=pass, header.from matches the From domain"


def unauthenticated_from_values(packet: dict) -> list:
    """Every From value the packet carries, raw (all fields) and decoded — what a DENY check runs over when the
    sender could not be authenticated."""
    out = [v for v in (packet.get("from_raw") or []) if isinstance(v, str)]
    if isinstance(packet.get("from"), str):
        out.append(packet["from"])
    return out


__all__ = ["authenticated_sender", "raw_from_address", "unauthenticated_from_values"]

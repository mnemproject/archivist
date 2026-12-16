r"""Reverse-domain archive paths: where a fetched web item lives inside an archive book.

THE RULE (one URL + its publication time -> one book path; the same inputs always give the same path):

    https://www.krebsonsecurity.com/2026/12/foo-bar/   published 2026-12-11
        -> /com/krebsonsecurity/2026/12/11/foo-bar

1. **Scheme.** Only `http` and `https`. Anything else (`file:`, `ftp:`, `data:` ...) is refused.
2. **No user-info, no backslash.** A URL carrying `user@` (or `user:pw@`) in its authority, or a `\` anywhere,
   is refused. Parsers disagree on both: `http://evil.com\@good.com/` is `good.com` to `urllib` but `evil.com`
   to a WHATWG fetcher (a browser), so the path would name one site while the bytes came from another.
3. **Host.** Taken from the URL's authority: any `:port` is dropped (a malformed port is refused), it is
   lower-cased and IDNA-encoded (`bücher.de` -> `xn--bcher-kva.de`), a trailing dot is dropped and ONE leading
   `www.` label is stripped. Refused: an empty host; an IP-literal host (v4 or v6), since an address names a
   machine, not a publisher; a single-label host (`localhost`, an intranet name); and a host over 253
   characters.
4. **Labels reversed.** `blog.example.co.uk` -> `/uk/co/example/blog`. Every label must be `[a-z0-9-]{1,63}`,
   must not start or end with `-`, must not be a bare `xn--`, and must not be all digits: a path segment that
   is all digits where a NAME is expected would read, to a `mnem::` link, as a channel number.
5. **Date shard.** `YYYY/MM/DD` from `published_at`, converted to UTC (a naive datetime is taken as UTC).
6. **Slug.** The caller's `slug`, else the last non-empty URL path segment (percent-decoded, a short file
   extension such as `.html` removed). It is normalised to `[a-z0-9-]{1,80}`: lower-cased, every run of
   other characters becomes one `-`, leading/trailing `-` trimmed, cut to 80. A slug the CALLER gave that
   normalises to nothing or to all digits is refused. A slug DERIVED from the URL that does (no path, or a
   numeric id like `/posts/12345`) falls back to an 8-hex hash of the full URL, so the path stays stable and
   never reads as a channel.

COLLISIONS ARE EXPECTED. The path is a NAME, not an identity: different URLs can map to one path. The query
string and fragment are ignored, `http` and `https` agree, `www.` is stripped, and two different URL paths
whose last segments normalise alike (`/a/post`, `/b/Post.html`) on the same day share a slug. So any WRITER
keyed by this path must store the source URL with the record and must REFUSE to file over an existing record
whose stored source URL differs (never overwrite it silently).

KNOWN LIMIT, IDNA: the host is encoded with Python's built-in `idna` codec, which is IDNA 2003. IDNA 2008
(what browsers and registries use) differs for a few characters: `straße.de` is `strasse.de` here
(2003 maps `ß` to `ss`) but `xn--strae-oqa.de` under 2008. The `idna` package (2008) is not a dependency of
this package; switching to it would move those few paths, so it is a deliberate, versioned change.

The module is pure: no I/O, no book. The Reading Room's article capture (mnem-reading-room#369) and the agent
timeline (`content.agent_timeline`) name records by the path it returns.
"""
from __future__ import annotations

import hashlib
import ipaddress
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

SLUG_MAX = 80
HOST_MAX = 253
_LABEL_RE = re.compile(r"[a-z0-9-]{1,63}")
_SLUG_RE = re.compile(r"[a-z0-9-]{1,80}")
_NON_SLUG = re.compile(r"[^a-z0-9]+")
_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,5}$")


class ReverseDomainError(ValueError):
    """The URL (or slug) cannot be placed under the reverse-domain rule."""


def to_utc(when: Any) -> datetime:
    """A datetime or ISO-8601 string as an aware UTC datetime (naive is taken as UTC)."""
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when.strip().replace("Z", "+00:00"))
        except ValueError as e:
            raise ReverseDomainError(f"published_at {when!r} is not an ISO-8601 time") from e
    if not isinstance(when, datetime):
        raise ReverseDomainError(f"published_at must be a datetime or ISO string, got {type(when).__name__}")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def host_labels(url: str) -> list:
    """The URL's host as validated labels in DNS order (`www.` stripped), after the scheme/host refusals."""
    if not isinstance(url, str) or not url.strip():
        raise ReverseDomainError("empty URL")
    if "\\" in url:
        raise ReverseDomainError(f"URL {url!r} contains a backslash; parsers disagree on where its host is")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        raise ReverseDomainError(f"only http(s) URLs are archived, not {parts.scheme or 'a scheme-less'!r} URL")
    if "@" in parts.netloc:
        raise ReverseDomainError(f"URL {url!r} carries user-info (`...@`); parsers disagree on where its host is")
    try:
        host = parts.hostname          # lower-cased, user-info and port removed, IPv6 brackets removed
        parts.port                     # noqa: B018 — raises on a non-numeric or out-of-range port
    except ValueError as e:            # a malformed authority (bad port, stray bracket)
        raise ReverseDomainError(f"malformed host in {url!r}: {e}") from e
    host = (host or "").rstrip(".")
    if not host:
        raise ReverseDomainError(f"URL {url!r} has no host")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass
    else:
        raise ReverseDomainError(f"IP-literal host {host!r} is refused: archive by a publisher's domain name")
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as e:
        raise ReverseDomainError(f"host {host!r} cannot be IDNA-encoded: {e}") from e
    if len(host) > HOST_MAX:
        raise ReverseDomainError(f"host is {len(host)} characters; a DNS name is at most {HOST_MAX}")
    labels = host.split(".")
    if len(labels) < 2:
        raise ReverseDomainError(f"single-label host {host!r} is refused: archive by a public domain name")
    if labels[0] == "www" and len(labels) > 2:
        labels = labels[1:]
    for label in labels:
        if not _LABEL_RE.fullmatch(label):
            raise ReverseDomainError(f"host label {label!r} in {host!r} is not [a-z0-9-]{{1,63}}")
        if label.startswith("-") or label.endswith("-"):
            raise ReverseDomainError(f"host label {label!r} in {host!r} starts or ends with '-'")
        if label == "xn--":
            raise ReverseDomainError(f"host label {label!r} in {host!r} is a bare IDNA prefix")
        if label.isdigit():
            raise ReverseDomainError(f"host label {label!r} in {host!r} is all digits; a link would read it "
                                     f"as a channel")
    return labels


def url_hash_slug(url: str) -> str:
    """The fallback slug: 8 hex characters of sha256(url). The first 8-character window of the digest that
    holds a letter is used, so the fallback itself is never all digits (a window of all digits in every
    position of a 64-character digest does not happen in practice; the last window is the backstop)."""
    digest = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()
    for i in range(0, len(digest) - 7):
        window = digest[i:i + 8]
        if not window.isdigit():
            return window
    return "h" + digest[:7]


def normalise_slug(raw: str) -> str:
    """`raw` reduced to `[a-z0-9-]{0,80}` (may return "" — the caller decides what that means)."""
    s = _NON_SLUG.sub("-", (raw or "").lower()).strip("-")
    return s[:SLUG_MAX].strip("-")


def _derived_slug(url: str) -> str:
    path = urlsplit(url.strip()).path
    segments = [unquote(s) for s in path.split("/") if s.strip()]
    if not segments:
        return ""
    last = _EXT_RE.sub("", segments[-1])
    return normalise_slug(last)


def slug_for(url: str, slug: Optional[str] = None) -> str:
    """The item's slug under the rule in the module docstring."""
    if slug is not None:
        s = normalise_slug(slug)
        if not s:
            raise ReverseDomainError(f"slug {slug!r} has no usable characters ([a-z0-9-])")
        if s.isdigit():
            raise ReverseDomainError(f"slug {slug!r} is all digits; a link would read it as a channel")
        return s
    s = _derived_slug(url)
    if not s or s.isdigit():
        return url_hash_slug(url)
    return s


def reverse_domain_path(url: str, *, published_at: Any, slug: Optional[str] = None) -> str:
    """The book path for `url` published at `published_at` — see the module docstring for the rule."""
    labels = host_labels(url)
    when = to_utc(published_at)
    s = slug_for(url, slug)
    assert _SLUG_RE.fullmatch(s), s
    return "/" + "/".join([*reversed(labels), f"{when:%Y}", f"{when:%m}", f"{when:%d}", s])

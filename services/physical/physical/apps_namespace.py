"""AD8: the `apps/` reverse-domain mapper (docs/design-first-run-research-and-publish.md §5.1, conflict C7).

INERT. A pure pair of functions; nothing imports it yet and nothing here reads or writes a book, a ledger or a chain.

A site's host is written reversed as a namespace path under the top-level `apps` namespace:
`blog.example.com` -> `apps/com/example/blog`; `bbc.co.uk` -> `apps/uk/co/bbc`. The path has no leading slash (the
namespace validator's own form is `"/" + path`). The mapping is one-to-one:

  apps_path(host)                         host -> "apps/<tld>/.../<label>"
  host_of(path)                          the exact inverse
  apps_path_from_reverse_domain(name)     `net.example.blog` (already reversed, the reverse-domain form) -> "apps/net/example/blog"
  reverse_domain_of(path)                the exact inverse

Rules (every refusal is a ValueError naming the label or limit):
  * a label is ASCII `[a-z0-9]` with inner `-` only: no empty label (`a..b`, a leading or trailing dot), no uppercase, no
    unicode (so no lookalikes: `ехample` with a Cyrillic `е` is refused, the punycode `xn--` form passes), no `.`-only
    name, no `..`, no leading or trailing hyphen, no whitespace or trailing newline;
  * a label is at most 63 characters and the whole name at most 253 (DNS; the namespace limits below are tighter and
    bind first: a label is effectively at most 40 and a host at most 194 characters), AND the namespace limits of the repo's
    validators hold: an encoded segment (`d-` counted) is at most 40 characters and `"/" + path` at most 200
    (`standing_rules.namespace_segments`; `app_registry.validate_namespace_path` and `directory_common.check_namespace_path`
    have no length limits and accept everything these two accept);
  * the top-level label (`com`, `sg`) may not be all digits, which also refuses IPv4 literals (`1.2.3.4`);
  * at least two labels (`tld` + one), at most `MAX_LABELS` = 7 (the namespace depth limit is 8 and `apps` takes one);
  * an ALL-DIGIT label (`163` in `163.com`) is written `d-163` (PROVISIONAL: C7 is still open in the design, room PR 407
    section 9; if the person decides another encoding only `_segment` and `_label` change) (C7: a namespace segment may not be all digits, it
    would read as a channel in a metarium:// link). A label that is already `d-` + digits would collide with that
    encoding, so it is refused on the way in: the mapping stays one-to-one.
"""
from __future__ import annotations

import re
from typing import Any

APPS_ROOT = "apps"
#: `apps` plus up to seven labels = the namespace depth limit (`NAMESPACE_MAX_DEPTH` = 8).
MAX_LABELS = 7
MIN_LABELS = 2
MAX_LABEL_LEN = 63
MAX_NAME_LEN = 253
#: The repo's own validators are tighter than DNS (physical.standing_rules.namespace_segments: a segment is at most 40
#: characters, `d-` prefix included, and the whole "/"-prefixed path at most 200). Every output must pass them all.
MAX_SEGMENT_LEN = 40
MAX_PATH_LEN = 200

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", re.ASCII)
_ALL_DIGITS = re.compile(r"[0-9]+", re.ASCII)
_DIGIT_SEGMENT = re.compile(r"d-([0-9]+)", re.ASCII)          # the C7 encoding of an all-digit label


def _labels(name: Any, what: str) -> list:
    if not isinstance(name, str):
        raise ValueError(f"{what} must be a string, not {type(name).__name__}")
    if not name:
        raise ValueError(f"{what} is empty")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"{what} is {len(name)} characters; at most {MAX_NAME_LEN} are allowed")
    labels = name.split(".")
    for lab in labels:
        if not lab:
            raise ValueError(f"{what} {name!r} has an empty label")
        if len(lab) > MAX_LABEL_LEN:
            raise ValueError(f"{what} {name!r}: label {lab[:12]!r}... is {len(lab)} characters; at most "
                             f"{MAX_LABEL_LEN} are allowed")
        if not _LABEL.fullmatch(lab):
            raise ValueError(f"{what} {name!r}: label {lab!r} must be lower-case ASCII letters, digits and inner "
                             f"hyphens (use the punycode xn-- form for non-ASCII)")
    if len(labels) < MIN_LABELS:
        raise ValueError(f"{what} {name!r} needs at least {MIN_LABELS} labels")
    if len(labels) > MAX_LABELS:
        raise ValueError(f"{what} {name!r} has {len(labels)} labels; at most {MAX_LABELS} are allowed")
    return labels


def _segment(label: str) -> str:
    if _ALL_DIGITS.fullmatch(label):
        seg = "d-" + label
    elif _DIGIT_SEGMENT.fullmatch(label):
        raise ValueError(f"label {label!r} is of the form d-<digits>, which is how an all-digit label is written; "
                         f"it cannot also be a real label")
    else:
        seg = label
    if len(seg) > MAX_SEGMENT_LEN:
        raise ValueError(f"label {label[:12]!r}... becomes a {len(seg)}-character namespace segment; at most "
                         f"{MAX_SEGMENT_LEN} are allowed")
    return seg


def _label(segment: str) -> str:
    m = _DIGIT_SEGMENT.fullmatch(segment)
    return m.group(1) if m else segment


def apps_path_from_reverse_domain(name: Any) -> str:
    """`net.example.blog` (reverse-domain order, top label first) -> `apps/net/example/blog`."""
    labels = _labels(name, "reverse-domain name")
    if _ALL_DIGITS.fullmatch(labels[0]):
        raise ValueError(f"reverse-domain name {name!r}: the top-level label {labels[0]!r} is all digits (an IP "
                         f"address or a numeric TLD is not a site)")
    path = "/".join([APPS_ROOT] + [_segment(lab) for lab in labels])
    if len("/" + path) > MAX_PATH_LEN:
        raise ValueError(f"reverse-domain name {name!r} makes a {len('/' + path)}-character namespace path; at most "
                         f"{MAX_PATH_LEN} are allowed")
    return path


def reverse_domain_of(path: Any) -> str:
    """The inverse of `apps_path_from_reverse_domain`: `apps/net/example/blog` -> `net.example.blog`."""
    if not isinstance(path, str):
        raise ValueError(f"apps path must be a string, not {type(path).__name__}")
    head, sep, rest = path.partition("/")
    if head != APPS_ROOT or not sep:
        raise ValueError(f"apps path {path!r} must be `{APPS_ROOT}/<tld>/<label>...` with no leading slash")
    segments = rest.split("/")
    if any(not s for s in segments):
        raise ValueError(f"apps path {path!r} has an empty segment")
    if any(s in (".", "..") or "." in s for s in segments):
        raise ValueError(f"apps path {path!r} has a '.' or '..' segment")
    name = ".".join(_label(s) for s in segments)
    # re-validate the decoded name: a path that decodes to a name no host can have (uppercase, 8 labels, ...) is refused
    _labels(name, "apps path")
    if apps_path_from_reverse_domain(name) != path:
        raise ValueError(f"apps path {path!r} is not in canonical form")
    return name


def apps_path(host: Any) -> str:
    """`blog.example.com` -> `apps/com/example/blog` (a normal host, reversed)."""
    labels = _labels(host, "host")
    return apps_path_from_reverse_domain(".".join(reversed(labels)))


def host_of(path: Any) -> str:
    """The inverse of `apps_path`: `apps/com/example/blog` -> `blog.example.com`."""
    return ".".join(reversed(reverse_domain_of(path).split(".")))

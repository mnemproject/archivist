"""Chain tapping, T1 — the records (docs/chain-tapping-plan.md §1–§3, decisions §11).

A chain is *tapped* onto independent **series** of hard disks. A series is a run of **volumes** (one disk
each, numbered in order); a **tap** is one session that copies a chain's delta onto one series; a
**release** is the audited act of deleting a channel's GCS media once two series hold it. This module is
the pure, keyless layer under all of that:

- the IDs printed on labels (`IYK-S1`, `IYK-S1-V003`, `IYK-S1-T0007`, `IYK-R0001`) and their parsers;
- the paths those records take in the custodian's inventory book, and their permalinks
  (`https://<chain>.local/<channel name>/<path>`);
- the three BOOK-LOCAL yTypes (`storage_series`, `tap`, `custody_release`) — private first, graduated by a
  YIP after one real season (D9). A volume is NOT a new type: it is an ordinary `storage` record
  (`storage_kind: harddisk`) built from existing storage 1.0.0 fields, linked to its series by the
  existing closed predicate `part:isPartOf`, so no predicate or schema change is needed for it;
- builders that enforce the vocabularies and invariants (an immutable yObj cannot be fixed later);
- the manifest codec (the sorted blob list a tap wrote onto one volume);
- `cleartext_audit` — which nodes of a book's closure are readable without the book key (§10b). It
  found folder records in the clear, which is why every volume is encrypted (D12).

Nothing here touches a chain, a bucket or a disk. Filing these records into the inventory book is T2.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Optional, Sequence
from uuid import UUID, uuid5

from .permalink import chain_host, permalink  # noqa: F401  (the rule lives in content.permalink)
from .replicate import _as_yobj, tree_closure
from .storage import build_storage
from .store import kuri_parts
from .tree import yobj_kuri

# ── vocabularies (decisions D1, D5, D10, D11) ────────────────────────────────────────────────────────

#: D11. Three-letter chain codes printed on labels; a later chain picks its own at genesis. A chain not
#: listed here is named by its shelf registration (`ops/shelf.py chain-add <code>`), passed as `chain_name`.
CHAIN_CODES = {"MUM": "mummai", "MBY": "mnembyte"}

SERIES_ROLES = ("primary", "backup")
#: D5. A different filesystem per series so the two can't share a filesystem failure and neither depends
#: on macOS: S1 ext4 (journaled, open), S2 exFAT (opens natively everywhere).
FILESYSTEMS = ("ext4", "exfat")
DEFAULT_FILESYSTEM = {1: "ext4", 2: "exfat"}
DEFAULT_ROLE = {1: "primary"}                 # every other series is a backup
#: D12. Every volume is encrypted (a lost disk must not show a private book's folder listing — folder
#: records are cleartext yObjs). One scheme per filesystem, both readable on macOS, Linux and Windows with
#: a tool: LUKS2 around ext4 (S1), a VeraCrypt volume holding exFAT (S2). The passphrase is a key like any
#: other: minted through the vault, kept on paper too, NEVER on the disk and never in a record.
ENCRYPTIONS = ("luks2", "veracrypt")
DEFAULT_ENCRYPTION = {"ext4": "luks2", "exfat": "veracrypt"}
TAP_STATUSES = ("complete", "partial", "abandoned")
#: D10. A release deletes media blobs only; the catalogue (folders + leaf records) stays online.
RELEASE_SCOPES = ("media",)
#: D4. A release needs at least this many independent series holding the channel.
MIN_RELEASE_SERIES = 2
DEFAULT_FIXITY_CADENCE_DAYS = 180             # D3
DEFAULT_MEDIA_LIFETIME = "P5Y"                # HDD, preservation-lifecycle.md

PART_OF = "part:isPartOf"
STORED_ON = "custody:storedOn"
WITHIN = "spatial:within"
REFERENCES = "rel:references"

SERIES_YTYPE = "/ytypes/storage_series/"
TAP_YTYPE = "/ytypes/tap/"
RELEASE_YTYPE = "/ytypes/custody_release/"
LOCATION_YTYPE = "/ytypes/location/"
BLOB_LOCATIONS_YTYPE = "/ytypes/blob_locations/"

_NS = UUID("7a1c0f3e-5b2d-4e8a-9c61-3d2f1e0b7a54")

# ── IDs ──────────────────────────────────────────────────────────────────────────────────────────────

_CODE = r"[A-Z]{3}"
# `(?![\s\S])` = end of string in both Python and ECMA regex. `$` would also match before a trailing
# newline (Python), and the type docs reuse these patterns, where jsonschema applies them with re.search.
_END = r"(?![\s\S])"
_SERIES_RE = re.compile(rf"^({_CODE})-S([1-9][0-9]*){_END}")
_VOLUME_RE = re.compile(rf"^({_CODE})-S([1-9][0-9]*)-V([0-9]{{3,}}){_END}")
_TAP_RE = re.compile(rf"^({_CODE})-S([1-9][0-9]*)-T([0-9]{{4,}}){_END}")
_RELEASE_RE = re.compile(rf"^({_CODE})-R([0-9]{{4,}}){_END}")
_KURI_RE = re.compile(rf"^blake3://[0-9a-f]{{64}}{_END}")


def _code(chain_code: str) -> str:
    if not re.fullmatch(_CODE, chain_code or ""):
        raise ValueError(f"chain code {chain_code!r} must be three capital letters (e.g. IYK)")
    return chain_code


def _pos(name: str, value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def series_id(chain_code: str, series_seq: int) -> str:
    return f"{_code(chain_code)}-S{_pos('series_seq', series_seq)}"


def volume_id(chain_code: str, series_seq: int, volume_seq: int) -> str:
    return f"{series_id(chain_code, series_seq)}-V{_pos('volume_seq', volume_seq):03d}"


def tap_id(chain_code: str, series_seq: int, tap_seq: int) -> str:
    return f"{series_id(chain_code, series_seq)}-T{_pos('tap_seq', tap_seq):04d}"


def release_id(chain_code: str, release_seq: int) -> str:
    return f"{_code(chain_code)}-R{_pos('release_seq', release_seq):04d}"


@dataclass(frozen=True)
class VolumeRef:
    chain_code: str
    series_seq: int
    volume_seq: int

    @property
    def series_id(self) -> str:
        return series_id(self.chain_code, self.series_seq)

    @property
    def volume_id(self) -> str:
        return volume_id(self.chain_code, self.series_seq, self.volume_seq)

    @property
    def shelf_slot(self) -> tuple[str, int]:
        """D2: one shelf per series, slot = volume number — the ID says where the disk sits."""
        return self.series_id, self.volume_seq


# Every parser accepts only the CANONICAL spelling (re-rendering the parsed parts must give the input
# back), so `IYK-S1-V0003` can never name the same disk as `IYK-S1-V003` under a different path.

def _match(rx: re.Pattern, text: Any, want: str):
    m = rx.fullmatch(text) if isinstance(text, str) else None
    if not m:
        raise ValueError(f"not a {want}: {text!r}")
    return m


def parse_series_id(sid: str) -> tuple[str, int]:
    m = _match(_SERIES_RE, sid, "series ID (e.g. IYK-S1)")
    return m.group(1), int(m.group(2))


def parse_volume_id(vid: str) -> VolumeRef:
    m = _match(_VOLUME_RE, vid, "volume ID (e.g. IYK-S1-V003)")
    ref = VolumeRef(m.group(1), int(m.group(2)), int(m.group(3)))
    if ref.volume_seq < 1 or ref.volume_id != vid:
        raise ValueError(f"not a canonical volume ID: {vid!r} (want e.g. IYK-S1-V003)")
    return ref


def parse_tap_id(tid: str) -> tuple[str, int, int]:
    m = _match(_TAP_RE, tid, "tap ID (e.g. IYK-S1-T0007)")
    parts = (m.group(1), int(m.group(2)), int(m.group(3)))
    if parts[2] < 1 or tap_id(*parts) != tid:
        raise ValueError(f"not a canonical tap ID: {tid!r} (want e.g. IYK-S1-T0007)")
    return parts


def parse_release_id(rid: str) -> tuple[str, int]:
    m = _match(_RELEASE_RE, rid, "release ID (e.g. IYK-R0001)")
    parts = (m.group(1), int(m.group(2)))
    if parts[1] < 1 or release_id(*parts) != rid:
        raise ValueError(f"not a canonical release ID: {rid!r} (want e.g. IYK-R0001)")
    return parts


# ── paths in the inventory book, and permalinks ──────────────────────────────────────────────────────
# Keyed by the human ID (not a uuid shard) so the URL on a label reads the same as the label (§2).

def series_path(sid: str) -> str:
    parse_series_id(sid)
    return f"/storage/series/{sid}.yobj"


def volume_path(vid: str) -> str:
    parse_volume_id(vid)
    return f"/storage/volumes/{vid}.yobj"


def tap_path(tid: str) -> str:
    code, s, _ = parse_tap_id(tid)
    return f"/storage/taps/{series_id(code, s)}/{tid}.yobj"


def manifest_path(tid: str, vid: str, namespace: str) -> str:
    """One manifest per (tap, volume, namespace). The namespace (an object-key prefix such as
    `<bucket>/<book uuid>/`) becomes one reversible path segment, as on the disk itself."""
    import urllib.parse  # noqa: PLC0415
    code, s, t = parse_tap_id(tid)
    v = parse_volume_id(vid)
    if v.series_id != series_id(code, s):
        raise ValueError(f"volume {vid} is not in the series of tap {tid}")
    if not isinstance(namespace, str) or not namespace.endswith("/") or namespace.startswith("/"):
        raise ValueError(f"namespace must be an object-key prefix ending in '/', got {namespace!r}")
    return (f"/storage/manifests/{v.series_id}/T{t:04d}-V{v.volume_seq:03d}/"
            f"{urllib.parse.quote(namespace, safe='')}.bin")


def release_path(rid: str) -> str:
    parse_release_id(rid)
    return f"/storage/releases/{rid}.yobj"


def shelf_path(sid: str) -> str:
    parse_series_id(sid)
    return f"/locations/shelves/{sid}.yobj"


#: A blob-locations shard: `<ab>/<cd>` (the WIDE fan-out, 65,536 per namespace — what every fold writes
#: since 2026-11-15) or the legacy one-level `<ab>` (256 per namespace; the first chain's first records). Both
#: stay readable: a lookup unions what either layout says (`shards_for`, §4.3c).
_SHARD_RE = re.compile(rf"^[0-9a-f]{{2}}(/[0-9a-f]{{2}})?{_END}")
_HASH_RE = re.compile(rf"^[0-9a-f]{{64}}{_END}")


def shard_of(blob_hash: str) -> str:
    """The wide `<ab>/<cd>` shard a blob hash is filed under — mirroring GCS's own `blake3/<ab>/<cd>/`."""
    if not isinstance(blob_hash, str) or not _HASH_RE.match(blob_hash):
        raise ValueError(f"not a blake3 hash: {blob_hash!r}")
    return f"{blob_hash[:2]}/{blob_hash[2:4]}"


def shards_for(blob_hash: str) -> tuple[str, str]:
    """Every shard that may list `blob_hash`, newest layout first: `<ab>/<cd>` then legacy `<ab>`. A reader
    takes the union of both records (a mixed book is the normal state after the fan-out change)."""
    wide = shard_of(blob_hash)
    return wide, wide[:2]


def _shard_prefix(shard: str) -> str:
    return shard.replace("/", "")


def _check_namespace(namespace: Any) -> str:
    if (not isinstance(namespace, str) or not namespace.endswith("/") or namespace.startswith("/")
            or "//" in namespace or any(seg in ("", ".", "..") for seg in namespace[:-1].split("/"))):
        raise ValueError(f"namespace must be an object-key prefix ending in '/', got {namespace!r}")
    return namespace


def locations_path(namespace: str, shard: str) -> str:
    """Where a shard of blob locations sits in the chain's TAPPING book: the blobs' own GCS path, cut
    at the shard folders — `/<bucket>/<prefix><book>/blake3/<ab>/<cd>.yobj` lists every blob under
    `…/blake3/<ab>/<cd>/` and the volumes holding it; a legacy `…/blake3/<ab>.yobj` lists all of
    `…/blake3/<ab>/` (§4.3c)."""
    _check_namespace(namespace)
    if not isinstance(shard, str) or not _SHARD_RE.match(shard):
        raise ValueError(f"shard must be `<ab>/<cd>` or legacy `<ab>` (hex), got {shard!r}")
    return f"/{namespace}blake3/{shard}.yobj"


# ── the book-local yTypes (D9: private first) ────────────────────────────────────────────────────────

def _type_doc(name: str, label: str, description: str, props: dict, required: list,
              version: str = "1.0.0") -> dict:
    return {
        "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
        "$version": version,
        "$role": "type-definition",
        "name": name, "label": label, "description": description,
        "kind": "concrete", "final": False, "singleton": False,
        "inherits_from": ["/ytypes/base/"],
        "definition": {"predicateGroups": {}},
        "schema": {"type": "object", "properties": props, "required": required},
    }


_KURI = {"type": "string", "pattern": _KURI_RE.pattern}
_DATETIME = {"type": "string", "format": "date-time"}

STORAGE_SERIES_TYPE_DOC = _type_doc(
    "storage_series", "Storage series",
    "An independent run of hard disks holding one chain (chain tapping). Each series alone can rebuild "
    "the chain's content; its volumes point here with part:isPartOf. The frontier is derived from its "
    "latest complete tap, never stored.",
    {
        "series_id": {"type": "string", "pattern": _SERIES_RE.pattern},
        "chain_code": {"type": "string", "pattern": f"^{_CODE}$"},
        "chain_genesis": {"type": "string"},
        "series_seq": {"type": "integer", "minimum": 1},
        "role": {"type": "string", "enum": list(SERIES_ROLES)},
        "scope": {"oneOf": [{"type": "string", "enum": ["all"]},
                            {"type": "array", "items": {"type": "integer", "minimum": 0}}]},
        "site": {"type": "string"},
        "filesystem": {"type": "string", "enum": list(FILESYSTEMS)},
        "encryption": {"type": "string", "enum": list(ENCRYPTIONS)},
        "fixity_cadence_days": {"type": "integer", "minimum": 1},
    },
    ["series_id", "chain_code", "chain_genesis", "series_seq", "role", "scope", "site", "filesystem",
     "encryption"],
)

TAP_TYPE_DOC = _type_doc(
    "tap", "Tap",
    "One session copying a chain's delta onto one disk series: blocks past the frontier and, per "
    "channel, every blob reachable from the new root that the series did not hold (chain tapping).",
    {
        "tap_id": {"type": "string", "pattern": _TAP_RE.pattern},
        "series_id": {"type": "string", "pattern": _SERIES_RE.pattern},
        "tap_seq": {"type": "integer", "minimum": 1},
        "host": {"type": "string"},
        "started_at": _DATETIME,
        "finished_at": _DATETIME,
        "status": {"type": "string", "enum": list(TAP_STATUSES)},
        "volumes": {"type": "array", "minItems": 1, "items": {"type": "string", "pattern": _VOLUME_RE.pattern}},
        "sealed_volumes": {"type": "array", "items": {"type": "string", "pattern": _VOLUME_RE.pattern}},
        "blocks": {"type": "object", "properties": {
            "from_height": {"type": "integer", "minimum": 0},
            "to_height": {"type": "integer", "minimum": 0},
            "to_hash": {"type": "string"},
            "files": {"type": "array", "items": {"type": "object", "required": ["name", "sha256", "bytes"],
                                                 "properties": {"name": {"type": "string"},
                                                                "sha256": {"type": "string"},
                                                                "bytes": {"type": "integer", "minimum": 0},
                                                                "volume": {"type": "string"}}}},
        }},
        "channels": {"type": "array", "items": {"type": "object", "required": ["channel", "to_root", "blobs", "bytes"],
                                                "properties": {"channel": {"type": "integer", "minimum": 0},
                                                               "from_root": {"oneOf": [_KURI, {"type": "null"}]},
                                                               "to_root": _KURI,
                                                               "blobs": {"type": "integer", "minimum": 0},
                                                               "bytes": {"type": "integer", "minimum": 0}}}},
        "manifests": {"type": "array", "items": {"type": "object",
                                                 "required": ["volume", "namespace", "kuri", "count"],
                                                 "properties": {"volume": {"type": "string"},
                                                                "namespace": {"type": "string"},
                                                                "open_kuri": _KURI,
                                                                "open_count": {"type": "integer", "minimum": 0},
                                                                "kuri": _KURI,
                                                                "count": {"type": "integer", "minimum": 0}}}},
        "fixity": {"type": "object", "properties": {
            "verified_roots": {"type": "array", "items": _KURI},
            "at": _DATETIME,
            # 1.1.0 — the post-tap file check per channel (docs/flat-commit-fee-plan.md 3b)
            "files": {"type": "array", "items": {"type": "object", "required": ["channel", "checked"],
                                                 "properties": {"channel": {"type": "integer", "minimum": 0},
                                                                "checked": {"type": "boolean"},
                                                                "complete": {"type": "boolean"},
                                                                "reason": {"type": "string"},
                                                                "records": {"type": "integer", "minimum": 0},
                                                                "files": {"type": "integer", "minimum": 0},
                                                                "chunked": {"type": "integer", "minimum": 0},
                                                                "objects": {"type": "integer", "minimum": 0},
                                                                "missing": {"type": "integer", "minimum": 0},
                                                                "problems": {"type": "integer", "minimum": 0},
                                                                "attested": {"type": "boolean"},
                                                                "first": {"type": "string"}}}},
        }},
        # 1.2.0 — a tap whose manifests were deliberately NOT filed in the tapping book (chain sleep's final
        # tap: filing them would be a write after F). Absent = the ordinary tap, whose manifests are filed.
        "manifests_filed": {"type": "boolean"},
        "manifests_note": {"type": "string", "minLength": 1},
    },
    ["tap_id", "series_id", "tap_seq", "host", "started_at", "status", "volumes", "channels"],
    version="1.2.0",
)

CUSTODY_RELEASE_TYPE_DOC = _type_doc(
    "custody_release", "Custody release",
    "The audited release of a channel's cloud media once independent disk series hold it (chain "
    "tapping). Anchoring it is the custodian's approval; deletion runs only after the anchor.",
    {
        "release_id": {"type": "string", "pattern": _RELEASE_RE.pattern},
        "channel": {"type": "integer", "minimum": 0},
        "root": _KURI,
        "release_scope": {"type": "string", "enum": list(RELEASE_SCOPES)},
        "evidence": {"type": "array", "minItems": MIN_RELEASE_SERIES,
                     "items": {"type": "object", "required": ["series", "tap", "volumes", "last_full_fixity"],
                               "properties": {"series": {"type": "string"}, "tap": {"type": "string"},
                                              "volumes": {"type": "array", "items": {"type": "string"}},
                                              "last_full_fixity": _DATETIME}}},
        "deleted_manifest": _KURI,
        "gcs_soft_delete_until": _DATETIME,
    },
    ["release_id", "channel", "root", "release_scope", "evidence", "deleted_manifest"],
)

BLOB_LOCATIONS_TYPE_DOC = _type_doc(
    "blob_locations", "Blob locations",
    "Where blobs sit on disk (chain tapping): for one shard of one GCS namespace — every object under "
    "`<namespace>blake3/<ab>/<cd>/` (or, legacy, `<namespace>blake3/<ab>/`) — each blob's hash and the disk "
    "volumes (any series) holding it. Kept in the chain's tapping book at the blobs' own GCS path, so "
    "whoever holds a kuri can find its volume.",
    {
        "namespace": {"type": "string"},
        "shard": {"type": "string", "pattern": _SHARD_RE.pattern},
        "count": {"type": "integer", "minimum": 0},
        "blobs": {"type": "object",
                  "propertyNames": {"pattern": f"^[0-9a-f]{{64}}{_END}"},
                  "additionalProperties": {"type": "array", "minItems": 1, "uniqueItems": True,
                                           "items": {"type": "string", "pattern": _VOLUME_RE.pattern}}},
    },
    ["namespace", "shard", "count", "blobs"],
)

# 1.1.0: the shard pattern widened to `<ab>/<cd>` (a MINOR change: every 1.0.0 record still validates)
BLOB_LOCATIONS_TYPE_DOC["$version"] = "1.1.0"

TYPE_DOCS = (STORAGE_SERIES_TYPE_DOC, TAP_TYPE_DOC, CUSTODY_RELEASE_TYPE_DOC, BLOB_LOCATIONS_TYPE_DOC)
_LOCAL = {d["name"]: d for d in TYPE_DOCS}


def type_loader(fallback=None):
    """A `schema.resolve_schema`/`validate_yobj` loader: these local types first, then `fallback`
    (default: the bundled global snapshot). In a real inventory book use `book_local_resolver` after
    `define_local_type`; this is the same resolution without a book (tests, dry runs)."""
    if fallback is None:
        from .schema import _load as fallback  # noqa: PLC0415

    def load(name: str) -> dict:
        from .schema import ytype_name  # noqa: PLC0415
        n = ytype_name(name)
        return _LOCAL[n] if n in _LOCAL else fallback(n)
    return load


# ── builders ─────────────────────────────────────────────────────────────────────────────────────────

def _edge(predicate: str, ytype: str, ytype_label: str, target: str) -> dict:
    leaf = target.rstrip("/").split("/")[-1]
    return {"predicate": predicate, "ytype": ytype, "ytype_label": ytype_label,
            "yobj": target, "yobj_label": leaf[:-5] if leaf.endswith(".yobj") else leaf}


def _kuri(name: str, value: Optional[str]) -> str:
    if not isinstance(value, str) or not _KURI_RE.fullmatch(value):
        raise ValueError(f"{name} must be a blake3:// kuri, got {value!r}")
    return value


def _when(name: str, value: Any) -> datetime:
    """A real ISO-8601 timestamp WITH a timezone (jsonschema does not enforce `format: date-time`
    without a FormatChecker, and T9 reads these values' age)."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError:
        dt = None
    if dt is None or dt.tzinfo is None:
        raise ValueError(f"{name} must be an ISO-8601 date-time with a timezone, got {value!r}")
    return dt


def _count(name: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _envelope(ytype: str, label: str, ident: str, description: str, graph: list) -> dict:
    return {"ytype": ytype, "ytype_label": label, "name": ident, "label": ident,
            "description": description, "uuid": str(uuid5(_NS, f"{ytype}:{ident}")), "graph": graph}


def build_series(chain_code: str, series_seq: int, *, chain_genesis: str, site: str,
                 shelf: Optional[str] = None, role: Optional[str] = None,
                 filesystem: Optional[str] = None, encryption: Optional[str] = None,
                 scope: Any = "all",
                 fixity_cadence_days: int = DEFAULT_FIXITY_CADENCE_DAYS,
                 chain_name: Optional[str] = None) -> dict:
    """A `storage_series` record. Role, filesystem and encryption default per the settled decisions:
    S1 is the primary on LUKS2 + ext4, S2 a backup on VeraCrypt + exFAT (D1, D5, D12). `scope` is "all" (every channel with a root on
    chain, D1) or a list of channel ids. `shelf` is the shelf location's path → `spatial:within`. `chain_name`
    names the chain in the description when its code is not in CHAIN_CODES (the shelf's registered name)."""
    sid = series_id(chain_code, series_seq)
    role = role or DEFAULT_ROLE.get(series_seq, "backup")
    filesystem = filesystem or DEFAULT_FILESYSTEM.get(series_seq)
    if role not in SERIES_ROLES:
        raise ValueError(f"role={role!r} not in {SERIES_ROLES}")
    if filesystem not in FILESYSTEMS:
        raise ValueError(f"filesystem={filesystem!r} not in {FILESYSTEMS} (pass one for S{series_seq})")
    encryption = encryption or DEFAULT_ENCRYPTION[filesystem]
    if encryption not in ENCRYPTIONS:
        raise ValueError(f"encryption={encryption!r} not in {ENCRYPTIONS} (D12: every volume is encrypted)")
    if scope != "all" and not (isinstance(scope, (list, tuple)) and all(
            isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in scope)):
        raise ValueError(f"scope must be 'all' or a list of channel ids, got {scope!r}")
    if not (chain_genesis or "").strip():
        raise ValueError("chain_genesis is required (a disk is matched to its chain by genesis)")
    if not (site or "").strip():
        raise ValueError("site is required (the release gate needs series at separate sites)")
    graph = [_edge(WITHIN, LOCATION_YTYPE, "Location", shelf)] if shelf else []
    y = _envelope(SERIES_YTYPE, "Storage series", sid,
                  f"Disk series {sid} ({role}) of chain {CHAIN_CODES.get(chain_code) or chain_name or chain_code}.", graph)
    y.update({"series_id": sid, "chain_code": chain_code, "chain_genesis": chain_genesis,
              "series_seq": series_seq, "role": role,
              "scope": "all" if scope == "all" else sorted(set(scope)),
              "site": site, "filesystem": filesystem, "encryption": encryption,
              "fixity_cadence_days": _pos("fixity_cadence_days", fixity_cadence_days)})
    return y


def build_volume(chain_code: str, series_seq: int, volume_seq: int, *, serial_number: str,
                 series: Optional[str] = None, shelf: Optional[str] = None,
                 filesystem: Optional[str] = None, encryption: Optional[str] = None,
                 capacity_bytes: Optional[int] = None, make: Optional[str] = None,
                 model: Optional[str] = None, connection_interface: Optional[str] = None,
                 accessioned_at: Optional[str] = None,
                 media_lifetime: str = DEFAULT_MEDIA_LIFETIME, replicates: Optional[str] = None,
                 status: str = "online", container: Optional[str] = None) -> dict:
    """A volume is an ordinary `storage` record (harddisk) — no new type. Its ID goes in the existing
    `volume_label` field; it is `part:isPartOf` its own series' record (derived from the ID; a `series`
    path, if passed, must be that one); `shelf` → `spatial:within`; `replicates` → the volume it was
    migrated from. The accession number (uuid) is `build_storage`'s own serial-keyed default, so the
    same disk gets the same accession number however it is recorded.

    `volume_label` is the record's field, not necessarily the filesystem label: exFAT labels stop at 11
    characters, which `IYK-S1-V1000` exceeds (T2 decides the on-disk label)."""
    vid = volume_id(chain_code, series_seq, volume_seq)
    own_series = series_path(series_id(chain_code, series_seq))
    if series is not None and series != own_series:
        raise ValueError(f"volume {vid} belongs to {own_series}, not {series}")
    filesystem = filesystem or DEFAULT_FILESYSTEM.get(series_seq)
    if filesystem not in FILESYSTEMS:
        raise ValueError(f"filesystem={filesystem!r} not in {FILESYSTEMS}")
    encryption = encryption or DEFAULT_ENCRYPTION[filesystem]
    if encryption not in ENCRYPTIONS:
        raise ValueError(f"encryption={encryption!r} not in {ENCRYPTIONS} (D12: every volume is encrypted)")
    if not isinstance(serial_number, str) or not serial_number.strip():
        raise ValueError("serial_number is required (it is what an audit reads off the disk)")
    if accessioned_at is not None:
        _when("accessioned_at", accessioned_at)
    return build_storage(
        "harddisk", status=status, within=shelf, replicates=replicates, part_of=own_series,
        accessioned_at=accessioned_at, media_lifetime=media_lifetime, serial_number=serial_number,
        make=make, model=model, connection_interface=connection_interface,
        capacity_bytes=capacity_bytes, volume_label=vid, filesystem=filesystem, disk_type="HDD",
        encryption=encryption,
        name=vid, label=vid,
        description=f"Volume {vid} of disk series {series_id(chain_code, series_seq)}."
        + (f" It is the encrypted container file {os.path.basename(container)} on the disk whose serial and model this "
           "record names; other things on that disk are not part of the series." if container else ""))


def build_tap(series: str, tap_seq: int, *, host: str, started_at: str, status: str,
              volumes: Sequence[str], channels: Sequence[dict], blocks: Optional[dict] = None,
              manifests: Sequence[dict] = (), sealed_volumes: Sequence[str] = (),
              finished_at: Optional[str] = None, fixity: Optional[dict] = None,
              manifests_filed: bool = True, manifests_note: Optional[str] = None) -> dict:
    """A `tap` record for series ID `series` (→ `part:isPartOf` its series record).

    `manifests_filed=False` says, in the record itself, that this tap's manifests were deliberately NOT
    filed in the tapping book (chain sleep's final tap, where filing them would be a write after F); it
    needs `manifests_note` saying where they are instead. The default writes neither field, so an ordinary
    tap's record is unchanged.

    Invariants (an immutable record can't be corrected later):
    - every volume (and sealed volume, and manifest volume) belongs to this series, is canonical, and
      is listed once; sealed ⊆ volumes; one manifest per (volume, namespace) — a namespace is the
      object-key prefix the blobs live under (the disk mirrors GCS keys, per book);
    - each channel appears once, with a kuri `to_root` and non-negative counts;
    - blocks: integer heights with `from_height ≤ to_height`;
    - timestamps are real ISO-8601 with a timezone, and `finished_at ≥ started_at`;
    - `complete` needs `finished_at`, something copied (a channel or a block range), and fixity
      covering every channel's `to_root` — the frontier only ever moves to a root that was
      re-derived from the series."""
    code, s = parse_series_id(series)
    tid = tap_id(code, s, tap_seq)
    if not isinstance(manifests_filed, bool):
        raise ValueError(f"manifests_filed must be true or false, got {manifests_filed!r}")
    if manifests_filed and manifests_note is not None:
        raise ValueError("manifests_note says why a tap's manifests were NOT filed; this tap's are filed")
    if not manifests_filed and (not isinstance(manifests_note, str) or not manifests_note.strip()):
        raise ValueError("a tap whose manifests are not filed must say where they are (manifests_note)")
    if status not in TAP_STATUSES:
        raise ValueError(f"status={status!r} not in {TAP_STATUSES}")
    if not isinstance(host, str) or not host.strip():
        raise ValueError("host is required (every tap records the machine that ran it)")
    start = _when("started_at", started_at)
    if finished_at is not None and _when("finished_at", finished_at) < start:
        raise ValueError("finished_at is before started_at")
    vols, sealed, manifests = list(volumes), list(sealed_volumes), list(manifests)  # read each once
    if not vols:
        raise ValueError("a tap writes to at least one volume")
    for v in [*vols, *sealed]:
        if parse_volume_id(v).series_id != series:
            raise ValueError(f"volume {v} is not in series {series}")
    if len(set(vols)) != len(vols) or len(set(sealed)) != len(sealed):
        raise ValueError("volumes must be listed once each, in the order written")
    if not set(sealed) <= set(vols):
        raise ValueError("a sealed volume must be one this tap wrote to")
    seen: set = set()
    chans = []
    for c in channels:
        ch = c.get("channel")
        if not isinstance(ch, int) or isinstance(ch, bool) or ch < 0 or ch in seen:
            raise ValueError(f"bad or repeated channel {ch!r}")
        seen.add(ch)
        frm = c.get("from_root")
        chans.append({"channel": ch, "from_root": None if frm is None else _kuri("from_root", frm),
                      "to_root": _kuri("to_root", c.get("to_root")),
                      "blobs": _count(f"channel {ch} blobs", c.get("blobs")),
                      "bytes": _count(f"channel {ch} bytes", c.get("bytes"))})
    if blocks is not None:
        lo = _count("blocks.from_height", blocks.get("from_height"))
        if _count("blocks.to_height", blocks.get("to_height")) < lo:
            raise ValueError("blocks need from_height <= to_height")
    mans, man_keys = [], set()
    for m in manifests:
        v, ns = m.get("volume"), m.get("namespace")
        if not isinstance(ns, str) or not ns.endswith("/") or ns.startswith("/") or ".." in ns.split("/"):
            raise ValueError(f"manifest namespace must be an object-key prefix ending in '/', got {ns!r}")
        if v not in vols or (v, ns) in man_keys:
            raise ValueError(f"manifest ({v!r}, {ns!r}) must be for one of this tap's volumes, listed once")
        man_keys.add((v, ns))
        row = {"volume": v, "namespace": ns, "kuri": _kuri("manifest kuri", m.get("kuri")),
               "count": _count(f"manifest {v} count", m.get("count"))}
        if m.get("open_kuri") is not None or m.get("open_count") is not None:
            row["open_kuri"] = _kuri("open manifest kuri", m.get("open_kuri"))
            row["open_count"] = _count(f"manifest {v} open_count", m.get("open_count"))
            if row["open_count"] > row["count"]:
                raise ValueError(f"manifest {v} {ns}: more open entries than entries")
        mans.append(row)
    verified = sorted(set((fixity or {}).get("verified_roots") or ()))
    files = _file_checks((fixity or {}).get("files"), {c["channel"] for c in chans})
    for r in verified:
        _kuri("fixity root", r)
    if fixity and fixity.get("at"):
        _when("fixity.at", fixity["at"])
    if status == "complete":
        if not finished_at:
            raise ValueError("a complete tap needs finished_at")
        if not chans and blocks is None:
            raise ValueError("a complete tap copied nothing (no channels, no blocks)")
        missing = [c["channel"] for c in chans if c["to_root"] not in set(verified)]
        if missing:
            raise ValueError(f"a complete tap needs fixity on every to_root; unverified channels {missing}")
    # the series it belongs to, and each disk it wrote to: a disk's page lists its taps from these edges
    graph = [_edge(PART_OF, SERIES_YTYPE, "Storage series", series_path(series))]
    graph += [_edge(STORED_ON, "/ytypes/storage/", "Storage", volume_path(v)) for v in vols]
    y = _envelope(TAP_YTYPE, "Tap", tid, f"Tap {tid} of disk series {series} ({status}).", graph)
    y.update({"tap_id": tid, "series_id": series, "tap_seq": tap_seq, "host": host,
              "started_at": started_at, "status": status, "volumes": vols,
              "sealed_volumes": sealed, "channels": chans, "manifests": mans})
    if finished_at:
        y["finished_at"] = finished_at
    if blocks is not None:
        y["blocks"] = dict(blocks)
    if fixity is not None:
        y["fixity"] = {"verified_roots": verified, **({"at": fixity["at"]} if fixity.get("at") else {}),
                       **({"files": files} if files else {})}
    if not manifests_filed:
        y["manifests_filed"], y["manifests_note"] = False, manifests_note
    return y


# ── a disk's own record, kept current by its taps (docs: Reading Room physical-inventory-plan.md, P6) ──────
# His word (2026-11-30): what a disk's record should say is how it filled — the first tap and every tap after it,
# each with its time and size — and which books' data is on it, by book UUID. Nothing else: the Reading Room turns
# the UUIDs into book and project names when the disk is shown or scanned.

_BOOK_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _book_of(namespace: str) -> Optional[str]:
    """The book UUID a manifest's namespace (`<bucket>/<book uuid>/`) names, or None for any other prefix."""
    last = str(namespace or "").rstrip("/").rsplit("/", 1)[-1].lower()
    return last if _BOOK_UUID.match(last) else None


def _tap_bytes(rec: dict, vid: str) -> int:
    """What a tap wrote: its channels' bytes plus the block files it put on `vid`."""
    chans = sum(int(c.get("bytes") or 0) for c in rec.get("channels") or ())
    blocks = sum(int(f.get("bytes") or 0) for f in ((rec.get("blocks") or {}).get("files") or ())
                 if f.get("volume") in (None, vid))
    return chans + blocks


def disk_state(vid: str, taps: Iterable[dict]) -> dict:
    """`{"filling": …, "books": […]}` for volume `vid`, from its COMPLETE tap records; {} before its first tap.

    - `filling`: `first_tap_at`, `last_tap_at`, `bytes` (the sum) and `taps`: one row per tap in order, `{tap, at,
      bytes}`; a tap that wrote to more than one volume says so (`shared_with`), since its channel bytes are not
      split per volume in the tap record.
    - `books`: one row per book whose blobs this disk holds, `{book, blobs, taps}`, most blobs first. Only UUIDs."""
    parse_volume_id(vid)
    rows, books = [], {}
    for rec in taps:
        if not isinstance(rec, dict) or rec.get("status") != "complete" or vid not in (rec.get("volumes") or ()):
            continue
        tid = rec.get("tap_id")
        row = {"tap": tid, "at": rec.get("finished_at") or rec.get("started_at"), "bytes": _tap_bytes(rec, vid)}
        others = [v for v in rec.get("volumes") or () if v != vid]
        if others:
            row["shared_with"] = others
        rows.append((int(rec.get("tap_seq") or 0), row))
        for m in rec.get("manifests") or ():
            book = _book_of(m.get("namespace")) if m.get("volume") == vid else None
            if not book:
                continue
            b = books.setdefault(book, {"book": book, "blobs": 0, "taps": []})
            b["blobs"] += int(m.get("count") or 0)
            if tid not in b["taps"]:
                b["taps"].append(tid)
    if not rows:
        return {}
    taps_in_order = [r for _, r in sorted(rows, key=lambda x: (x[0], x[1]["tap"]))]
    filling = {"first_tap_at": taps_in_order[0]["at"], "last_tap_at": taps_in_order[-1]["at"],
               "bytes": sum(r["bytes"] for r in taps_in_order), "taps": taps_in_order}
    for b in books.values():
        b["taps"].sort()
    return {"filling": filling, "books": sorted(books.values(), key=lambda b: (-b["blobs"], b["book"]))}


def with_disk_state(volume_record: dict, state: dict) -> dict:
    """The volume record with its `filling` and `books` replaced by `state` (and `used_bytes`, the storage type's
    own field, set to what the taps wrote). Everything the record said at registration is kept as it was."""
    out = {k: v for k, v in volume_record.items() if k not in ("filling", "books")}
    if state:
        out["filling"], out["books"] = state["filling"], state["books"]
        out["used_bytes"] = state["filling"]["bytes"]
    return out


def _file_checks(rows, channels: set) -> list:
    """The tap record's `fixity.files`: one row per tapped channel at most, each `checked` (with `complete`
    and its counts) or not (with the `reason`). Shapes are checked; an immutable record cannot be corrected."""
    out, seen = [], set()
    for r in rows or ():
        if not isinstance(r, dict):
            raise ValueError("a file-check row is an object")
        ch = r.get("channel")
        if not isinstance(ch, int) or isinstance(ch, bool) or ch not in channels or ch in seen:
            raise ValueError(f"a file check names channel {ch!r}, which this tap did not copy, or names it twice")
        seen.add(ch)
        checked = r.get("checked")
        if not isinstance(checked, bool):
            raise ValueError(f"channel {ch}: 'checked' is true or false")
        row = {"channel": ch, "checked": checked}
        if checked:
            if not isinstance(r.get("complete"), bool):
                raise ValueError(f"channel {ch}: a checked row says whether it is complete")
            row["complete"] = r["complete"]
            for k in ("records", "files", "chunked", "objects", "missing", "problems"):
                row[k] = _count(f"channel {ch} {k}", r.get(k, 0))
            if row["complete"] and (row["missing"] or row["problems"]):
                raise ValueError(f"channel {ch}: a complete check has nothing missing and no problems")
            if not row["complete"] and not (row["missing"] or row["problems"]):
                raise ValueError(f"channel {ch}: an incomplete check names what is missing or wrong")
            if isinstance(r.get("attested"), bool):
                row["attested"] = r["attested"]
        else:
            reason = r.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"channel {ch}: an unchecked row says why")
            row["reason"] = reason
        if isinstance(r.get("first"), str) and r["first"]:
            row["first"] = r["first"][:300]
        out.append(row)
    return out


def files_verified(tap_record: dict, channel: int) -> Optional[str]:
    """Why `tap_record` may NOT be cited as evidence that `channel`'s files are on its series, or None when it
    may: the post-tap file check ran for the channel and found every file (docs/flat-commit-fee-plan.md 3b).
    A tap from before the check (no `fixity.files`), a channel not checked (no key), or a check that failed
    all refuse."""
    if (tap_record or {}).get("status") != "complete":
        return f"tap {tap_record.get('tap_id')} is not complete"
    rows = [r for r in ((tap_record.get("fixity") or {}).get("files") or ()) if r.get("channel") == channel]
    if not rows:
        return f"tap {tap_record.get('tap_id')} has no file check for channel {channel}"
    r = rows[0]
    if not r.get("checked"):
        return f"tap {tap_record.get('tap_id')} did not check channel {channel}'s files: {r.get('reason')}"
    if not r.get("complete"):
        return (f"tap {tap_record.get('tap_id')} found channel {channel}'s files incomplete: "
                f"{r.get('missing', 0)} missing, {r.get('problems', 0)} problems (first: {r.get('first')})")
    return None


def build_blob_locations(namespace: str, shard: str, blobs: dict) -> dict:
    """A `blob_locations` record: `blobs` maps each blob hash under `<namespace>blake3/<shard>/` to the
    volume IDs holding it. Deterministic (sorted, no timestamps), so re-staging what did not change is a
    no-op and two machines building the same shard build the same bytes."""
    path = locations_path(namespace, shard)
    out = {}
    for h, vids in sorted(blobs.items()):
        if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) or not h.startswith(_shard_prefix(shard)):
            raise ValueError(f"{h!r} is not a blake3 hash in shard {shard}")
        vids = sorted(set(vids))
        if not vids:
            raise ValueError(f"{h} names no volume")
        for v in vids:
            parse_volume_id(v)
        out[h] = vids
    ident = path[1:-len(".yobj")]
    rec = _envelope(BLOB_LOCATIONS_YTYPE, "Blob locations", ident,
                    f"The disk volumes holding each blob under {namespace}blake3/{shard}/.", [])
    rec.update({"namespace": namespace, "shard": shard, "count": len(out), "blobs": out})
    return rec


def merge_blob_locations(a: Optional[dict], b: Optional[dict]) -> dict:
    """The union of two records of the same shard (e.g. the book's current one and a machine's newly
    staged one): every volume either names. Filing a shard merges with the book's version first, so one
    series' tap never drops another series' volumes."""
    recs = [r for r in (a, b) if r]
    if not recs:
        raise ValueError("nothing to merge")
    ns, shard = recs[0]["namespace"], recs[0]["shard"]
    if any((r["namespace"], r["shard"]) != (ns, shard) for r in recs):
        raise ValueError("records of different shards")
    blobs: dict = {}
    for r in recs:
        for h, vids in r["blobs"].items():
            blobs.setdefault(h, set()).update(vids)
    return build_blob_locations(ns, shard, blobs)


#: A filed manifest's name in the book: `T<tttt>-V<vvv>.bin`, or `….bin.yobj` — the Reading Room files an
#: uploaded file as a leaf record named `<file>.yobj` that holds the bytes by address.
_LOC_MANIFEST_RE = re.compile(rf"^T(\d{{4}})-V(\d{{3}})\.bin(\.yobj)?{_END}")


def location_manifest_path(namespace: str, tid: str, vid: str) -> str:
    """Where a tap's manifest sits in the chain's TAPPING book (§4.3c, 2026-11-16): under the blobs' own
    namespace, `/<bucket>/<prefix><book>/manifests/<series>/T<tttt>-V<vvv>.bin` — the manifest's own bytes
    (sorted 32-byte digests), the same file the tap wrote on the volume. One file per (tap, volume, book)."""
    _check_namespace(namespace)
    code, s, tseq = parse_tap_id(tid)
    v = parse_volume_id(vid)
    if v.series_id != series_id(code, s):
        raise ValueError(f"volume {vid} is not in the series of tap {tid}")
    return f"/{namespace}manifests/{v.series_id}/T{tseq:04d}-V{v.volume_seq:03d}.bin"


def manifest_holds(data: bytes, kuri: str) -> bool:
    """Whether a manifest lists `kuri`: a binary search over its sorted digests (no full decode)."""
    if not data.startswith(MANIFEST_MAGIC):
        raise ValueError("not a tap manifest (bad header)")
    h = kuri.split("://", 1)[1] if "://" in kuri else kuri
    if not _HASH_RE.match(h):
        raise ValueError(f"not a blake3 hash: {kuri!r}")
    want, off = bytes.fromhex(h), len(MANIFEST_MAGIC)
    n, rem = divmod(len(data) - off, 32)
    if rem:
        raise ValueError("truncated tap manifest (body is not a whole number of 32-byte digests)")
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        d = data[off + 32 * mid: off + 32 * mid + 32]
        if d == want:
            return True
        if d < want:
            lo = mid + 1
        else:
            hi = mid
    return False


def locate_in_manifests(list_dir: Callable[[str], Optional[Iterable[str]]],
                        read_bytes: Callable[[str], Optional[bytes]], namespace: str, kuri: str) -> list[str]:
    """The volumes whose manifests (filed in the tapping book at `location_manifest_path`) list `kuri` in
    `namespace`. `list_dir(folder)` returns the names directly under a book folder (or None), and
    `read_bytes(path)` the manifest bytes at a listed path (or None) — for a `….bin.yobj` leaf, the bytes
    it holds. A name that is not a manifest of a series is ignored; one tap's file is read once."""
    _check_namespace(namespace)
    vids: set = set()
    top = f"/{namespace}manifests/"
    for sid in sorted(list_dir(top) or ()):
        try:
            code, sseq = parse_series_id(sid)
        except ValueError:
            continue
        seen: set = set()
        for name in sorted(list_dir(f"{top}{sid}/") or ()):
            m = _LOC_MANIFEST_RE.match(name)
            if not m or m.group(1, 2) in seen:
                continue
            seen.add(m.group(1, 2))
            data = read_bytes(f"{top}{sid}/{name}")
            if data is not None and manifest_holds(data, kuri):
                vids.add(volume_id(code, sseq, int(m.group(2))))
    return sorted(vids)


def locate_blob(read: Callable[[str], Optional[dict]], namespace: str, kuri: str, *,
                list_dir: Optional[Callable[[str], Optional[Iterable[str]]]] = None,
                read_bytes: Optional[Callable[[str], Optional[bytes]]] = None) -> list[str]:
    """The volumes holding `kuri` in `namespace`, from the tapping book: the manifests filed there (every tap
    since 2026-11-16, when `list_dir` and `read_bytes` are given) united with the `blob_locations` shard records
    of earlier taps, in either shard layout (wide `<ab>/<cd>` and legacy `<ab>`). `read(path)` returns the
    record at a book path or None. [] when nothing names it."""
    h = kuri.split("://", 1)[1] if "://" in kuri else kuri
    vids: set = set()
    for shard in shards_for(h):
        rec = read(locations_path(namespace, shard))
        if rec and rec.get("namespace") == namespace and rec.get("shard") == shard:
            vids.update((rec.get("blobs") or {}).get(h) or ())
    if list_dir is not None and read_bytes is not None:
        vids.update(locate_in_manifests(list_dir, read_bytes, namespace, h))
    return sorted(vids)


def build_release(chain_code: str, release_seq: int, *, channel: int, root: str,
                  evidence: Sequence[dict], deleted_manifest: str,
                  gcs_soft_delete_until: Optional[str] = None, release_scope: str = "media",
                  tap_records: Optional[dict] = None) -> dict:
    """A `custody_release` record. The builder refuses evidence from fewer than `MIN_RELEASE_SERIES`
    distinct series (D4), from another chain's series, or two rows for one series; the full gate
    (fixity age, sites, block coverage) is evaluated in T9 before this is ever built. `release_scope`
    is media only (D10). There is no `approved_by` field: the custodian's signature on the anchor
    that files this record IS the approval (plan §9). The release `rel:references` each series."""
    rid = release_id(chain_code, release_seq)
    if release_scope not in RELEASE_SCOPES:
        raise ValueError(f"release_scope={release_scope!r} not in {RELEASE_SCOPES}")
    if not isinstance(channel, int) or isinstance(channel, bool) or channel < 0:
        raise ValueError(f"channel must be a channel id, got {channel!r}")
    _kuri("root", root)
    _kuri("deleted_manifest", deleted_manifest)
    if gcs_soft_delete_until is not None:
        _when("gcs_soft_delete_until", gcs_soft_delete_until)
    rows = []
    for e in evidence:
        code, s = parse_series_id(e.get("series"))
        if code != chain_code:
            raise ValueError(f"evidence series {e.get('series')} is not on chain {chain_code}")
        tcode, ts, _ = parse_tap_id(e.get("tap"))
        if (tcode, ts) != (code, s):
            raise ValueError(f"evidence tap {e.get('tap')} is not in series {e.get('series')}")
        vols = list(e.get("volumes") or ())
        if (not vols or len(set(vols)) != len(vols)
                or any(parse_volume_id(v).series_id != e["series"] for v in vols)):
            raise ValueError(f"evidence for {e['series']} must name its own volumes, once each")
        _when(f"evidence {e['series']} last_full_fixity", e.get("last_full_fixity"))
        if any(r["series"] == e["series"] for r in rows):
            raise ValueError(f"two evidence rows for series {e['series']}")
        if tap_records is not None:
            # 3b: a release may cite a tap only when its post-tap file check found every file of this channel
            why = files_verified(tap_records.get(e["tap"]) or {"tap_id": e["tap"]}, channel)
            if why:
                raise ValueError(f"evidence {e['series']}: {why}")
        rows.append({"series": e["series"], "tap": e["tap"], "volumes": vols,
                     "last_full_fixity": e["last_full_fixity"]})
    if len(rows) < MIN_RELEASE_SERIES:
        raise ValueError(f"a release needs evidence from at least {MIN_RELEASE_SERIES} independent series")
    graph = [_edge(REFERENCES, SERIES_YTYPE, "Storage series", series_path(r["series"])) for r in rows]
    y = _envelope(RELEASE_YTYPE, "Custody release", rid,
                  f"Release {rid}: channel {channel} media at {root[:20]}… held by "
                  f"{', '.join(r['series'] for r in rows)}.", graph)
    y.update({"release_id": rid, "channel": channel, "root": _kuri("root", root),
              "release_scope": release_scope, "evidence": rows, "deleted_manifest": deleted_manifest})
    if gcs_soft_delete_until:
        y["gcs_soft_delete_until"] = gcs_soft_delete_until
    return y


def record_kuri(yobj: dict) -> str:
    return yobj_kuri(yobj)


# ── manifests ────────────────────────────────────────────────────────────────────────────────────────

#: A manifest is self-describing so a disk can be read without mnem (the README explains it): this line,
#: then the blob digests as raw 32-byte values, sorted ascending, no duplicates.
MANIFEST_MAGIC = b"mnem-tap-manifest/1 blake3 sorted 32-byte digests\n"


def encode_manifest(kuris: Iterable[str]) -> bytes:
    digests = set()
    for k in kuris:
        schema, digest = kuri_parts(k)
        if schema != "blake3" or len(digest) != 64:
            raise ValueError(f"manifest entries must be blake3 kuris, got {k!r}")
        digests.add(bytes.fromhex(digest))
    return MANIFEST_MAGIC + b"".join(sorted(digests))


def decode_manifest(data: bytes) -> list[str]:
    if not data.startswith(MANIFEST_MAGIC):
        raise ValueError("not a tap manifest (bad header)")
    body = data[len(MANIFEST_MAGIC):]
    if len(body) % 32:
        raise ValueError("truncated tap manifest (body is not a whole number of 32-byte digests)")
    out = [body[i:i + 32] for i in range(0, len(body), 32)]
    if any(a >= b for a, b in zip(out, out[1:])):
        raise ValueError("tap manifest is not strictly sorted")
    return [f"blake3://{d.hex()}" for d in out]


# ── cleartext audit (§10b) ───────────────────────────────────────────────────────────────────────────

@dataclass
class CleartextReport:
    """What a disk holding this closure would expose, in three honest buckets. Field NAMES only, never
    values, so the report itself can be shared without leaking the book.

    - `cleartext`: parseable yObjs (folders, leaf records), per ytype with their top-level field names;
    - `text`: non-yObj bytes that decode as UTF-8 text — plaintext content (e.g. a `public=True` leaf).
      Ciphertext of any real length is practically never valid UTF-8;
    - `opaque`: everything else — sealed ciphertext OR binary plaintext (an image, a video). A sealed
      blob is a bare nonce + AES-GCM ciphertext with no marker, so the bytes alone cannot prove it is
      sealed. Read `opaque` as "not shown readable here", never as "proven sealed"; binary media from a
      public book lands here too."""
    root: str
    nodes: int = 0
    opaque_count: int = 0
    opaque_bytes: int = 0
    text_count: int = 0
    text_bytes: int = 0
    cleartext: dict = field(default_factory=dict)   # ytype -> {"count", "bytes", "fields": sorted names}

    @property
    def cleartext_count(self) -> int:
        return sum(v["count"] for v in self.cleartext.values())

    def as_dict(self) -> dict:
        return {"root": self.root, "nodes": self.nodes,
                "opaque": {"count": self.opaque_count, "bytes": self.opaque_bytes},
                "text": {"count": self.text_count, "bytes": self.text_bytes},
                "cleartext": {k: dict(v) for k, v in sorted(self.cleartext.items())}}


def _is_text(data: bytes) -> bool:
    try:
        bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        return False
    return len(data) > 0


def cleartext_audit(store: Any, root_kuri: str, *, home_book_uuid: Optional[str] = None) -> CleartextReport:
    """Classify every node a tap would copy for `root_kuri` (the structure closure plus, with
    `home_book_uuid`, the native media blobs) into cleartext yObjs, plaintext text, or opaque bytes
    (see `CleartextReport`)."""
    blobs: set = set()
    structure = tree_closure(store, root_kuri, home_book_uuid=home_book_uuid,
                             _blobs=blobs if home_book_uuid else None)
    rep = CleartextReport(root=root_kuri)
    for k in sorted(structure | blobs):
        data = store.get(k)
        rep.nodes += 1
        obj = _as_yobj(data)
        if obj is not None:
            row = rep.cleartext.setdefault(str(obj.get("ytype") or "?"), {"count": 0, "bytes": 0, "fields": []})
            row["count"] += 1
            row["bytes"] += len(data)
            row["fields"] = sorted(set(row["fields"]) | set(obj))
        elif _is_text(data):
            rep.text_count += 1
            rep.text_bytes += len(data)
        else:
            rep.opaque_count += 1
            rep.opaque_bytes += len(data)
    return rep

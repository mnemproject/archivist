"""A side: where one half of a move runs, and how to reach it (A8, docs/arann-move-build-plan.md §3.1).

A move has an OLD side (where the archive runs now) and a NEW side (where it will run). Each side names
its chain (RPC, p2p address, the raw chainspec, finalized block ranges if any), its content store (a
GCS-API endpoint and bucket), and where it runs. Two kinds:

  local    this machine's arann deployment, read from its `arann.yaml` (A1–A6). Nothing new to write.
  remote   a `side.yaml` the person (or the skill, or A7 for a GCP side it provisions) writes: a GCE
           node and a GCS bucket, or another laptop on the local network, reached through a tunnel the
           person opens. Its endpoints are therefore usually 127.0.0.1 ports.

    apiVersion: arann/v1
    kind: Side
    metadata:
      name: tenant-a-gcp
    spec:
      where: gcp                  # gcp | local-network
      chain:
        rpc: ws://127.0.0.1:19944                 # through the tunnel
        p2p: /ip4/127.0.0.1/tcp/40333/p2p/12D3KooW…   # the node to sync from (optional for a new side)
        spec: chainspec-raw.json                  # the raw chainspec, VERBATIM (relative to this file)
        ranges: gs://<artifacts-bucket>/blocks/ranges/   # optional: finalized block ranges
      store:
        endpoint: https://storage.googleapis.com  # or http://127.0.0.1:<port> through a tunnel
        bucket: <bucket>
      founding: founding.json     # a copy of the archive's founding record (public facts, no keys);
                                  # needed when the archive comes HERE (--from)

A side file names places, never credentials: one holding key material, or a field such as `token` or
`password`, is refused. Reaching a GCS bucket uses the person's own gcloud credentials at the time of the
move; reaching another laptop uses their SSH. Plain http is allowed only to this machine (a tunnel's
local end).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import yaml

from . import keyscan
from .manifest import API_VERSION, Manifest

KINDS = ("local", "remote")
WHERE = ("this-machine", "gcp", "local-network")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
_MULTIADDR = re.compile(r"^/(ip4|ip6|dns|dns4|dns6)/[^/]+/tcp/\d{1,5}(/p2p/[1-9A-HJ-NP-Za-km-z]{20,80})?$")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


class SideError(ValueError):
    """The side description is wrong; the message names the field."""


@dataclass(frozen=True)
class ChainEnd:
    rpc: str                       # http(s) or ws(s); arann's own calls use the http form (`rpc_http`)
    p2p: Optional[str]             # a multiaddr; None when the side has no node others can sync from yet
    spec: Optional[Path]           # the raw chainspec file, verbatim
    ranges: Optional[str]          # gs://…/blocks/ranges/ or a folder; None when the side has none

    @property
    def rpc_http(self) -> str:
        return self.rpc.replace("ws://", "http://", 1).replace("wss://", "https://", 1)


@dataclass(frozen=True)
class StoreEnd:
    endpoint: str                  # the GCS API base: https://storage.googleapis.com, or an emulator
    bucket: str


@dataclass(frozen=True)
class Side:
    kind: str                      # local | remote
    name: str                      # the deployment (local) or the side file's metadata.name
    where: str                     # this-machine | gcp | local-network
    chain: ChainEnd
    store: StoreEnd
    origin: str                    # what it was read from: the manifest path or the side file
    founding: Optional[Path] = None  # the archive's PUBLIC founding record (books, addresses), when known

    def identity(self) -> dict:
        """What the person agrees to about this side, and nothing a move's own steps change. This machine
        is its deployment name (its ports and folders may change as the move prepares it); a remote side is
        its name, its chainspec's CONTENT (by sha256) and its bucket."""
        if self.kind == "local":
            return {"kind": self.kind, "name": self.name, "where": self.where}
        # NOT the endpoints or folders: a tunnel reopened on another local port, or a side file moved with
        # its ranges folder, is still the same side
        return {"kind": self.kind, "name": self.name, "where": self.where,
                "chain": {"spec_sha256": _spec_identity(self.chain.spec)},
                "store": {"bucket": self.store.bucket}}

    def describe(self) -> dict:
        """Public facts only (all of a side is public), for showing the plan."""
        return {"kind": self.kind, "name": self.name, "where": self.where,
                "chain": {"rpc": self.chain.rpc, "p2p": self.chain.p2p,
                          "spec": str(self.chain.spec) if self.chain.spec else None,
                          "ranges": self.chain.ranges},
                "store": {"endpoint": self.store.endpoint, "bucket": self.store.bucket}}


def local_side(m: Manifest) -> Side:
    """This machine's deployment as a side, from its manifest. Reads nothing but the manifest."""
    from .found import bucket_for
    rpc = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")
    p2p = None
    try:
        chain_svc = m.service("chain")
        p2p_ports = [p for p in chain_svc.ports if p != _port(rpc)]
        if p2p_ports:
            p2p = f"/ip4/127.0.0.1/tcp/{p2p_ports[0]}"   # its peer id is read from the node when it runs
    except KeyError:
        pass
    store = m.exports.get("STORAGE_EMULATOR_HOST", "http://127.0.0.1:4443")
    return Side(kind="local", name=m.deployment, where="this-machine",
                chain=ChainEnd(rpc=rpc, p2p=p2p, spec=m.data / "chain" / "spec.raw.json", ranges=None),
                store=StoreEnd(endpoint=store, bucket=bucket_for(m.deployment)),
                origin=str(m.data / "arann.yaml"), founding=m.data / "founding.json")


MAX_SPEC = 256 * 1024 * 1024


def _vault_roots() -> list[Path]:
    """Both key homes, resolved the way their own modules resolve them (defaults included)."""
    from content import operator_vault, vault
    return [Path(operator_vault.vault_root()).expanduser().resolve(), Path(vault.vault_root()).expanduser().resolve()]


def read_spec(path: Path) -> bytes:
    """A chainspec file's bytes, read only once it is known not to be a key file (`read_public`)."""
    return read_public(path, what="a chainspec", limit=MAX_SPEC)


def read_public(path: Path, *, what: str, limit: int) -> bytes:
    """A PUBLIC file's bytes (a chainspec, a founding record), read only once it is known not to be a key
    file: a regular file, of a sane size, not inside a vault or a key folder, not named like a key. (A side
    file may point anywhere.)"""
    import os
    import stat as _stat
    p = Path(path).expanduser().resolve()
    if p.name in keyscan.KEY_FILE_NAMES or keyscan._KEYRING.search(p.name) or keyscan._KEYSTORE_ENTRY.match(p.name) \
            or keyscan._KEY_NAME.search(p.name):
        raise SideError(f"{p} is named like a key file, not {what}")
    if any(part in keyscan.KEY_DIR_NAMES for part in p.parts[:-1]):
        raise SideError(f"{p} is inside a key folder, not {what}")
    for root in _vault_roots():
        if p == root or root in p.parents:
            raise SideError(f"{p} is inside a vault ({root}); {what} never lives there")
    try:
        st = os.stat(p)
    except OSError as e:
        raise SideError(f"cannot read {p}: {e.strerror}") from None
    if not _stat.S_ISREG(st.st_mode):
        raise SideError(f"{p} is not a regular file")
    if st.st_size > limit:
        raise SideError(f"{p} is {st.st_size} bytes, larger than {what} can be")
    try:
        return p.read_bytes()
    except OSError as e:
        raise SideError(f"cannot read {p}: {e.strerror}") from None


def spec_sha256(path: Path) -> Optional[str]:
    """The chainspec's sha256, or None when it is not there yet (a new side before its node is made)."""
    import hashlib
    if not Path(path).exists():
        return None
    return hashlib.sha256(read_spec(path)).hexdigest()


def _spec_identity(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return spec_sha256(path)
    except SideError:
        return "unreadable"          # the preflight says why; a plan with it is never ready to run


def _port(url: str) -> Optional[int]:
    try:
        return urlparse(url).port
    except ValueError:
        return None


def _url(value: Any, where: str, schemes: tuple[str, ...]) -> str:
    if not isinstance(value, str) or not value:
        raise SideError(f"{where} is required")
    if "\n" in value or "\r" in value or "\0" in value:
        raise SideError(f"{where}: a newline or NUL cannot appear here")
    u = urlparse(value)
    if u.scheme not in schemes or not u.hostname:
        raise SideError(f"{where} must be a {' or '.join(schemes)} URL")
    if u.username or u.password:
        raise SideError(f"{where} must not carry a user name or password")
    try:
        u.port
    except ValueError:
        raise SideError(f"{where}: the port is not a valid port number") from None
    if u.query or u.fragment or u.params or ";" in u.path:
        raise SideError(f"{where} must not carry a query, fragment or ';' parameters (no tokens in URLs)")
    if u.scheme in ("http", "ws") and u.hostname not in LOOPBACK:
        raise SideError(f"{where}: plain {u.scheme} is allowed only to this machine (a tunnel's local end); "
                        f"use {u.scheme}s for {u.hostname}")
    return value


def parse_side(raw: Any, *, base: Path, origin: str) -> Side:
    if not isinstance(raw, dict):
        raise SideError("a side file must be a mapping")
    found = keyscan.scan_value(raw)
    if found:
        raise SideError("a side file names places, never credentials or keys; refusing it because of: "
                        + "; ".join(str(f) for f in found))
    if raw.get("apiVersion") != API_VERSION:
        raise SideError(f"apiVersion must be {API_VERSION!r}")
    if raw.get("kind") != "Side":
        raise SideError("kind must be 'Side'")
    meta = raw.get("metadata")
    if not isinstance(meta, dict):
        raise SideError("metadata must be a mapping with a name")
    name = meta.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise SideError("metadata.name must be lower-case letters, digits and '-', starting with a letter")
    spec = raw.get("spec")
    if not isinstance(spec, dict):
        raise SideError("spec must be a mapping")
    where = spec.get("where")
    if where not in ("gcp", "local-network"):
        raise SideError("spec.where must be gcp or local-network")

    ch = spec.get("chain")
    if not isinstance(ch, dict):
        raise SideError("spec.chain must be a mapping")
    rpc = _url(ch.get("rpc"), "spec.chain.rpc", ("ws", "wss", "http", "https"))
    p2p = ch.get("p2p")
    if p2p is not None and (not isinstance(p2p, str) or not _MULTIADDR.match(p2p)):
        raise SideError("spec.chain.p2p must be a multiaddr such as /ip4/127.0.0.1/tcp/40333/p2p/<peer id>")
    spec_path = None
    if ch.get("spec") is not None:
        if not isinstance(ch["spec"], str) or not ch["spec"]:
            raise SideError("spec.chain.spec must be a file path")
        spec_path = Path(ch["spec"]).expanduser()
        if not spec_path.is_absolute():
            spec_path = (base / spec_path).resolve()
    ranges = ch.get("ranges")
    if ranges is not None:
        if not isinstance(ranges, str) or not ranges:
            raise SideError("spec.chain.ranges must be gs://…/ or a folder")
        if ranges.startswith("gs://"):
            if not re.fullmatch(r"gs://[a-z0-9][a-z0-9._-]{1,61}[a-z0-9](/[^\s]*)?", ranges):
                raise SideError("spec.chain.ranges: not a valid gs:// location")
        else:
            rp = Path(ranges).expanduser()
            ranges = str(rp if rp.is_absolute() else (base / rp).resolve())

    st = spec.get("store")
    if not isinstance(st, dict):
        raise SideError("spec.store must be a mapping")
    endpoint = _url(st.get("endpoint"), "spec.store.endpoint", ("http", "https"))
    bucket = st.get("bucket")
    if not isinstance(bucket, str) or not _BUCKET.match(bucket):
        raise SideError("spec.store.bucket must be a bucket name (lower-case letters, digits, '.', '_', '-')")

    founding = spec.get("founding")
    if founding is not None:
        if not isinstance(founding, str) or not founding:
            raise SideError("spec.founding must be a file path (a copy of the archive's founding.json)")
        fp = Path(founding).expanduser()
        founding = fp if fp.is_absolute() else (base / fp).resolve()

    return Side(kind="remote", name=name, where=where,
                chain=ChainEnd(rpc=rpc, p2p=p2p, spec=spec_path, ranges=ranges),
                store=StoreEnd(endpoint=endpoint.rstrip("/"), bucket=bucket), origin=origin, founding=founding)


def read_founding(path: Optional[Path]) -> dict:
    """The archive's founding record: PUBLIC facts only (genesis, sudo and custodian addresses, the books'
    channels and UUIDs). Read safely, and refused if it holds anything key-shaped."""
    import json
    if path is None:
        raise SideError("the side names no founding record (spec.founding: a copy of the archive's "
                        "founding.json, which holds no keys)")
    try:
        rec = json.loads(read_public(path, what="a founding record", limit=4 * 1024 * 1024))
    except ValueError:
        raise SideError(f"{path} is not JSON") from None
    if not isinstance(rec, dict):
        raise SideError(f"{path} is not a founding record")
    found = keyscan.scan_value(rec)
    if found:
        raise SideError(f"{path} holds key material, so it is not a founding record: "
                        + "; ".join(str(f) for f in found))
    books_all = rec.get("books")
    books = books_all.get("custodian") if isinstance(books_all, dict) else None
    if not isinstance(books, dict):
        books = {}
    missing = [k for k in ("genesis", "sudo_addr", "custodian_addr") if not isinstance(rec.get(k), str) or not rec.get(k)]
    missing += [f"books.custodian.{k}" for k in ("inv_cid", "inv_book_uuid", "req_cid", "req_book_uuid")
                if books.get(k) in (None, "")]
    if missing:
        raise SideError(f"{path} is not a founding record: no {', '.join(missing)}")
    return rec


def load_side(path: Path | str) -> Side:
    path = Path(path).expanduser().resolve()
    import stat as _stat
    try:
        if not _stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > 1024 * 1024:
            raise SideError(f"{path} is not a side file (a small regular file)")
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise SideError(f"cannot read {path}: {e.strerror}") from None
    except UnicodeDecodeError:
        raise SideError(f"{path} is not UTF-8 text") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SideError(f"{path} is not valid YAML: {e}") from None
    return parse_side(raw, base=path.parent, origin=str(path))

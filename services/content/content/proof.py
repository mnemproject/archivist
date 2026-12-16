"""R4 (arch §6) — verifiable resolution: a Merkle authentication path for `path → kuri`.

A host PROVES a resolution by handing over the folder yObjs along the path (root → … → leaf's parent). A
lite client VERIFIES it with **no store and no trust**: re-hash each folder (it must equal the kuri its
parent embedded, anchored at the on-chain `root_kuri`), descend by name, and read off the leaf kuri. A
wrong or malicious prover cannot forge — changing any folder changes its hash, which breaks the parent's
reference. This is what makes a borrowed (permanent-node) index a *verifiable accelerator*, never a trusted
authority: the lite client checks the answer against the chain itself.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .navigate import NotInTree
from .store import blake3_kuri
from .tree import LIST_YTYPE


def _path_segments(path: str) -> list[str]:
    return [s for s in path.strip("/").split("/") if s]


def _child_kuri_by_name(folder_bytes: bytes, name: str):
    """The kuri of the child named `name` in a folder yObj's bytes, or None. Raises if the bytes aren't a
    folder list yObj (you can't descend into a leaf)."""
    yobj = json.loads(bytes(folder_bytes).decode("utf-8"))
    if not isinstance(yobj, dict) or yobj.get("ytype") != LIST_YTYPE:
        raise NotInTree("not a folder yObj")
    for item in yobj.get("items", []):
        if item.get("yobj_name") == name:
            return item.get("kuri")
    return None


@dataclass(frozen=True)
class ResolutionProof:
    root_kuri: str
    path: str
    folders: list           # the folder yObj BYTES along the path, root → leaf's parent (one per segment)
    leaf_kuri: str          # the resolved kuri (claimed; the verifier re-derives + checks it)


def prove_resolution(store, root_kuri: str, path: str) -> ResolutionProof:
    """Walk `path` from `root_kuri`, collecting each folder yObj's bytes — the authentication path. Raises
    `NotInTree` if the path doesn't exist."""
    folders: list = []
    cur = root_kuri
    for seg in _path_segments(path):
        folder_bytes = store.get(cur)
        folders.append(folder_bytes)
        child = _child_kuri_by_name(folder_bytes, seg)
        if child is None:
            raise NotInTree(f"no child {seg!r} under {cur}")
        cur = child
    return ResolutionProof(root_kuri=root_kuri, path=path, folders=folders, leaf_kuri=cur)


class ProofError(Exception):
    """The proof does not verify against `root_kuri` — a forged/stale/wrong-path proof."""


def verify_resolution(root_kuri: str, path: str, folders) -> str:
    """Trustless verification (no store): from the on-chain `root_kuri`, re-hash each folder (must match the
    kuri its parent embedded) and descend by name. Returns the **verified** leaf kuri, or raises
    `ProofError`. The caller still fetches the leaf by that kuri and re-hashes (content-addressing)."""
    segments = _path_segments(path)
    if len(folders) != len(segments):
        raise ProofError(f"proof has {len(folders)} folders for {len(segments)} path segments")
    expected = root_kuri
    for i, seg in enumerate(segments):
        if blake3_kuri(folders[i]) != expected:
            raise ProofError(f"folder {i} does not hash to {expected} (forged or stale proof)")
        try:
            child = _child_kuri_by_name(folders[i], seg)
        except (NotInTree, UnicodeDecodeError, json.JSONDecodeError):
            raise ProofError(f"proof folder {i} is not a valid folder yObj")
        if child is None:
            raise ProofError(f"no child {seg!r} in the proof")
        expected = child
    return expected            # the leaf (or folder) kuri, verified against the on-chain root

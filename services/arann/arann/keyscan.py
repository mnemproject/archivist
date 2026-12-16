"""Is there key material here? (A8, docs/arann-move-build-plan.md §2)

A move carries no keys: every key on the new side is rebuilt from the recovery words the person types there.
This module is the check that keeps it so. It looks at what a move writes or reads — its journal, a
`side.yaml`, a folder — and names anything that looks like a key:

  - a file or folder whose NAME says key: `join-keys.json`, `relay.token`, a `keystore/` or `secrets/`
    folder (also when it is the folder scanned), a keyring file, a node's p2p `secret_ed25519`;
  - a node keystore entry, by its file name (hex key type + hex public key);
  - a field whose NAME says secret (`mnemonic`, `phrase`, `seed`, `secret`, `private`, `password`,
    `passphrase`, `token`, `credentials`, `api key`, and the operator vault's own value names, in
    snake_case or camelCase) holding any value at all — unless the name ends in a word that says it is
    a reference (`…_name`, `…_project`, `…_source`, `…_path`, `…_ref`, `…_id`, `…_ok`), as in
    `seed_source: gs://…` or `secret_name: …`;
  - a run of 12 or more BIP-39 English words anywhere: in one string, across the items of a list, or in a
    file's text; numbers between the words (`1. word 2. word`) and hyphens do not hide them.

It never prints what it found, only where. A finding is a refusal: the caller stops and says where.
Only regular files are read (a FIFO or a device would hang the scan).
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

KEY_FILE_NAMES = frozenset({"join-keys.json", "secret_ed25519", "relay.token"})
KEY_DIR_NAMES = frozenset({"keystore", "secrets"})
_KEYRING = re.compile(r"keyring", re.I)
#: the key vault's own file names carry a deployment prefix: `<dep>-join-keys.json`, `<dep>-…-content-key.hex`
_KEY_NAME = re.compile(r"(join-keys\.json$|-key\.hex$|content-key|\.mnemonic$|\.seed$)", re.I)
#: name parts that say "this holds a secret"
SECRET_PARTS = frozenset({"mnemonic", "phrase", "seed", "secret", "private", "privatekey", "password", "passphrase",
                          "token", "credential", "credentials", "apikey", "words"})
#: whole names that say it (the operator vault's own list of value-bearing keys, and a few more)
SECRET_NAMES = frozenset({"sr25519_mnemonic", "enc_private_hex", "private_key", "relay_token", "seed_value",
                          "api_key", "secret_key", "access_key"})
#: a last name part that says "this names or points at a secret; it is not one"
REFERENCE_PARTS = frozenset({"name", "names", "project", "source", "path", "ref", "refs", "id", "ids", "ok",
                             "checked", "count", "at", "url", "file", "location"})
RUN = 12                      # the shortest BIP-39 phrase
MAX_FILE = 4 * 1024 * 1024    # a file larger than this is content (sealed bytes), not a key file
#: a node keystore entry's file name: hex(4-byte key type) + hex(32-byte public key)
_KEYSTORE_ENTRY = re.compile(r"^[0-9a-f]{8}[0-9a-f]{64}$")


@dataclass(frozen=True)
class Finding:
    where: str      # a path, or a dotted field path inside a value
    why: str        # what kind of key material, never the value

    def __str__(self) -> str:
        return f"{self.where}: {self.why}"


@lru_cache(maxsize=1)
def _wordlist() -> frozenset:
    from mnemonic import Mnemonic
    return frozenset(Mnemonic("english").wordlist)


def _name_parts(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    return [p for p in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if p]


def secret_name(name: Any) -> bool:
    """True if a field called `name` would hold a secret value."""
    low = str(name).lower()
    if low in SECRET_NAMES:
        return True
    parts = _name_parts(str(name))
    if not parts or parts[-1] in REFERENCE_PARTS:
        return False
    singular = [p[:-1] if p.endswith("s") and len(p) > 3 else p for p in parts]    # secrets, tokens, passwords
    joined = "".join(parts)
    return (any(p in SECRET_PARTS for p in parts + singular) or joined in SECRET_PARTS
            or joined.rstrip("s") in SECRET_PARTS or "apikey" in joined)


PHRASE_LENGTHS = (12, 15, 18, 21, 24)


@lru_cache(maxsize=1)
def _checker():
    from mnemonic import Mnemonic
    return Mnemonic("english")


def _runs(text: str) -> list[list[str]]:
    """Runs of consecutive BIP-39 words in `text`. Numbers between them (a numbered list) are skipped
    rather than counted as a break; hyphens and underscores separate words."""
    words = _wordlist()
    runs: list[list[str]] = []
    cur: list[str] = []
    for tok in re.split(r"[\s,;:\"'\[\]{}()\-–—_/|]+", text):
        if not tok or re.fullmatch(r"\d+[.)]?", tok):
            continue
        tok = tok.strip(".").lower()
        if tok in words:
            cur.append(tok)
        else:
            if len(cur) >= RUN:
                runs.append(cur)
            cur = []
    if len(cur) >= RUN:
        runs.append(cur)
    return runs


def has_phrase(text: str, run: int = RUN) -> bool:
    """True if `text` holds a real BIP-39 phrase: 12, 15, 18, 21 or 24 consecutive English-list words whose
    checksum holds (case-insensitive). The checksum is what tells a phrase from a list of ordinary words
    that happen to be on the list (12 book names): a random such list passes it once in 16 tries at most."""
    m = _checker()
    for r in _runs(text):
        for n in PHRASE_LENGTHS:
            if n < run:
                continue
            for i in range(0, len(r) - n + 1):
                if m.check(" ".join(r[i:i + n])):
                    return True
    return False


def _present(v: Any) -> bool:
    if v is None or isinstance(v, bool):
        return False
    if isinstance(v, (str, list, tuple, dict)):
        return len(v) > 0 and (not isinstance(v, str) or bool(v.strip()))
    return True                                     # a number (an unquoted YAML seed is an int)


def scan_value(value: Any, where: str = "") -> list[Finding]:
    """Key material inside a decoded JSON/YAML value (a journal, a side file)."""
    out: list[Finding] = []

    def walk(v: Any, path: str) -> None:
        if isinstance(v, dict):
            for k, sub in v.items():
                here = f"{path}.{k}" if path else str(k)
                if secret_name(k) and _present(sub):
                    out.append(Finding(here, f"a field named {k!r} holds a value"))
                    continue
                walk(sub, here)
        elif isinstance(v, (list, tuple)):
            strings = [s for s in v if isinstance(s, str)]
            if len(strings) >= RUN and has_phrase(" ".join(strings)):
                out.append(Finding(path or "(value)", "a list of 12 or more recovery-phrase words"))
                return
            for i, sub in enumerate(v):
                walk(sub, f"{path}[{i}]")
        elif isinstance(v, str) and has_phrase(v):
            out.append(Finding(path or "(value)", "a run of 12 or more recovery-phrase words"))

    walk(value, where)
    return out


def scan_file(path: Path) -> list[Finding]:
    path = Path(path)
    name = path.name
    if name in KEY_FILE_NAMES:
        return [Finding(str(path), "a key file by name")]
    if _KEYRING.search(name):
        return [Finding(str(path), "a keyring file by name")]
    if _KEY_NAME.search(name):
        return [Finding(str(path), "a key file by name")]
    if _KEYSTORE_ENTRY.match(name):
        return [Finding(str(path), "a node keystore entry by name")]
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE:
            return []
        raw = path.read_bytes()
    except OSError:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []
    found: list[Finding] = []
    if path.suffix == ".json":
        try:
            found = scan_value(json.loads(text), str(path))
        except ValueError:
            pass
    elif path.suffix in (".yaml", ".yml"):
        try:
            import yaml
            found = scan_value(yaml.safe_load(text), str(path))
        except Exception:  # noqa: BLE001 — not YAML after all: the text check below still runs
            pass
    if not found and has_phrase(text):
        found = [Finding(str(path), "a run of 12 or more recovery-phrase words")]
    return found


def scan_tree(root: Path, *, skip: Iterable[Path] = ()) -> list[Finding]:
    """Every finding under `root` (a folder or one file). `skip` names subtrees not to enter, such as a
    content store, whose objects are sealed bytes."""
    root = Path(root)
    skipped = {Path(s).resolve() for s in skip}
    if not root.is_dir():
        return scan_file(root)
    if root.name in KEY_DIR_NAMES:
        return [Finding(str(root), "a key folder by name")]
    out: list[Finding] = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            p = here / d
            if p.resolve() in skipped or p.is_symlink():
                continue
            if d in KEY_DIR_NAMES:
                out.append(Finding(str(p), "a key folder by name"))
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            p = here / f
            if not p.is_symlink():
                out.extend(scan_file(p))
    return out

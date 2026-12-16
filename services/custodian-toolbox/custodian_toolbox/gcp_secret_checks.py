"""The ONE pre-send check for anything that goes into Google Secret Manager (design actants-and-invites §9, Q22).

Two callers send secrets to GCP, and both run THIS code, not a copy of it:

  arann       `arann/gcpkeys.py`: the capability key and one validator node's keystore seeds;
  the toolbox `tools/service_keys.py`: a deployed service's own key (the third kind, Q22).

What may go is closed: those three kinds and nothing else. Never a recovery phrase (any BIP-39 length), never a
person's key, a sudo key, a mnemonic or the book keyring. The payload checks below refuse every shape those take
that can be told from the bytes (a phrase, a JSON keyring, a derivation path); the rest is held by construction
(no caller reads them for upload).

REFUSED, BEFORE ANYTHING IS SENT (a refusal after the upload would only annotate the leak):
  - when anyone could read every secret in the project: secretAccessor or secretmanager.admin for anyone, Owner for
    a service account, or any custom role, on the project OR inherited from a folder or the organisation
    (`get-ancestors-iam-policy`). A policy that cannot be read, or reads empty, refuses too;
  - when the secret's own policy names anyone the plan does not, under any role, or a planned reader under any role
    but secretAccessor.

Every function here only READS (through the injected `run`); none sends a value.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Callable, Iterable

Run = Callable[[list], "tuple[int, str]"]

#: on the project or above it, each of these reads every secret in the project
SECRET_WIDE = ("roles/secretmanager.secretAccessor", "roles/secretmanager.admin")
ACCESSOR = "roles/secretmanager.secretAccessor"

#: the three kinds that may ever go to GCP; nothing else has a check, so nothing else can be sent
CAPABILITY_KEY = "capability-key"
NODE_KEYSTORE = "node-keystore"
SERVICE_KEY = "service-key"
KINDS = (CAPABILITY_KEY, NODE_KEYSTORE, SERVICE_KEY)

_KEY_HEX = re.compile(rb"[0-9a-f]{64}")
_SEED = re.compile(r'"0x[0-9a-f]{64}"')
#: a service's own key: one raw 32-byte seed as 0x + 64 lowercase hex. Never a phrase, a URI (`//sudo`), or JSON
_SERVICE_KEY = re.compile(rb"0x[0-9a-f]{64}")


class SecretCheckError(RuntimeError):
    """A value cannot go to GCP as asked; nothing was sent. The message says why."""


def fingerprint(payload: bytes) -> str:
    """What may be shown of a secret: 8 hex of its sha256, enough to tell two versions apart."""
    return hashlib.sha256(payload).hexdigest()[:8]


def refuse_phrase(payload: bytes) -> None:
    """A valid recovery phrase (any BIP-39 length) never goes, whatever kind it was offered as."""
    try:
        from mnemonic import Mnemonic  # noqa: PLC0415 — optional; without it, the shape checks still refuse words
    except ImportError:
        Mnemonic = None  # type: ignore[assignment]
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return
    if Mnemonic is not None and Mnemonic("english").check(" ".join(text.split())):
        raise SecretCheckError("that is a recovery phrase; words never go to GCP. Nothing was sent")


def check_payload(kind: str, payload: bytes) -> None:
    """The payload is the shape of its kind, and never a phrase. An unknown kind is refused: only the three may go."""
    if kind not in KINDS:
        raise SecretCheckError(f"{kind!r} is not a kind of secret that may go to GCP (only {', '.join(KINDS)}); "
                               f"nothing was sent")
    if not payload:
        raise SecretCheckError("nothing to send")
    refuse_phrase(payload)
    if kind == CAPABILITY_KEY:
        if not _KEY_HEX.fullmatch(payload.strip()):
            raise SecretCheckError("the capability-key secret takes exactly 64 hex characters; nothing was sent")
        return
    if kind == SERVICE_KEY:
        if not _SERVICE_KEY.fullmatch(payload):
            raise SecretCheckError("a service key is one raw key (0x and 64 hex), never a phrase, a derivation "
                                   "path, a keyring or a keystore; nothing was sent")
        return
    try:
        doc = json.loads(payload)
    except ValueError:
        raise SecretCheckError("the keystore secret takes one node's keystore JSON; nothing was sent") from None
    ks = doc.get("keystore") if isinstance(doc, dict) else None
    if (not isinstance(ks, dict) or set(doc) != {"node", "validator", "keystore"} or len(ks) != 2
            or sorted(k[:8] for k in ks) != sorted([b"aura".hex(), b"gran".hex()])
            or not all(isinstance(v, str) and _SEED.fullmatch(v) for v in ks.values())):
        raise SecretCheckError("the keystore secret takes exactly one node's Aura and GRANDPA seeds; nothing was sent")


def read_json(run: Run, argv: list, what: str):
    rc, out = run(argv)
    if rc != 0:
        raise SecretCheckError(f"cannot read {what}, so nothing was sent: "
                               f"{(out.strip().splitlines() or ['exit ' + str(rc)])[-1]}")
    if not out.strip():
        raise SecretCheckError(f"{what} read empty; a real one never is, so nothing was sent")
    try:
        return json.loads(out)
    except ValueError:
        raise SecretCheckError(f"{what} is not JSON; nothing was sent") from None


def read_policy(run: Run, argv: list, what: str) -> dict:
    pol = read_json(run, argv, f"{what}'s IAM policy")
    if not isinstance(pol, dict) or "etag" not in pol:
        raise SecretCheckError(f"{what}'s IAM policy is not a policy (no etag); nothing was sent")
    return pol


def wide_readers(policies: list) -> list[str]:
    """`member (role, on where)` for every grant that reads every secret in the project."""
    out = []
    for where, pol in policies:
        for b in pol.get("bindings") or []:
            role = str(b.get("role", ""))
            custom = role.startswith(("projects/", "organizations/"))
            for m in b.get("members") or []:
                if role in SECRET_WIDE or custom or (role == "roles/owner" and m.startswith("serviceAccount:")):
                    out.append(f"{m} ({role}, on {where})")
    return sorted(set(out))


def refuse_project_wide_readers(run: Run, project: str) -> None:
    """Refused when anyone could read every secret in `project` (on it, or inherited from above it)."""
    ancestors = read_json(run, ["gcloud", "projects", "get-ancestors-iam-policy", project, "--format=json"],
                          f"the IAM policies of {project} and its folders and organisation")
    if not isinstance(ancestors, list) or not any(a.get("type") == "project" and a.get("id") == project
                                                  and "etag" in (a.get("policy") or {})
                                                  for a in ancestors if isinstance(a, dict)):
        raise SecretCheckError(f"the inherited IAM policies of {project} did not include the project's own; "
                               f"nothing was sent")
    policies = [(f"{a.get('type')} {a.get('id')}", a.get("policy") or {}) for a in ancestors if isinstance(a, dict)]
    wide = wide_readers(policies)
    if wide:
        raise SecretCheckError(f"these could read every secret in {project}: {'; '.join(wide)}. Remove those grants "
                               f"(a custom role: check it holds no secretmanager permission, then remove it). "
                               f"Nothing was sent")


def refuse_foreign_readers(run: Run, project: str, secret: str, planned: Iterable[str]) -> None:
    """Refused when the secret's own policy lets in anyone the plan does not, or a planned reader by any other role."""
    pol = read_policy(run, ["gcloud", "secrets", "get-iam-policy", secret, "--project", project, "--format=json"],
                      f"secret {secret}")
    planned = set(planned)
    foreign = sorted(f"{m} ({b.get('role')})" for b in pol.get("bindings") or [] for m in b.get("members") or []
                     if m not in planned or b.get("role") != ACCESSOR)
    if foreign:
        raise SecretCheckError(f"secret {secret} already lets {', '.join(foreign)} in, which the plan does not; "
                               f"nothing was sent")


def presend(run: Run, *, kind: str, payload: bytes, project: str, secret: str, planned: Iterable[str]) -> None:
    """Every refusal above, in order: the payload's shape, the project's wide readers, the secret's own readers.
    The one check both callers run before a value is sent; it sends nothing."""
    check_payload(kind, payload)
    refuse_project_wide_readers(run, project)
    refuse_foreign_readers(run, project, secret, planned)

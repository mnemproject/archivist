"""The local signer: a throwaway RSA key in Google service-account form.

The storage client needs a private key to mint V4 signed URLs. On GCP that is the runtime service
account. Against the local object store (which does not check signatures) arann makes one key per
deployment and points `GOOGLE_APPLICATION_CREDENTIALS` at it. The key is not registered anywhere and can
authenticate to nothing; the file says so in `arann_note`. It is written owner-only (0600) and is never
copied into a manifest, a log, or the repo.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

NOTE = ("arann local signer: a throwaway key for signing URLs to the local object-store emulator. "
        "It is registered nowhere and grants no access to anything.")


def ensure(path: Path, *, project: str) -> bool:
    """Create the key file if it is missing (atomically: a full temp file, then a create-only link), and keep it 0600.
    Returns True when a new key was made."""
    if path.is_file():
        os.chmod(path, 0o600)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    body = {
        "type": "service_account",
        "project_id": project,
        "private_key_id": os.urandom(20).hex(),
        "private_key": pem,
        "client_email": f"arann-local-signer@{project}.iam.gserviceaccount.com",
        "client_id": "0",
        "token_uri": "http://127.0.0.1:1/token",   # unreachable on purpose: this key is never exchanged
        "arann_note": NOTE,
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(body, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)          # create-only: a concurrent `up` that got there first wins
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)

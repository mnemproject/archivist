"""Sealed secret delivery, operator → custodian, over the PUBLIC request book.

An app's secrets (an OAuth client secret, a third-party API key) are custodian-held CONFIG — never app data,
never in a databook, never plaintext on a public surface. But the operator (who has the secret) is not the
custodian (who runs the infra + holds it). This module is the transport: the operator SEALS the secret to the
custodian's X25519 `enc_key` and files it as a `store_secret` request; the request book only ever carries the
CIPHERTEXT, so a public governance surface never sees the secret. The custodian's request loop UNSEALS it with
their enc-private and stores it via `content.secrets` (→ Secret Manager), wiring it into the app's config
(`app_runtime.secrets_ref` / the deployed service's injected env).

It is the `content.capdelivery` sealed-delivery pattern, REVERSED (operator→custodian instead of
custodian→requester), over `content.keywrap` (a sealed box: anonymous sender, recipient-only-open). The seal
CONTEXT binds the ciphertext to (app book, config key) so a sealed secret cannot be lifted to a different app
or config slot (the same discipline as `secrets._context` binding to a service)."""
from __future__ import annotations

import base64

from .keywrap import seal_key_to, unwrap_key_scheme


def secret_context(app_book_uuid: str, config_key: str) -> bytes:
    """The seal context — binds the ciphertext to THIS app + THIS config slot. Unsealing with a different
    (app, config_key) fails, so a captured sealed blob cannot be replayed into another app's config."""
    if not app_book_uuid or not config_key:
        raise ValueError("secret_context needs both app_book_uuid and config_key (the binding)")
    return f"mnem-store-secret:{app_book_uuid}:{config_key}".encode("utf-8")


def seal_secret(secret_value, custodian_enc_public: bytes, *, app_book_uuid: str, config_key: str) -> str:
    """OPERATOR side: seal `secret_value` (str or bytes) to the CUSTODIAN's X25519 `enc_key` (from the
    custodian's principal), bound to (app_book_uuid, config_key). Returns base64 ciphertext safe to put in a
    PUBLIC request's params — only the custodian can open it. The plaintext never leaves the operator's
    process except sealed. This is the v1 seal to a raw X25519 key [transition]: given the custodian's principal
    record, use `seal_secret_for`, which seals v2 to a PQ-native custodian and never v1."""
    if not secret_value:
        raise ValueError("nothing to seal (empty secret)")
    raw = secret_value.encode("utf-8") if isinstance(secret_value, str) else bytes(secret_value)
    sealed = seal_key_to(raw, custodian_enc_public, context=secret_context(app_book_uuid, config_key))
    return base64.b64encode(sealed).decode("ascii")


def seal_secret_for(secret_value, custodian: dict, *, app_book_uuid: str, config_key: str,
                    hybrid: bool = True) -> dict:
    """OPERATOR side, post-quantum (build plan N3b): seal `secret_value` to the CUSTODIAN's verified principal
    RECORD (`enc_key`, `enc_keys[]`), bound to (app_book_uuid, config_key). v2 (X25519 + ML-KEM-1024) to the
    custodian's PQ-seed hybrid key, NEVER v1 when the custodian carries a PQ-seed entry (`KeyDeliveryError`), else
    by the tier rule (`content.recipient_seal`). Returns `{"sealed": base64[, "scheme": ...]}`: put both in the
    request's params, and the custodian opens with `unseal_secret(..., scheme=params.get("scheme"))`. `scheme` is
    present only for a v2 seal."""
    from .recipient_seal import seal_to
    if not secret_value:
        raise ValueError("nothing to seal (empty secret)")
    if not isinstance(custodian, dict):
        raise ValueError("custodian must be the custodian's principal record (enc_key, enc_keys[])")
    raw = secret_value.encode("utf-8") if isinstance(secret_value, str) else bytes(secret_value)
    sealed, scheme = seal_to(raw, custodian, context=secret_context(app_book_uuid, config_key), hybrid=hybrid,
                             what=f"the secret {config_key!r} for app {app_book_uuid}")
    out = {"sealed": base64.b64encode(sealed).decode("ascii")}
    if scheme is not None:
        out["scheme"] = scheme
    return out


def unseal_secret(sealed_b64: str, custodian_enc_private: bytes, *, app_book_uuid: str,
                  config_key: str, scheme: "str | None" = None) -> bytes:
    """CUSTODIAN side: unseal the base64 ciphertext with the custodian's X25519 enc-PRIVATE, checking the
    same (app_book_uuid, config_key) binding. Returns the secret bytes. Raises (keywrap.KeyUnwrapError) on a
    wrong key OR a wrong binding — so a blob sealed for a different app/config cannot be opened here."""
    sealed = base64.b64decode(sealed_b64)
    return unwrap_key_scheme(sealed, custodian_enc_private, scheme=scheme,
                             context=secret_context(app_book_uuid, config_key))

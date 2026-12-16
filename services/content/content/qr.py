"""Content QR (S2) — render the CANONICAL portable identity as a QR so a scan resolves to the content.

A NEW QR encodes the chain permalink `https://<chain>.local/<channel>/<path>` (2026-11-26, all chains; see
`content.permalink`) when the caller names the chain and channel. Without them it falls back to the older
network-portable identity `mnem://<chain>/<book>/objects/<path|kuri>`. QRs already printed keep whatever they
encode; both forms stay accepted. Never a host (`localhost`/LAN/GCS) and never a bare kuri-as-URL: we refuse
to QR anything that isn't one of these, so a host/backend URL can't be baked in by accident.

`qr_url` (the payload) is pure and always testable; PNG rendering is delegated to the `qrcode`
library (lazy import, so the dep is only needed when you actually render an image).
"""
from __future__ import annotations

import io
from typing import Any, Optional

from .permalink import is_permalink, permalink


def qr_url(server: Any, book_uuid: str, path: str, *, chain_id: Optional[str] = None,
           chain_name: Optional[str] = None, channel: "str | int | None" = None) -> str:
    """The payload a content QR encodes. With `chain_name` + `channel`: the chain permalink
    `https://<chain>.local/<channel>/<path>`. Otherwise the older chain-qualified identity
    `mnem://<chain-id>/<bookUUID>/objects/<path>` (chain-id = the genesis hash, then required)."""
    if chain_name and channel not in (None, ""):
        return permalink(chain_name, channel, path)
    if not chain_id:
        raise ValueError("a content QR needs chain_name + channel (for the .local permalink) or chain_id")
    return server.identity(book_uuid, path, chain_id=chain_id)


def render_qr_png(url: str, *, server: Any = None) -> bytes:
    """Render `url` as a QR PNG. If `server` is given, refuse to encode anything that isn't one of its
    serving identities (so a QR never bakes in a kuri/backend URL). Needs `qrcode` (+ Pillow)."""
    if server is not None:
        # validate it's a link we serve: the chain permalink, the older mnem:// identity, or the local http form
        if not is_permalink(url):
            (server.parse_identity if url.startswith("mnem://") else server.parse_permalink)(url)
    try:
        import qrcode  # noqa: PLC0415 (lazy: only needed to render an image)
    except ModuleNotFoundError as exc:
        raise RuntimeError("QR rendering needs the 'qrcode' package (pip install 'qrcode[pil]')") from exc
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return buf.getvalue()


def content_qr_png(server: Any, book_uuid: str, path: str, *, chain_id: Optional[str] = None,
                   chain_name: Optional[str] = None, channel: "str | int | None" = None) -> bytes:
    """A content QR for a book path: permalink (or the older identity) → validated → PNG."""
    return render_qr_png(qr_url(server, book_uuid, path, chain_id=chain_id, chain_name=chain_name,
                                channel=channel), server=server)

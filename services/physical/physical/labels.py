"""Physical-object QR labels (S3): a printable label for a physical asset (harddisk / machine /
hardware_wallet / storage) — a QR of the asset's STABLE inventory permalink + a human-readable
caption of its CURRENT state.

Scan the QR → the local media server resolves it to the asset's live yObj (status / location /
custody / which kuris it holds). The label is printed ONCE (the permalink is keyed by the stable
assetUUID), but the state it shows is always current — the caption + the resolved yObj reflect the
latest version. The QR encodes the UUID permalink, never the serial; the serial read off the disk is
what you reconcile against the yObj at audit. (Resolution is auth-gated at the serving layer.)
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, Optional

# Fields surfaced on the printed label, in order (best-effort — absent fields are skipped).
CAPTION_FIELDS = ("ytype", "name", "label", "status", "make", "model", "serial_number", "location")


@dataclass(frozen=True)
class AssetLabel:
    asset_uuid: str
    permalink: str            # the QR payload (stable UUID permalink)
    caption: dict[str, Any]   # human-readable summary from the asset's current yObj


def asset_label(inventory: Any, asset_uuid: str) -> AssetLabel:
    """Build a label from the asset's CURRENT yObj in the inventory (its live state)."""
    yobj = inventory.get_asset(asset_uuid)  # raises KeyError if unknown
    caption = {f: yobj[f] for f in CAPTION_FIELDS if f in yobj}
    return AssetLabel(asset_uuid=asset_uuid,
                      permalink=inventory.permalink(asset_uuid),
                      caption=caption)


def render_qr_png(url: str) -> bytes:
    """Render a QR PNG for the (permalink) url. Needs `qrcode` (+ Pillow)."""
    try:
        import qrcode  # noqa: PLC0415 (lazy: only needed to render an image)
    except ModuleNotFoundError as exc:
        raise RuntimeError("QR rendering needs the 'qrcode' package (pip install 'qrcode[pil]')") from exc
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return buf.getvalue()


def asset_label_png(inventory: Any, asset_uuid: str) -> bytes:
    """The QR PNG for an asset's label (encodes its stable inventory permalink)."""
    return render_qr_png(asset_label(inventory, asset_uuid).permalink)


# ── tap volume labels (docs/chain-tapping-plan.md §7) ────────────────────────────────────────────────
# Two printed pieces per disk: a FACE (the volume ID large, one line of context, the QR of the volume's
# permalink) and a SPINE (the ID only, for reading along a shelf). One colour per series role, so a
# misplaced disk shows at a glance. Plain SVG drawn from the QR matrix: prints from any browser.

ROLE_COLOURS = {"primary": "#1f5fbf", "backup": "#c77d00"}   # S1 blue, S2 amber (plan §7)


def _qr_path(url: str, *, x: float, y: float, size: float) -> str:
    try:
        import qrcode  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        raise RuntimeError("QR rendering needs the 'qrcode' package (pip install 'qrcode[pil]')") from exc
    qr = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(url)
    qr.make(fit=True)
    m = qr.get_matrix()
    cell = size / len(m)
    d = "".join(f"M{x + c * cell:.3f},{y + r * cell:.3f}h{cell:.3f}v{cell:.3f}h-{cell:.3f}z"
                for r, row in enumerate(m) for c, on in enumerate(row) if on)
    return f'<path d="{d}" fill="#000"/>'


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def volume_face_svg(*, volume_id: str, chain_name: str, role: str, registered: str,
                    capacity_bytes: Optional[int], permalink: str) -> str:
    """The face label, 90 × 50 mm: the ID in large type, `chain · role · date · size`, the QR."""
    colour = ROLE_COLOURS[role]
    size = f" · {capacity_bytes / 1e12:.0f} TB" if capacity_bytes else ""
    line = f"{chain_name} · {role} · {registered[:10]}{size}"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="90mm" height="50mm" viewBox="0 0 90 50">'
            f'<rect width="90" height="50" fill="#fff"/>'
            f'<rect width="90" height="4" fill="{colour}"/>'
            f'<text x="4" y="19" font-family="Helvetica, Arial, sans-serif" font-size="9.5" '
            f'font-weight="700" fill="#000">{_esc(volume_id)}</text>'
            f'<text x="4" y="27" font-family="Helvetica, Arial, sans-serif" font-size="3.4" '
            f'fill="#222">{_esc(line)}</text>'
            f'<text x="4" y="46" font-family="Menlo, monospace" font-size="1.9" fill="#444">{_esc(permalink)}</text>'
            f'{_qr_path(permalink, x=62, y=12, size=24)}'
            f'<rect x="0" y="0" width="90" height="50" fill="none" stroke="#999" stroke-width="0.2"/>'
            f'</svg>')


def volume_spine_svg(*, volume_id: str, role: str) -> str:
    """The spine label, 60 × 10 mm: the ID only, on the role colour."""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="60mm" height="10mm" viewBox="0 0 60 10">'
            f'<rect width="60" height="10" fill="{ROLE_COLOURS[role]}"/>'
            f'<text x="30" y="7" text-anchor="middle" font-family="Helvetica, Arial, sans-serif" '
            f'font-size="6" font-weight="700" fill="#fff">{_esc(volume_id)}</text></svg>')

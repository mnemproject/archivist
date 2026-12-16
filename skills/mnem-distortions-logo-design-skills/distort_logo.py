"""mnem distortions — logo lab.

Cut a WORDMARK out of DISTORTED photographs. The mark is the word set in a heavy
face; each letter is a WINDOW into a source photo run through a "distortion field".
Optionally a chosen set of letters is filled instead with ONE flat ACCENT color
computed to STAND OUT from that photo (complement of its dominant hue, pushed away
from the image's mean brightness).

You bring photos (one is enough), give it a word, and it renders a candidate banner
for every (image x distortion) pairing PLUS a single contact sheet of the whole run,
so a round can be shown and critiqued in one glance. Every distortion field is tunable
from the command line, so each feedback round dials the look in. This is the generalized
form of the arann brand lab: arann was `--word arann --accent 3,4` (both n's shared the
standout color). Any word / any accent-letter set / any tuning works.

Usage
-----
    # round 1: try the defaults across every uploaded image
    python distort_logo.py --word arann --src ./uploads --accent 3,4 --round 1 \
        --tagline "mnem custodian devOps"

    # round N: react to feedback — narrow the field, push the wave harder, pick the image
    python distort_logo.py --word arann --src ./uploads --accent 3,4 --round 2 \
        --images IMG_5063.JPG --fields wave --amp 42 --period 90 --darken 0.30

    # square app icon cropped from the chosen winner
    python distort_logo.py --icon generated/r02-arann-img_5063-wave.jpg

Distortion fields (all tunable)
-------------------------------
    sort   pixel-sort bright runs down each column   --sort-thresh (0-255)
    wave   sinusoidal horizontal displacement        --amp  --period
    shift  RGB channel offset (chromatic aberration)  --shift-dx
    pop    contrast + posterize + saturation          (fixed)
    global background darkness / blur                 --darken  --blur

Requires: pillow, numpy. Fonts are macOS system paths — override with --font / --tagline-font.
"""
import argparse
import colorsys
import math
import os

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

W, H = 1680, 640
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
DEFAULT_FONT = "/System/Library/Fonts/Supplemental/Arial Black.ttf"
DEFAULT_TAGLINE_FONT = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"


# ---- source -----------------------------------------------------------------------------------------

def load_banner(path):
    """Load + EXIF-rotate + center-crop a photo to the banner frame."""
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    return ImageOps.fit(im, (W, H), Image.LANCZOS)


def dominant_standout(im):
    """The flat accent color: complement of the image's dominant hue, at full saturation and a
    value far from the image's mean brightness — so it reads against the picture no matter what.
    Dark image -> bright accent; bright image -> deep accent."""
    small = np.asarray(im.resize((64, 24), Image.LANCZOS), dtype=np.float32) / 255.0
    mean = small.reshape(-1, 3).mean(axis=0)
    h, s, v = colorsys.rgb_to_hsv(*mean)
    h2 = (h + 0.5) % 1.0
    v2 = 0.92 if v < 0.55 else 0.22
    r, g, b = colorsys.hsv_to_rgb(h2, 0.95, v2)
    return (int(r * 255), int(g * 255), int(b * 255))


# ---- distortion fields (tunable) --------------------------------------------------------------------

def pixel_sort(im, thresh=110):
    """Sort bright runs down each column — the melt / streak look."""
    a = np.asarray(im).copy()
    lum = a.mean(axis=2)
    for x in range(a.shape[1]):
        col = lum[:, x]
        mask = col > thresh
        d = np.diff(mask.astype(int))
        starts = list(np.where(d == 1)[0] + 1)
        ends = list(np.where(d == -1)[0] + 1)
        if mask[0]:
            starts = [0] + starts
        if mask[-1]:
            ends = ends + [len(col)]
        for s, e in zip(starts, ends):
            if e - s > 8:
                seg = a[s:e, x]
                a[s:e, x] = seg[np.argsort(seg.mean(axis=1))]
    return Image.fromarray(a)


def wave(im, amp=26, period=140):
    """Sinusoidal horizontal displacement per row — heat-shimmer."""
    a = np.asarray(im)
    out = np.zeros_like(a)
    for y in range(a.shape[0]):
        shift = int(amp * math.sin(2 * math.pi * y / period))
        out[y] = np.roll(a[y], shift, axis=0)
    return Image.fromarray(out)


def channel_shift(im, dx=14):
    """Offset the R and B channels — chromatic aberration."""
    r, g, b = im.split()
    r = r.transform(im.size, Image.AFFINE, (1, 0, -dx, 0, 1, 0))
    b = b.transform(im.size, Image.AFFINE, (1, 0, dx, 0, 1, 4))
    return Image.merge("RGB", (r, g, b))


def posterize_pop(im):
    """Crush to flat poster bands with punchy saturation."""
    return ImageEnhance.Color(ImageOps.posterize(ImageEnhance.Contrast(im).enhance(1.35), 3)).enhance(1.6)


def build_fields(p):
    """Bind the tuning knobs (an argparse namespace) into the field functions."""
    return {
        "sort":  lambda im: pixel_sort(ImageEnhance.Contrast(im).enhance(1.15), thresh=p.sort_thresh),
        "wave":  lambda im: wave(channel_shift(im, dx=p.shift_dx), amp=p.amp, period=p.period),
        "shift": lambda im: channel_shift(im, dx=p.shift_dx),
        "pop":   lambda im: posterize_pop(im),
    }


# ---- the wordmark -----------------------------------------------------------------------------------

def render(img_path, field_fn, word, accent_idx, tagline, font_path, tagline_font_path, out_path,
           darken=0.38, blur=1.6):
    base = load_banner(img_path)
    accent = dominant_standout(base)
    treated = field_fn(base)
    bg = ImageEnhance.Brightness(treated).enhance(darken).filter(ImageFilter.GaussianBlur(blur))

    # fit the font so the word spans ~92% of the width
    size = 360
    font = ImageFont.truetype(font_path, size)
    tmp = ImageDraw.Draw(Image.new("L", (10, 10)))

    def layout(f):
        widths = [tmp.textlength(c, font=f) for c in word]
        return widths, sum(widths) - 8 * (len(word) - 1)

    widths, total = layout(font)
    if total > 0:
        size = int(size * (W * 0.92) / total)
        font = ImageFont.truetype(font_path, size)
        widths, total = layout(font)

    x0 = (W - total) / 2
    ybase = H / 2 - 20
    canvas = bg.copy()
    sharp = ImageEnhance.Brightness(ImageEnhance.Contrast(treated).enhance(1.35)).enhance(1.45)

    for i, ch in enumerate(word):
        x = x0 + sum(widths[:i]) - 8 * i
        mask = Image.new("L", (W, H), 0)
        ImageDraw.Draw(mask).text((x, ybase), ch, font=font, fill=255, anchor="lm")
        outline = mask.filter(ImageFilter.MaxFilter(9))
        ring = Image.composite(Image.new("L", (W, H), 255), Image.new("L", (W, H), 0), outline)
        ring.paste(0, (0, 0), mask)                                # ring = dilated glyph minus glyph
        canvas.paste(Image.new("RGB", (W, H), (250, 250, 250)), (0, 0), ring)
        if i in accent_idx:                                        # flat standout accent letter
            canvas.paste(Image.new("RGB", (W, H), accent), (0, 0), mask)
        else:                                                      # window into the distorted photo
            canvas.paste(sharp, (0, 0), mask)

    if tagline:
        tl = ImageFont.truetype(tagline_font_path, 44)
        ImageDraw.Draw(canvas).text((W / 2, H - 78), tagline, font=tl, fill=(235, 235, 235), anchor="mm")

    canvas.save(out_path, quality=92)
    return accent


def contact_sheet(entries, out_path, cols=2):
    """Stitch every candidate of a round into one labelled grid — the thing you show for feedback."""
    if not entries:
        return None
    cw, pad, bar = 760, 18, 40
    ch = int(cw * H / W)
    rows = math.ceil(len(entries) / cols)
    sheet = Image.new("RGB", (cols * cw + (cols + 1) * pad,
                              rows * (ch + bar) + (rows + 1) * pad), (24, 24, 26))
    d = ImageDraw.Draw(sheet)
    try:
        lf = ImageFont.truetype(DEFAULT_TAGLINE_FONT, 22)
    except OSError:
        lf = ImageFont.load_default()
    for idx, (path, label) in enumerate(entries):
        r, c = divmod(idx, cols)
        x = pad + c * (cw + pad)
        y = pad + r * (ch + bar + pad)
        thumb = Image.open(path).convert("RGB").resize((cw, ch), Image.LANCZOS)
        sheet.paste(thumb, (x, y))
        d.text((x + 6, y + ch + 8), label, font=lf, fill=(230, 230, 230))
    sheet.save(out_path, quality=90)
    return out_path


def make_icon(banner_path, out_path=None):
    """Crop a square app tile from the middle of a chosen banner."""
    im = Image.open(banner_path).convert("RGB")
    side = min(im.size)
    left = (im.width - side) // 2
    top = (im.height - side) // 2
    icon = im.crop((left, top, left + side, top + side)).resize((512, 512), Image.LANCZOS)
    out_path = out_path or os.path.splitext(banner_path)[0] + "-icon.png"
    icon.save(out_path)
    return out_path


def list_images(src):
    return sorted(f for f in os.listdir(src) if f.lower().endswith(IMG_EXTS))


def main():
    ap = argparse.ArgumentParser(description="mnem distortions — cut a wordmark out of distorted photos")
    ap.add_argument("--word", help="the wordmark, e.g. arann")
    ap.add_argument("--src", help="folder of uploaded source photos (one is enough)")
    ap.add_argument("--out", help="output folder (default: <src>/generated)")
    ap.add_argument("--round", type=int, default=0, help="round number — prefixes outputs rNN- so rounds don't collide")
    ap.add_argument("--accent", default="", help="comma letter indices filled with the flat standout color, e.g. 3,4")
    ap.add_argument("--fields", default="sort,wave,pop", help="distortion fields to try (of: sort,wave,shift,pop)")
    ap.add_argument("--images", default="", help="comma filenames to use (default: every image in --src)")
    ap.add_argument("--tagline", default="", help="small caption under the word")
    # tuning knobs — turned by feedback each round
    ap.add_argument("--amp", type=int, default=26, help="wave amplitude (px)")
    ap.add_argument("--period", type=int, default=140, help="wave period (px)")
    ap.add_argument("--sort-thresh", type=int, default=110, help="pixel-sort brightness threshold (0-255)")
    ap.add_argument("--shift-dx", type=int, default=14, help="channel-shift offset (px)")
    ap.add_argument("--darken", type=float, default=0.38, help="background brightness multiplier (lower = darker)")
    ap.add_argument("--blur", type=float, default=1.6, help="background gaussian blur radius")
    ap.add_argument("--font", default=DEFAULT_FONT)
    ap.add_argument("--tagline-font", default=DEFAULT_TAGLINE_FONT)
    ap.add_argument("--icon", help="crop a square app icon from this already-rendered banner and exit")
    args = ap.parse_args()

    if args.icon:
        print("icon:", make_icon(os.path.expanduser(args.icon)))
        return

    if not (args.word and args.src):
        ap.error("--word and --src are required (unless --icon)")

    src = os.path.expanduser(args.src)
    out = os.path.expanduser(args.out) if args.out else os.path.join(src, "generated")
    os.makedirs(out, exist_ok=True)
    accent_idx = {int(i) for i in args.accent.split(",") if i.strip() != ""}
    fields = build_fields(args)
    chosen = [f.strip() for f in args.fields.split(",") if f.strip() in fields]
    images = [i.strip() for i in args.images.split(",") if i.strip()] or list_images(src)
    if not images:
        ap.error("no source images found in %s" % src)
    if not chosen:
        ap.error("no valid --fields (pick from sort,wave,shift,pop)")

    rp = f"r{args.round:02d}-" if args.round else ""
    print(f"round={args.round}  word={args.word!r}  accent-letters={sorted(accent_idx)}  fields={chosen}")
    print(f"tuning: amp={args.amp} period={args.period} sort_thresh={args.sort_thresh} "
          f"shift_dx={args.shift_dx} darken={args.darken} blur={args.blur}\n")
    entries = []
    for img in images:
        stem = os.path.splitext(img)[0].lower().replace(" ", "-")
        for field in chosen:
            name = f"{rp}{args.word}-{stem}-{field}.jpg"
            path = os.path.join(out, name)
            acc = render(os.path.join(src, img), fields[field], args.word, accent_idx, args.tagline,
                         args.font, args.tagline_font, path, darken=args.darken, blur=args.blur)
            entries.append((path, f"{field} · {stem} · accent rgb{acc}"))
            print(f"  {name:44s} accent rgb{acc}")

    sheet = contact_sheet(entries, os.path.join(out, f"{rp}contact.jpg"))
    print(f"\n{len(entries)} candidate(s) saved to {out}")
    if sheet:
        print("contact sheet:", sheet, "  <- show THIS for feedback")


if __name__ == "__main__":
    main()

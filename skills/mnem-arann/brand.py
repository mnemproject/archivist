"""arann brand lab — distort the Fuji-cave photos, set the wordmark, enforce THE RULE:
both n's share ONE color, computed to STAND OUT from that picture (complement of its dominant hue).
a / r / a are windows INTO the picture (texture-filled); n n is the flat standout accent.
"""
import colorsys
import os

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

SRC = os.environ.get("ARANN_LOGO_SRC") or os.path.expanduser("~/Desktop/arann logo")
OUT = os.path.expanduser("~/Desktop/arann logo/generated")
os.makedirs(OUT, exist_ok=True)
W, H = 1680, 640
FONT = "/System/Library/Fonts/Supplemental/Arial Black.ttf"


def banner(path):
    im = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    return ImageOps.fit(im, (W, H), Image.LANCZOS)


def dominant_standout(im):
    """The nn accent: complement of the image's dominant hue, pushed to full saturation and a value
    far from the image's mean brightness — guaranteed to stand out from the picture."""
    small = np.asarray(im.resize((64, 24), Image.LANCZOS), dtype=np.float32) / 255.0
    mean = small.reshape(-1, 3).mean(axis=0)
    h, s, v = colorsys.rgb_to_hsv(*mean)
    h2 = (h + 0.5) % 1.0
    v2 = 0.92 if v < 0.55 else 0.22          # dark image -> bright accent; bright image -> deep accent
    r, g, b = colorsys.hsv_to_rgb(h2, 0.95, v2)
    return (int(r * 255), int(g * 255), int(b * 255))


# ---- distortions ----------------------------------------------------------------------------------

def pixel_sort(im, thresh=110):
    """Sort bright runs down each column — the melt/streak look."""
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
    a = np.asarray(im)
    ys = np.arange(a.shape[0])
    out = np.zeros_like(a)
    for y in ys:
        shift = int(amp * np.sin(2 * np.pi * y / period))
        out[y] = np.roll(a[y], shift, axis=0)
    return Image.fromarray(out)


def channel_shift(im, dx=14):
    r, g, b = im.split()
    r = r.transform(im.size, Image.AFFINE, (1, 0, -dx, 0, 1, 0))
    b = b.transform(im.size, Image.AFFINE, (1, 0, dx, 0, 1, 4))
    return Image.merge("RGB", (r, g, b))


def posterize_pop(im):
    return ImageEnhance.Color(ImageOps.posterize(ImageEnhance.Contrast(im).enhance(1.35), 3)).enhance(1.6)


TREATMENTS = {
    "sort": lambda im: pixel_sort(ImageEnhance.Contrast(im).enhance(1.15)),
    "wave": lambda im: wave(channel_shift(im)),
    "pop":  lambda im: posterize_pop(im),
}


# ---- the wordmark ---------------------------------------------------------------------------------

def render(img_path, treatment_name, out_name):
    base = banner(img_path)
    accent = dominant_standout(base)
    treated = TREATMENTS[treatment_name](base)
    bg = ImageEnhance.Brightness(treated).enhance(0.38).filter(ImageFilter.GaussianBlur(1.6))

    font = ImageFont.truetype(FONT, 360)
    word = "arann"
    # per-letter layout (tight)
    tmp = ImageDraw.Draw(Image.new("L", (10, 10)))
    widths = [tmp.textlength(c, font=font) for c in word]
    total = sum(widths) - 8 * (len(word) - 1)
    x0 = (W - total) / 2
    ybase = H / 2 - 20

    canvas = bg.copy()
    # a, r, a — WINDOWS into the undarkened treated image (texture-filled letters)
    sharp = ImageEnhance.Brightness(ImageEnhance.Contrast(treated).enhance(1.35)).enhance(1.45)
    for i, ch in enumerate(word):
        x = x0 + sum(widths[:i]) - 8 * i
        mask = Image.new("L", (W, H), 0)
        ImageDraw.Draw(mask).text((x, ybase), ch, font=font, fill=255, anchor="lm")
        outline = mask.filter(ImageFilter.MaxFilter(9))
        ring = Image.composite(Image.new("L", (W, H), 255), Image.new("L", (W, H), 0), outline)
        ring.paste(0, (0, 0), mask)                            # ring = dilated minus letter
        if i in (3, 4):                                        # THE RULE: n n = one standout flat color
            canvas.paste(Image.new("RGB", (W, H), (250, 250, 250)), (0, 0), ring)
            canvas.paste(Image.new("RGB", (W, H), accent), (0, 0), mask)
        else:
            canvas.paste(Image.new("RGB", (W, H), (250, 250, 250)), (0, 0), ring)
            canvas.paste(sharp, (0, 0), mask)
    # tagline
    tl = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 44)
    d = ImageDraw.Draw(canvas)
    d.text((W / 2, H - 78), "mnem custodian devOps", font=tl, fill=(235, 235, 235), anchor="mm")
    canvas.save(os.path.join(OUT, out_name), quality=92)
    return accent


CANDIDATES = [
    ("IMG_5040.JPG", "pop",  "arann-moss-pop.jpg"),      # mossy lava wall
    ("IMG_5040.JPG", "sort", "arann-moss-sort.jpg"),
    ("IMG_5045.JPG", "wave", "arann-lava-wave.jpg"),     # porous lava
    ("IMG_5045.JPG", "sort", "arann-lava-sort.jpg"),
    ("IMG_5063.JPG", "pop",  "arann-crack-pop.jpg"),     # cracked asphalt
    ("IMG_5067.JPG", "wave", "arann-fuji-wave.jpg"),     # fuji
]

for src, t, out in CANDIDATES:
    acc = render(os.path.join(SRC, src), t, out)
    print(f"{out:24s} nn-accent rgb{acc}")
print("saved to", OUT)

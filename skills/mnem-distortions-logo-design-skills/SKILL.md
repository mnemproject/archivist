---
name: mnem-distortions-logo-design-skills
expose: custodian
description: >-
  Design a mnem wordmark LOGO by cutting the letters out of the user's own DISTORTED
  photographs, through an iterative feedback loop. First ASK the user to upload a few
  images (as many as they like — one is enough). Then run AT LEAST 5 rounds of
  distortion: each round renders candidates + a single contact sheet, you show it, the
  user reacts, and you retune the next round from that feedback. Each letter is a window
  into a photo run through a distortion field (pixel-sort, wave, chromatic channel-shift,
  poster-pop); an optional set of letters gets ONE flat accent color computed to stand out
  from the photo. Use this WHENEVER the user wants to: make/design a logo or wordmark for
  an app or brand from their photos, "turn these images into a logo", regenerate a mnem app
  mark (arann, kuri, maesei, the platform apps), or explore distortion/glitch treatments of
  a picture behind text. This is the generalized arann brand lab.
---

<!-- skill-refs-ok: arann — here `arann` is the WORDMARK the brand lab renders (--word arann), not a
     skill reference. See skills/RETIRED.md. -->

# mnem-distortions-logo-design-skills

Turn the user's **own photographs** into a **wordmark logo**, through a **feedback loop**. The
word is set in a heavy face; each letter is a **window into a photo** that has been run through a
*distortion field*. Optionally, a chosen set of letters is filled with **one flat accent color**
computed to stand out from that photo. You don't guess once — you run **rounds**, show a contact
sheet, and retune from what the user says.

This is the reusable form of the **arann brand lab** (`skills/mnem-arann/brand.py`), now interactive:
the word, the uploaded photos, the accent-letter set, and every distortion knob are parameters that
each round adjusts.

## Step 0 — ask for images (do this first)

Before anything else, **ask the user to upload images**:

> "Upload a few photos to build the logo from — as many as you like, even a single one.
>  Textured, high-contrast material works best: lava, moss, cracked stone, water, foliage, rust."

Save whatever they give you into one folder (`./uploads/`). **One image is enough**; more just gives
more candidates per round. Also confirm the **word** (the wordmark text) and whether any letters should
be the flat **accent** color (e.g. arann = both `n`s → `--accent 3,4`).

## The idea

Three layers stack into the mark:

1. **Background** — the chosen photo, distorted, darkened (`--darken`) and blurred (`--blur`), fills the frame.
2. **Letters as texture windows** — the glyphs are cut as masks and filled with the *bright, sharpened*
   version of the same distorted photo, ringed in near-white. This carves the letters out of the picture.
3. **Accent letters (optional)** — any letters you name are filled with one flat color: `dominant_standout()`
   takes the photo's mean hue, rotates it 180° (the complement), maxes saturation, and pushes brightness
   *away* from the image's mean — so the accent pops on any picture (bright accent on a dark photo, deep on a light one).

The arann rule — *both `n`s one shared standout color, `a r a` are photo windows* — is just `--accent 3,4`.

## Distortion fields (all tunable — this is what feedback turns)

| field   | what it does                                  | knobs |
|---------|-----------------------------------------------|-------|
| `sort`  | pixel-sorts bright runs down each column      | `--sort-thresh` (0–255) |
| `wave`  | sinusoidal per-row displacement + channel split | `--amp` `--period` |
| `shift` | offsets the R and B channels                  | `--shift-dx` |
| `pop`   | contrast → posterize → saturation boost       | (fixed) |
| global  | background darkness / blur                    | `--darken` `--blur` |

Add a field by writing one `Image -> Image` function and registering it in `build_fields()` in
[distort_logo.py](distort_logo.py).

## The loop — at least 5 rounds of distortion + feedback

Requires `pillow` + `numpy`. If the project venv lacks them, make a throwaway venv
(`python3 -m venv /tmp/logolab && /tmp/logolab/bin/pip install pillow numpy`) and use that interpreter.

Run **`--round N`** each time (it prefixes outputs `rNN-` so rounds never collide and you can compare
across them). Every run writes one **`rNN-contact.jpg`** — a labelled grid of that round's candidates.
**Show that contact sheet to the user, ask what to change, and fold the answer into the next round.**
Do **at least 5 rounds** before settling on a winner (keep going if the user isn't happy at 5).

```bash
PY=/tmp/logolab/bin/python   # or the project python if it has pillow+numpy

# Round 1 — cast wide: every uploaded image × a few fields, defaults
$PY distort_logo.py --word arann --src ./uploads --accent 3,4 --round 1 \
    --fields sort,wave,pop --tagline "mnem custodian devOps"
#   -> show ./uploads/generated/r01-contact.jpg, ask: which image? which field? darker? more glitch?

# Round 2 — narrow to the liked image + field
$PY distort_logo.py --word arann --src ./uploads --accent 3,4 --round 2 \
    --images IMG_5063.JPG --fields wave

# Round 3 — push the field harder per feedback ("more shimmer, darker bg")
$PY distort_logo.py --word arann --src ./uploads --accent 3,4 --round 3 \
    --images IMG_5063.JPG --fields wave --amp 44 --period 90 --darken 0.30

# Round 4 — dial it back / try the accent off, compare
$PY distort_logo.py --word arann --src ./uploads --round 4 \
    --images IMG_5063.JPG --fields wave --amp 30 --period 120

# Round 5 — finalists side by side for the pick
$PY distort_logo.py --word arann --src ./uploads --accent 3,4 --round 5 \
    --images IMG_5063.JPG --fields wave,pop --amp 34 --darken 0.34

# Winner chosen -> crop the 512² square app icon from it
$PY distort_logo.py --icon ./uploads/generated/r05-arann-img_5063-wave.jpg
```

**Turning feedback into knobs:**

| user says… | change |
|------------|--------|
| "too busy / calmer" | lower `--amp`, raise `--period`, or switch to `pop` |
| "more glitchy / molten" | raise `--amp`, lower `--period`/`--sort-thresh`, try `sort`/`shift` |
| "text hard to read" | lower `--darken` (darker bg), raise `--blur` |
| "wrong photo" | change `--images` |
| "accent color's off / drop it" | it's auto per-photo — change the image, or remove `--accent` for all-photo letters |
| "these two, none of the rest" | pass just those `--images`/`--fields` next round |

### Flags

`--word`(req) · `--src`(req, the upload folder) · `--round N` · `--accent 3,4` · `--fields sort,wave,shift,pop` ·
`--images a.jpg,b.jpg` · `--tagline "…"` · tuning: `--amp --period --sort-thresh --shift-dx --darken --blur` ·
`--out --font --tagline-font` · `--icon <banner>` (crop square tile & exit).

Outputs land in `<src>/generated/`: `rNN-<word>-<image>-<field>.jpg` per pairing + `rNN-contact.jpg` per round.

## Examples

- [examples/arann-crack-pop.jpg](examples/arann-crack-pop.jpg) — the shipped arann mark: icy-fractured
  `a r a` cut into cracked lava, both `n`s one deep-umber standout.
- [examples/kuri-wave.jpg](examples/kuri-wave.jpg) — the generalization: a different word, no accent,
  every letter a chromatic-shimmer window; width auto-fit to the frame.

## Boundaries

A **design-lab** skill: it produces raster candidates the user chooses from over rounds. It does not
vectorize (hand-author any `logo.svg` fallback separately), does not decide brand naming or color systems
(that's the app's own brand note), and does not install anything — copying the winner into an app's skill
dir as `banner.jpg` (+ `--icon` for `icon.png`) is a manual, deliberate step.

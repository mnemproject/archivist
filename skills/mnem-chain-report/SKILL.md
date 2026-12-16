---
name: mnem-chain-report
expose: operator
description: >-
  mnem-chain-report — make a 60-second NARRATED VIDEO about a mnem chain: is it healthy (check-ins, the
  average block time against the target, finality lag against the index's own threshold → healthy /
  concerning / stalled), how old it is, what its channels and books hold, and (optionally) what the
  catalogue holds, spoken by a natural local voice over the deployment's own brand. ONE generic script
  driven by ONE config file per deployment (`tools/chain_report.py --config <deployment.json>`). Use this
  WHENEVER the user says "make / generate a chain report", "chain health video", "is my chain healthy
  (as a video)", "TV chain report", "render the report again", "how does the chain sound", or wants a
  deployment's names pronounced right in a voice-over, or the report narrated in Tamil (`language: ta`).
  `--facts-only` answers "is it healthy" as text.
---

# mnem-chain-report — the chain, in sixty seconds

A chain report is a short video a person (or a TV channel's playout) can drop in at the top of the hour:
a greeting, the chain's health since the last check-in, its pace against the target, its age, its
channels and what they anchor, the catalogue if there is one, and a sign-off. Every number is read live,
read-only, from public or local sources. Nothing is signed; nothing is written anywhere but the
deployment's own check-in log and output folder.

```bash
python3 skills/mnem-chain-report/tools/chain_report.py --config <deployment.json> --facts-only   # facts + verdict
<a python with Pillow + numpy> skills/mnem-chain-report/tools/chain_report.py --config <deployment.json> [--out DIR]
```

A render writes `report-<YYYYmmdd-HHMM>.mp4` (1280x720, 25 fps, 60 s, AAC audio), `latest.json` (the
script as spoken, the verdict) and keeps the last six reports (`keep`). Needs `ffmpeg`/`ffprobe` on PATH
and `curl`. On a Mac the video is encoded with `h264_videotoolbox`; elsewhere `libx264`.

## What the report says

| scene | sentence (from the facts) | on screen |
|---|---|---|
| title | "Good morning / afternoon / evening. This is the `<chain>` chain report for 8:03 pm, Wednesday 11 November." | the logo, the six-colour rule, the title, the time |
| health | "The chain is healthy. Since the last check-in at 19:55, it moved from block 15,038 to 15,118: 80 blocks in 8 minutes." | the verdict, the block counter rolling, blocks sliding by |
| pace | "That is 5.76 seconds a block, against a six-second target, and finality is 2 blocks behind." | a bar against the target mark |
| age | "The `<chain>` chain is 25 hours old." | hours since genesis, the genesis hash, target + runtime label |
| channels | "Seven channels are live. 1.2 MB is anchored in 9 signed commits, most of it in …" | one row per channel: size bar, commits |
| archive / latest / themes | only with a catalogue hook: items, hours, the latest title, up to three themes | big numbers, a short list |
| end | the config's `sign_off` | the logo, the `end_card` line |

The spoken sentence is also the caption. Scenes are timed to their sentences (each sentence is its own
clip, laid out 0.45 s apart from 1.5 s); if the voice runs long it is sped up, never past 1.25x. A
music bed, if given, runs under the voice at `music_volume` with fades, and the mix is loudness-normalised
(`loudnorm` I=-16, TP=-1.5).

**Greetings are plain English by the time of day** in the config's `timezone`: morning before 12,
afternoon before 17, evening after. Do not put a greeting in another language into the voice unless the
person has agreed its sound by ear (below).

## The health rule

Each run is a **check-in**: the index's `GET /acl/status` gives `chain_head`, `finalized_head`,
`finality_lag`, `max_finality_lag_blocks`, `ok`, `reason`. The run compares itself with the **last
check-in at least `checkin_every_s` old** (default 300 s) in `checkin_log` (one JSON line each:
`{"at", "block", "finalized"}`; a new line is recorded at most once per interval).

- `blocks = head − last.block`, `seconds = now − last.at`, `avg = seconds / blocks`.
- **stalled** — no new block since the last check-in.
- **concerning** — `avg > target × slow_factor` (default 1.25: 7.5 s against 6 s), OR
  `finality_lag > max_finality_lag_blocks` (the INDEX's own threshold, default 20), OR the index says not `ok`.
- **healthy** — otherwise.
- **first check-in** — no earlier check-in old enough; the next report compares against this one.
- **unknown** — the index did not answer (it is retried once after 3 s: scale-to-zero hosts wake slowly).

The chain's age is `chain_head × target / 3600` hours: an estimate from the target, said as such.

## The config (one per deployment)

`examples/deployment.example.json` is a fully filled example with placeholders. Copy it OUT of the skill,
next to the deployment's brand kit, and fill it from the deployment's founding record. The skill itself
never holds a deployment's values. Relative paths resolve from the config file's folder.

| key | what |
|---|---|
| `chain_name` | the chain's written name (the voice says it through the lexicon) |
| `timezone` | an IANA zone or `UTC`; the greeting, the times and the stamp use it |
| `index_url` | the content index base URL (public `/acl/status`) |
| `room.base_url`, `room.archive` | the Reading Room on this machine and the archive name; book stats come from `/api/archives/<archive>/books[/<uuid>/stats]` (books the room has not joined show no numbers) |
| `channels[]` | `{channel, name, what, book_uuid}` per channel, in the order shown |
| `genesis`, `target_block_seconds`, `runtime_label` | the genesis hash (drawn faint as the background field), the target block time, a label like "<runtime> <spec>" |
| `slow_factor`, `checkin_every_s`, `checkin_log` | the health rule's knobs and where check-ins live |
| `out_dir`, `keep` | where reports go (`--out` overrides), how many to keep (the one just made always stays; `0` drops every earlier one) |
| `brand.logo_png`, `brand.mark_png` | the big title/end logo and the small header mark (RGBA PNGs) |
| `brand.fonts` | `{dir, display, text, mono}` font files; " · " in display text is drawn as a dot |
| `brand.palette` | `six` (the six-colour rule; [1] healthy, [2] numbers, [3] concerning), `ink`, `dim`, `stop` (stalled), `night` (two-stop gradient), `field`, `panel`, `track` |
| `brand.title`, `brand.end_card`, `sign_off` | the header/title text, the end card, the closing sentence |
| `brand.music_bed`, `brand.music_volume` | optional bed under the voice |
| `voice` | `{engine: kokoro\|say, voice, lang, speed, kokoro_python, kokoro_model_dir, say_voices[], say_rate}` |
| `language` | `en` (default: the English script, Kokoro) or `ta` (the Tamil script, the diction layer, Indic-TTS); see "Tamil narration" |
| `voice` (Tamil) | `{speaker: female\|male, indictts_python, indictts_model_dir}`, used when `language` is `ta` |
| `chain_name_ta`, `sign_off_ta`, `title_ta` | the chain's name in Tamil script, the closing sentence, the report's name (default சங்கிலி அறிக்கை) |
| `tamil_lexicon`, `tamil_unknown_log` | the deployment's Tamil diction lexicon (TSV), and where Latin words it lacks are logged |
| `lexicon` | the pronunciation lexicon (below) |
| `catalogue` | optional hook: `{json: <file>}` or `{command: [...]}` printing `{"items", "hours", "latest": [...], "themes": [...], "stats": [{"value", "label"}]}`, plus `noun` and `latest_said`. Absent or failing: those scenes are left out | With `language: ta`, `noun_ta` and `latest_said_ta` replace `noun` and `latest_said`.

## The voice

**A natural female voice is the default**: Kokoro `af_bella` (US English), local neural TTS, nothing
leaves the machine. macOS `say` is only the fallback (when Kokoro is not installed or fails): the best
installed Premium/Enhanced voice from `say_voices` wins. Changing the voice is the person's call; render
a few and let them choose, as with names.

### Install Kokoro (once per machine)

```bash
python3.12 -m venv ~/.venvs/kokoro
~/.venvs/kokoro/bin/pip install kokoro-onnx soundfile
mkdir -p ~/.models/kokoro && cd ~/.models/kokoro
# from https://github.com/thewh1teagle/kokoro-onnx/releases, tag model-files-v1.0:
curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -LO https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

Downloading the model files is a download from the network: tell the person what and how large (the
onnx model is about 300 MB, the voices file about 27 MB) and get their yes first. Point
`voice.kokoro_python` and `voice.kokoro_model_dir` at them. The renderer's own Python (Pillow + numpy)
is separate; `tools/tts_kokoro.py` runs in the Kokoro venv.

### PRONUNCIATION — names said from an IPA lexicon, agreed BY EAR

A TTS voice reads an unfamiliar name from its spelling, and gets it wrong. A deployment's names (the
chain, its projects, its people) are therefore **never guessed from spelling**. They are said from the
deployment's lexicon (`examples/pronunciation.example.json`):

```json
{"<name>": {"ipa": "<IPA>", "say": "<how it sounds, for people>", "respell": "<optional, for say>"}}
```

`tts_kokoro.py` speaks any sentence containing a lexicon word from phonemes: the word by its IPA, the rest
phonemized by Kokoro. **Captions keep the written names**; only the voice changes.

Agree each entry with the person **by ear**:

1. Ask how the name is said (and in what language it is written). Do not assume.
2. Write 3–5 IPA candidates; render each as a short numbered clip in the chosen voice (a one-entry
   lexicon per candidate, the sentence "Variant one. This is the `<name>` chain report."), and join them
   into one file with the numbers spoken, so the person hears 1, 2, 3 …
3. They pick a number, or say what is off ("the ko is too long"); adjust and render a new round.
4. Lock the pick in: the IPA, a plain "say" description, the date and round in `_note`. From then on,
   that entry is the name's sound; change it only on the person's word.

The same goes for any non-English word that is ever spoken: agree its sound first, or leave it out.

## Tamil narration (`language: ta`)

The same facts, written in Tamil (`script_ta`), spoken by **AI4Bharat Indic-TTS** (FastPitch + HiFi-GAN, local, nothing
leaves the machine), with the **captions in Tamil**, the language spoken. Bilingual captions are not added. The on-screen
labels (the verdict word, units) stay as they are. The English path (`language: en`, Kokoro) is unchanged.

- **Shorter than the English script.** Tamil numbers run long, and the report is 60 seconds, so the voice gives the
  current figures. The screen keeps the from-block, the finality reading and the per-channel rows. If the voice still
  runs long, it is sped up as before (never past 1.25x).
- **The diction layer, in front of the voice.** `tools/tamil_normalise.py` (standard-library Python) turns what is
  written into what is said:
  - numbers in the Indian system with the spoken joins (1,247 → ஆயிரத்து இருநூற்று நாற்பத்தேழு, 23,000 → இருபத்து மூவாயிரம்);
  - ordinals (`3-வது`, `40,646-ஆம்`), dates (`dd.mm.yyyy`), clock times (`6:30` → ஆறரை), ₹ / `Rs.`, %, decimals;
  - case suffixes after a hyphen (`123-இன்படி` → …மூன்றின்படி);
  - acronyms letter by letter;
  - every word in the deployment's **Tamil lexicon**.
  The model's alphabet is Tamil letters only, so anything the layer does not turn into Tamil would be dropped silently.
  The script therefore keeps digits as digits, and the caption shows them as written.
- **The Tamil lexicon is the deployment's**, not the skill's: `examples/tamil-lexicon.example.tsv` shows the shape
  (`written<TAB>spoken<TAB>kind<TAB>note`). Put the chain's and projects' names in it, in Tamil script, agreed by ear
  as with the IPA lexicon. A Latin word it lacks gets a rough spelling and, with `tamil_unknown_log`, is logged so the
  lexicon can grow.
- **No `say` fallback.** An English voice reading Tamil would not match the captions. Without Indic-TTS the render
  stops with a clear message, and `--facts-only` still works.
- **Fonts.** `brand.fonts.text` (the caption face) must cover Tamil, and Pillow must have **raqm** for Tamil shaping
  (`python -c "from PIL import features; print(features.check('raqm'))"`); the render warns when it is missing.

### Install Indic-TTS for Tamil (once per machine)

```bash
uv venv -p 3.11 ~/.venvs/indictts          # the TTS stack (coqui-tts) wants Python 3.10-3.12
VIRTUAL_ENV=~/.venvs/indictts uv pip install torch "transformers<4.50" coqui-tts soundfile numpy
mkdir -p ~/.models/indictts && cd ~/.models/indictts
# github.com/AI4Bharat/Indic-TTS, release v1-checkpoints-release:
curl -LO https://github.com/AI4Bharat/Indic-TTS/releases/download/v1-checkpoints-release/ta.zip && unzip ta.zip
```

These are downloads from the network: tell the person what and how large, and get their yes first. `ta.zip` is about
1.4 GB (the FastPitch and HiFi-GAN checkpoints, with `female` and `male` speakers), and the venv about 1.4 GB. Point
`voice.indictts_python` and `voice.indictts_model_dir` (the unzipped `ta` folder) at them.

On an Apple M1 it runs faster than real time on the CPU (about 0.9x).

**Licence:** the Indic-TTS code and checkpoints are MIT. They were trained on the IIT Madras IndicTTS database, which has
its own terms; check them before commercial use. Indic-TTS was chosen in a listening bake-off of open-weight Tamil
engines (scored by a Tamil Whisper round trip): about 3% character error rate with the diction layer, against about 46%
on the same hard sentences without it.

## Rules

- Read-only: `curl` GETs to the index and the local room only (curl, not urllib: some Pythons ship
  without a certificate store). No signing, no chain writes, no uploads. Publishing the video into a
  book is a separate, staged step the person approves (the reading-room upload flow).
- The skill holds no deployment literal: no tenant or person names, hosts, book uuids, channel numbers or
  hashes. They live in the deployment's own config and brand kit.
- Numbers are real, from the chain, as of the render; if a source did not answer, the report says so.

## Files

- `tools/chain_report.py` — facts, health, the script, the voice, the frames, the mux.
- `tools/tts_kokoro.py` — Kokoro TTS with the lexicon (`<voice> <lang> <out-dir> --model-dir --lexicon`).
- `tools/tts_tamil.py` — Indic-TTS for Tamil (`<female|male> <out-dir> --model-dir --lexicon`), through the diction layer.
- `tools/tamil_normalise.py` — the Tamil diction layer (numbers, dates, ₹, abbreviations, the deployment's lexicon).
- `examples/deployment.example.json`, `examples/pronunciation.example.json`, `examples/tamil-lexicon.example.tsv` —
  placeholders to copy out.

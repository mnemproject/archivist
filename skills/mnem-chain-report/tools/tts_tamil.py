#!/usr/bin/env python3
"""Speak Tamil sentences with AI4Bharat Indic-TTS (FastPitch + HiFi-GAN, local; code and checkpoints MIT). It runs in its
own venv (see SKILL.md, "Install Indic-TTS for Tamil"):

    <indictts-venv>/bin/python tts_tamil.py <female|male> <out-dir> [--model-dir DIR] [--lexicon FILE] \
        [--unknown-log FILE] < sentences.json
    sentences.json = ["first sentence", "second", ...]  ->  <out-dir>/0.wav, 1.wav, ... (22.05 kHz mono)

Every sentence first goes through the diction layer (tamil_normalise.py beside this file) with the deployment's
lexicon, so digits, dates, times, ₹, %, abbreviations and Latin names are SAID, not skipped: the model's alphabet is
Tamil letters only. The model dir is the unzipped `ta` folder of the Indic-TTS release (fastpitch/, hifigan/).
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tamil_normalise import load_lexicon, normalise  # noqa: E402

SPEAKERS = ("female", "male")


def synthesizer(model_dir, scratch):
    """Coqui's Synthesizer over the Indic-TTS `ta` checkpoints. The shipped config names the training machine's
    speakers file, so a copy pointing at the local one is written to `scratch` (the model dir may be read-only)."""
    from TTS.utils.synthesizer import Synthesizer
    m = Path(model_dir).expanduser()
    spk = m / "fastpitch/speakers.pth"
    cfg = json.loads((m / "fastpitch/config.json").read_text())
    cfg["speakers_file"] = str(spk)
    cfg.setdefault("model_args", {})["speakers_file"] = str(spk)
    fixed = Path(scratch) / "fastpitch-config.local.json"
    fixed.write_text(json.dumps(cfg))
    return Synthesizer(tts_checkpoint=str(m / "fastpitch/best_model.pth"), tts_config_path=str(fixed),
                       tts_speakers_file=str(spk), vocoder_checkpoint=str(m / "hifigan/best_model.pth"),
                       vocoder_config=str(m / "hifigan/config.json"), use_cuda=False)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("speaker", choices=SPEAKERS)
    ap.add_argument("out")
    ap.add_argument("--model-dir", default="~/.models/indictts/ta")
    ap.add_argument("--lexicon", help="the deployment's Tamil diction lexicon (TSV)")
    ap.add_argument("--unknown-log", help="append Latin words the lexicon lacks, one per line")
    a = ap.parse_args(argv)
    import numpy as np
    import soundfile as sf
    import torch
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lex = load_lexicon(a.lexicon)
    syn = synthesizer(a.model_dir, out)
    for i, text in enumerate(json.loads(sys.stdin.read())):
        torch.manual_seed(0)
        wav = np.asarray(syn.tts(normalise(text, lex, a.unknown_log), speaker_name=a.speaker), dtype=np.float32)
        wav = wav / max(1e-6, float(np.max(np.abs(wav)))) * 0.89
        sf.write(out / f"{i}.wav", wav, syn.output_sample_rate)
    (out / "fastpitch-config.local.json").unlink(missing_ok=True)
    print(out)


if __name__ == "__main__":
    main()

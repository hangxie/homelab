#!/bin/bash
# Encode the Harbor voice artifact into the engine's prebuilt profiles.
# Run on the GPU node, once per model and per voice change (see tts.yaml).
set -eu

export MODEL_DIR="${MODEL_DIR:-/mnt/models/Qwen/Qwen3-TTS-12Hz-0.6B-Base}"
export VOICES_DIR="${VOICES_DIR:-/mnt/voices}"
export PROFILES_DIR="${PROFILES_DIR:-/mnt/models/.speech-profiles}"

mkdir -p "${PROFILES_DIR}"
exec python3 - <<'PY'
"""Encode each <name>.wav + <name>.txt pair into one safetensors profile.

Voice names become SHA-256 hex stems: the engine resolves a request's voice
through safe_voice_stem, so a name with spaces, capitals or CJK keeps working.
"""

import hashlib
import json
import os
from pathlib import Path

import torch
from qwen_tts import Qwen3TTSModel
from safetensors.torch import save_file

torch.set_num_threads(2)
model_dir = Path(os.environ["MODEL_DIR"])
voices_dir = Path(os.environ["VOICES_DIR"])
profiles_dir = Path(os.environ["PROFILES_DIR"])

model = Qwen3TTSModel.from_pretrained(str(model_dir), device_map="cpu", dtype=torch.float32)
# Both are only needed to encode a reference: the talker and the vocoder's
# decoder load in the engine, not here.
del model.model.talker
del model.model.speech_tokenizer.model.decoder
torch.set_grad_enabled(False)

wavs = sorted(voices_dir.glob("*.wav"))
if not wavs:
    raise SystemExit(f"ERROR: no voices under {voices_dir}")
stems = {hashlib.sha256(wav.stem.encode()).hexdigest().lower() for wav in wavs}
if len(stems) != len(wavs):
    raise SystemExit("ERROR: two voices hash to the same profile name")

voices = {}
for number, wav in enumerate(wavs, 1):
    text = wav.with_suffix(".txt").read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"ERROR: {wav.name} has no transcript beside it")
    profile = model.create_voice_clone_prompt(ref_audio=str(wav), ref_text=text)[0]
    embedding = profile.ref_spk_embedding.cpu().float().contiguous()
    codes = profile.ref_code.cpu().int().contiguous()
    name = hashlib.sha256(wav.stem.encode()).hexdigest() + ".safetensors"
    save_file({"speaker_embedding": embedding, "ref_code": codes}, profiles_dir / name)
    voices[wav.stem] = {
        "name": wav.stem,
        "file": name,
        "mode": "icl",
        "embedding_dim": embedding.numel(),
        "ref_code_length": codes.shape[0],
        "ref_text": text,
    }
    print(f"Encoded {number}/{len(wavs)}: {wav.stem}", flush=True)

# Written last, so a half-run leaves the previous manifest and profiles intact.
manifest = {
    "schema_version": 1,
    "model_type": "qwen3_tts",
    "model": str(model_dir),
    "hidden_size": model.model.config.talker_config.hidden_size,
    "voices": voices,
}
stage = profiles_dir / ".new-manifest"
stage.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
os.replace(stage, profiles_dir / "custom_voice_manifest.json")

# The engine runs as uid 1000, so widen what this script writes: root-only modes
# read back as missing files. Same fix as model-pull.sh's chmod on the model dirs.
for path in profiles_dir.iterdir():
    os.chmod(path, 0o755 if path.is_dir() else 0o644)
os.chmod(profiles_dir, 0o755)
PY
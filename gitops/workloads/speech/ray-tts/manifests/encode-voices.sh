#!/bin/bash
# Encode the Harbor voice artifact into the engine's prebuilt profiles.
# Runs offline after the model and reference pulls, before the engine starts.
set -eu

export MODEL_DIR="${MODEL_DIR:-/mnt/models/Qwen/Qwen3-TTS-12Hz-0.6B-Base}"
export VOICES_DIR="${VOICES_DIR:-/mnt/voices}"
export PROFILES_DIR="${PROFILES_DIR:-/mnt/models/.speech-profiles}"

mkdir -p "${PROFILES_DIR}"
exec python3 - "$0" <<'PY'
"""Encode each <name>.wav + <name>.txt pair into one safetensors profile.

Voice names become SHA-256 hex stems: the engine resolves a request's voice
through safe_voice_stem, so a name with spaces, capitals or CJK keeps working.
"""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

model_dir = Path(os.environ["MODEL_DIR"])
voices_dir = Path(os.environ["VOICES_DIR"])
profiles_dir = Path(os.environ["PROFILES_DIR"])

wavs = sorted(voices_dir.glob("*.wav"))
if not wavs:
    raise SystemExit(f"ERROR: no voices under {voices_dir}")
stems = {hashlib.sha256(wav.stem.encode()).hexdigest().lower() for wav in wavs}
if len(stems) != len(wavs):
    raise SystemExit("ERROR: two voices hash to the same profile name")

if {p.stem for p in voices_dir.glob("*.txt")} != {p.stem for p in wavs}:
    raise SystemExit("ERROR: expected one transcript per voice recording")

transcripts = {}
for wav in wavs:
    text = wav.with_suffix(".txt").read_text(encoding="utf-8").strip()
    if not text:
        raise SystemExit(f"ERROR: {wav.name} has no transcript beside it")
    transcripts[wav] = text


def prune_profiles():
    # Only encoder-generated names in the dedicated profile directory.
    for path in profiles_dir.glob("*.safetensors"):
        if re.fullmatch(r"[0-9a-f]{64}", path.stem) and path.stem not in stems and path.is_file():
            path.unlink()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# Check references and cached profiles before loading the model into memory.
sources = {p.name: digest(p) for wav in wavs for p in (wav, wav.with_suffix(".txt"))}
weights = {str(p.relative_to(model_dir)): p.stat().st_mtime_ns for p in model_dir.rglob("*.safetensors")}
manifest_path = profiles_dir / "custom_voice_manifest.json"


identity = {
    "schema_version": 1,
    "model_type": "qwen3_tts",
    "encoder_sha256": digest(Path(sys.argv[1])),
    "encoder_image": os.environ["ENCODER_IMAGE"],
    "model": str(model_dir),
    "sources": sources,
    "weights": weights,
}


def current():
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not weights or any(manifest[key] != value for key, value in identity.items()):
            return False
        if set(manifest["voices"]) != {p.stem for p in wavs}:
            return False
        for wav in wavs:
            voice = manifest["voices"][wav.stem]
            filename = hashlib.sha256(wav.stem.encode()).hexdigest() + ".safetensors"
            if voice["file"] != filename or digest(profiles_dir / filename) != voice["sha256"]:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


if current():
    prune_profiles()
    print(f"Reusing {len(wavs)} verified voice profiles")
    raise SystemExit(0)

import torch
from qwen_tts import Qwen3TTSModel
from safetensors.torch import save_file

torch.set_num_threads(2)

model = Qwen3TTSModel.from_pretrained(str(model_dir), device_map="cpu", dtype=torch.float32)
# Both are only needed to encode a reference: the talker and the vocoder's
# decoder load in the engine, not here.
del model.model.talker
del model.model.speech_tokenizer.model.decoder
torch.set_grad_enabled(False)

voices = {}
for number, wav in enumerate(wavs, 1):
    text = transcripts[wav]
    profile = model.create_voice_clone_prompt(ref_audio=str(wav), ref_text=text)[0]
    embedding = profile.ref_spk_embedding.cpu().float().contiguous()
    codes = profile.ref_code.cpu().int().contiguous()
    name = hashlib.sha256(wav.stem.encode()).hexdigest() + ".safetensors"
    stage = profiles_dir / ".new-profile"
    save_file({"speaker_embedding": embedding, "ref_code": codes}, stage)
    stage.chmod(0o644)
    os.replace(stage, profiles_dir / name)
    voices[wav.stem] = {
        "name": wav.stem,
        "file": name,
        "sha256": digest(profiles_dir / name),
        "mode": "icl",
        "embedding_dim": embedding.numel(),
        "ref_code_length": codes.shape[0],
        "ref_text": text,
    }
    print(f"Encoded {number}/{len(wavs)}: {wav.stem}", flush=True)

# Publish last. An interrupted run cannot pass the profile checks above.
manifest = {
    **identity,
    "hidden_size": model.model.config.talker_config.hidden_size,
    "voices": voices,
}
stage = profiles_dir / ".new-manifest"
stage.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
stage.chmod(0o644)
os.replace(stage, manifest_path)
profiles_dir.chmod(0o755)
prune_profiles()
PY

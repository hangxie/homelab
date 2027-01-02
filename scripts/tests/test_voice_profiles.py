"""Exercise the TTS init container's cache checks without a GPU or real voices."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ENCODER = Path(__file__).resolve().parents[2] / "gitops/workloads/speech/ray-tts/manifests/encode-voices.sh"


class VoiceProfilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.model, self.refs, self.cache = (root / part for part in ("model", "refs", "cache"))
        for directory in (self.model, self.refs, self.cache):
            directory.mkdir()
        # Stop at the boundary between cache validation and model loading.
        (root / "torch.py").write_text("raise SystemExit('loading encoder')")
        self.env = dict(PATH=os.environ["PATH"], ENCODER_IMAGE="test:1", MODEL_DIR=str(self.model), VOICES_DIR=str(self.refs),
                        PROFILES_DIR=str(self.cache), PYTHONPATH=str(root))
        self.weight = self.model / "model.safetensors"
        self.weight.write_bytes(b"model")
        self.wav = self.refs / "test.wav"
        self.wav.write_bytes(b"audio")
        self.wav.with_suffix(".txt").write_text("hello")
        self.profile = self.cache / (hashlib.sha256(b"test").hexdigest() + ".safetensors")
        self.profile.write_bytes(b"profile")
        self.manifest = self.cache / "custom_voice_manifest.json"
        self.manifest.write_text(json.dumps({
            "schema_version": 1,
            "model_type": "qwen3_tts",
            "encoder_sha256": hashlib.sha256(ENCODER.read_bytes()).hexdigest(),
            "encoder_image": self.env["ENCODER_IMAGE"],
            "model": str(self.model),
            "weights": {self.weight.name: self.weight.stat().st_mtime_ns},
            "sources": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.refs.iterdir()},
            "voices": {"test": {"file": self.profile.name, "sha256": hashlib.sha256(b"profile").hexdigest()}},
        }))

    def run_encoder(self):
        return subprocess.run(["bash", str(ENCODER)], env=self.env, text=True, capture_output=True)

    def test_verified_cache_skips_encoding(self):
        result = self.run_encoder()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Reusing 1", result.stdout)

    def test_missing_or_corrupt_files_and_changed_inputs_rebuild(self):
        for path in (self.manifest, self.profile, self.wav, self.wav.with_suffix(".txt")):
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(b"changed")
                self.assertIn("loading encoder", self.run_encoder().stderr)
                path.write_bytes(original)
        os.utime(self.weight, (1, 1))
        self.assertIn("loading encoder", self.run_encoder().stderr)

    def test_missing_profile_rebuilds(self):
        self.profile.unlink()
        self.assertIn("loading encoder", self.run_encoder().stderr)

    def test_unpaired_reference_fails_before_model_load(self):
        self.wav.with_suffix(".txt").unlink()
        result = self.run_encoder()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("one transcript per voice", result.stderr)

    def test_schema_script_and_image_changes_invalidate_profiles(self):
        original = json.loads(self.manifest.read_text())
        for key in ("schema_version", "encoder_sha256", "encoder_image"):
            with self.subTest(key=key):
                self.manifest.write_text(json.dumps({**original, key: "old"}))
                self.assertIn("loading encoder", self.run_encoder().stderr)

    def test_empty_last_transcript_preserves_cache(self):
        (self.refs / "zzz.wav").write_bytes(b"audio")
        (self.refs / "zzz.txt").write_text("   \n")
        result = self.run_encoder()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("zzz.wav has no transcript", result.stderr)
        self.assertEqual(self.profile.read_bytes(), b"profile")

    def test_prune_only_unreferenced_generated_profiles_after_verification(self):
        orphan = self.cache / ("a" * 64 + ".safetensors")
        other = self.cache / "unrelated.safetensors"
        orphan.touch()
        other.touch()
        self.profile.write_bytes(b"corrupt")
        self.assertNotEqual(self.run_encoder().returncode, 0)
        self.assertTrue(orphan.exists())
        self.profile.write_bytes(b"profile")
        self.assertEqual(self.run_encoder().returncode, 0)
        self.assertFalse(orphan.exists())
        self.assertTrue(self.profile.exists())
        self.assertTrue(other.exists())

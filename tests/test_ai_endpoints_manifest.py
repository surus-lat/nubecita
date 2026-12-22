#!/usr/bin/env python3
"""Tests del manifiesto/helper de AI endpoints (sin Docker ni red)."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ai_endpoints as ae


class TestManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "artifacts").mkdir()
        (self.root / "artifacts" / "llama.tar").write_bytes(b"fake image")
        self.valid = {
            "id": "llama-cpp-qwen",
            "name": "Qwen en llama.cpp",
            "description": "Endpoint OpenAI-compatible",
            "image": "nubecita/llama-cpp-qwen:0.1",
            "engine": "llama.cpp",
            "model": "Qwen/Qwen2.5-7B-Instruct",
            "api": "responses",
            "port": 8080,
            "health_path": "/health",
            "artifact": "artifacts/llama.tar",
            "sha256": "b" * 64,
            "resources": {"cpu": 8, "ram_mb": 16384, "disk_gb": 30,
                          "gpu": 1, "gpu_model": "RTX A5000", "vram_mb": 16000},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def write_manifest(self, data):
        (self.root / "manifest.json").write_text(json.dumps(data))

    def test_load_catalog_and_public_shape(self):
        self.write_manifest({"images": [self.valid]})
        reg = ae.ImageRegistry.load(self.root)
        spec = reg.get("llama-cpp-qwen")
        self.assertEqual(spec.engine, "llama.cpp")
        self.assertEqual(spec.gpu, 1)
        self.assertEqual(spec.artifact_path(self.root).read_bytes(), b"fake image")
        pub = reg.public()[0]
        self.assertNotIn("artifact", pub)
        self.assertNotIn("sha256", pub)
        self.assertEqual(pub["resources"]["ram_mb"], 16384)

    def test_per_image_manifest_is_supported(self):
        d = self.root / "qwen"
        d.mkdir()
        (d / "manifest.json").write_text(json.dumps(self.valid))
        reg = ae.ImageRegistry.load(self.root)
        self.assertEqual(reg.get("llama-cpp-qwen").source, str(d / "manifest.json"))

    def test_missing_registry_is_empty_catalog(self):
        reg = ae.ImageRegistry.load(self.root / "does-not-exist")
        self.assertEqual(reg.public(), [])

    def test_rejects_duplicate_ids_and_bad_api(self):
        self.write_manifest({"images": [self.valid, self.valid]})
        with self.assertRaisesRegex(ae.ManifestError, "duplicado"):
            ae.ImageRegistry.load(self.root)
        bad = dict(self.valid, api="completions")
        self.write_manifest({"images": [bad]})
        with self.assertRaisesRegex(ae.ManifestError, "no soportada"):
            ae.ImageRegistry.load(self.root)

    def test_chat_completions_alias_is_normalized(self):
        self.write_manifest({"images": [dict(self.valid, api="chat_completions")]})
        reg = ae.ImageRegistry.load(self.root)
        self.assertEqual(reg.get("llama-cpp-qwen").api, "openai")

    def test_rejects_artifact_escape(self):
        self.write_manifest({"images": [dict(self.valid, artifact="../outside.tar")]})
        with self.assertRaisesRegex(ae.ManifestError, "dentro del registry"):
            ae.ImageRegistry.load(self.root)

    def test_api_key_is_opaque_and_constant_time_check(self):
        key = ae.new_api_key()
        self.assertTrue(key.startswith("nbai_"))
        self.assertNotIn("qwen", key)
        h = ae.hash_api_key(key)
        self.assertTrue(ae.api_key_matches(key, h))
        self.assertFalse(ae.api_key_matches("nbai_wrong", h))
        self.assertEqual(h, hashlib.sha256(key.encode()).hexdigest())

    def test_urls_and_host_resolution(self):
        self.assertEqual(
            ae.endpoint_public_url("nubecita.lat", "Acme_Org", "qwen-1"),
            "https://acme-org.nubecita.lat/ai/v1",
        )
        self.assertEqual(
            ae.endpoint_hostname({"host": "acme.nubecita.lat"}, "nubecita.lat"),
            "acme",
        )
        self.assertIsNone(ae.endpoint_hostname({"host": "deep.acme.nubecita.lat"}, "nubecita.lat"))
        self.assertIsNone(ae.endpoint_hostname({"host": "evil.com"}, "nubecita.lat"))

    def test_name_validation(self):
        self.assertEqual(ae.validate_endpoint_name("qwen-prod"), "qwen-prod")
        with self.assertRaises(ValueError):
            ae.validate_endpoint_name("-bad")
        with self.assertRaises(ValueError):
            ae.validate_endpoint_name("BAD_NAME")
        generated = ae.default_endpoint_name("llama-cpp-qwen", "a1b2c3")
        self.assertTrue(generated.endswith("-a1b2c3"))
        self.assertLessEqual(len(generated), 42)


if __name__ == "__main__":
    unittest.main()
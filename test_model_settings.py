import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from model_settings import validate_model, atomic_json, load_model


class ModelSettingsTests(unittest.TestCase):
    def test_empty_endpoint_uses_provider_default(self):
        from model_client import create_model_client
        with patch.dict(os.environ, {"OFFLINE_MODEL_KEY": "offline-test-only"}), patch("openai.OpenAI") as factory:
            create_model_client("deepseek", "", "OFFLINE_MODEL_KEY")
            self.assertEqual(factory.call_args.kwargs["base_url"], "https://api.deepseek.com")
        with patch.dict(os.environ, {"OFFLINE_MODEL_KEY": "offline-test-only"}), patch("anthropic.Anthropic") as factory:
            create_model_client("anthropic", "", "OFFLINE_MODEL_KEY")
            self.assertNotIn("base_url", factory.call_args.kwargs)

    def test_profile_roundtrip_and_invalid_secret_url(self):
        valid = {"provider": "openai-compatible", "model": "fixture", "base_url": "http://127.0.0.1:11434/v1", "api_key_env": "LOCAL_MODEL_KEY"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.json"
            atomic_json(path, validate_model(valid))
            self.assertEqual(load_model(path), valid)
        for url in ("file:///etc/private", "https://user:password@example.invalid", "https://example.invalid/?token=x", "https://example.invalid/#secret", "https://example.invalid\\escape"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_model({**valid, "base_url": url})
        for key in ("sk-fixture-secret", "invalid key", ""):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_model({**valid, "api_key_env": key})
        with self.assertRaises(ValueError):
            validate_model({**valid, "api_key": "must-not-save"})


if __name__ == "__main__":
    unittest.main()

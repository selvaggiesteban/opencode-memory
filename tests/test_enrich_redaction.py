from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from ocmem.enrich.config import EnrichConfig
from ocmem.enrich.contract import FICHA_SCHEMA, SYSTEM_PROMPT
from ocmem.enrich.digest import DigestBuilder
from ocmem.enrich.ficha import FichaGenerator
from ocmem.enrich.pipeline import EnrichmentRunner
from ocmem.enrich.pilot import SessionCandidate
from ocmem.enrich.providers import (
    MockProvider,
    NetworkDisabledError,
    OpenAICompatibleProvider,
    ProviderRequest,
    RedactingProvider,
)
from ocmem.enrich.redaction import SecretRedactor, redact_text
from ocmem.enrich.store import EnrichmentStore
from test_enrich_common import MemoryFixture


class RedactionTests(unittest.TestCase):
    def test_fallback_redacts_common_secret_shapes(self) -> None:
        secrets = [
            "sk-live_123456789abcdef",
            "ghp_12345678901234567890",
            "xoxb-1234567890-abcdef",
            "eyJabcdefghijk.abcdefghijk.abcdefghijk",
            "postgres://user:superpass@db.internal/memory",
            "password=supersecret",
            "AKIA1234567890ABCDEF",
        ]
        for secret in secrets:
            with self.subTest(secret=secret):
                result = redact_text(f"before {secret} after")
                self.assertNotIn(secret, result.text)
                self.assertIn("«SECRETO:", result.text)
                self.assertTrue(result.events)

    def test_prefixed_dotenv_credentials_are_redacted(self) -> None:
        raw = 'OPENAI_API_KEY="abcdefghijkl123456" AWS_SECRET_ACCESS_KEY=abcdefghijklmnopqrstuvwxyz'
        result = redact_text(raw)
        self.assertNotIn("abcdefghijkl123456", result.text)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", result.text)
        self.assertIn("OPENAI_API_KEY=\"«SECRETO:", result.text)
        SecretRedactor(False).assert_safe(result.text)

    def test_json_serialized_credentials_are_redacted(self) -> None:
        raw = '{"password":"supersecret", "api_key": "abcdefghijkl123456"}'
        result = redact_text(raw)
        self.assertNotIn("supersecret", result.text)
        self.assertNotIn("abcdefghijkl123456", result.text)
        SecretRedactor(False).assert_safe(result.text)

    def test_secret_never_reaches_mock_provider(self) -> None:
        raw_secret = "sk-live_123456789abcdef"
        request = ProviderRequest(
            model="mock-offline",
            messages=[{"role": "user", "content": f"Config api_key={raw_secret} password=supersecret"}],
            max_output_tokens=100,
        )
        mock = MockProvider([json.dumps({"ok": True})])
        # This test only checks the barrier; the response does not need to be a card.
        RedactingProvider(mock, SecretRedactor(False)).complete(request)
        outgoing = json.dumps(mock.requests[0].messages, ensure_ascii=False)
        self.assertNotIn(raw_secret, outgoing)
        self.assertNotIn("supersecret", outgoing)
        self.assertIn("«SECRETO:", outgoing)

    def test_secret_in_digest_never_reaches_mock_or_working_insights(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fixture = MemoryFixture(Path(directory) / "source.db")
            secret = "sk-live_123456789abcdef"
            fixture.connection.execute(
                "UPDATE message SET text = ? WHERE id = 'msg_u1'",
                (f"I need to fix the gallery. api_key={secret}",),
            )
            fixture.connection.commit()
            config = EnrichConfig(models={"mock-offline": {"input_usd_per_million": 0, "output_usd_per_million": 0}})
            mock = MockProvider()
            store = EnrichmentStore(fixture.connection, clock=lambda: 1234)
            runner = EnrichmentRunner(
                fixture.connection,
                config,
                provider=mock,
                store=store,
                redactor=SecretRedactor(False),
            )
            candidate = SessionCandidate(
                id="ses_a", workspace_id="personal", title="Fix the gallery", project_id="project-a",
                model="model-a", parent_id=None, msg_count=4, part_count=3, tenant_metodo="proyecto", content_hash=None,
            )
            summary = runner.run([candidate], model="mock-offline", dry_run=False, max_cost_usd=0)
            self.assertEqual(1, summary["saved"])
            outgoing = json.dumps([request.messages for request in mock.requests], ensure_ascii=False)
            self.assertNotIn(secret, outgoing)
            self.assertIn("«SECRETO:", outgoing)
            self.assertGreater(fixture.connection.execute("SELECT COUNT(*) FROM redaction_log").fetchone()[0], 0)
            fixture.close()

    def test_openai_adapter_is_network_blocked_by_default(self) -> None:
        provider = OpenAICompatibleProvider(model="gpt-4o-mini")
        request = ProviderRequest(model="gpt-4o-mini", messages=[], max_output_tokens=1)
        with patch.dict(os.environ, {"OCMEM_ENRICH_ALLOW_NETWORK": "0", "OCMEM_OPENAI_API_KEY": "not-used"}, clear=False):
            with patch("urllib.request.urlopen") as urlopen:
                with self.assertRaises(NetworkDisabledError):
                    provider.complete(request)
                urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()

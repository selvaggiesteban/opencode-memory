from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from ocmem.enrich.config import DigestConfig
from ocmem.enrich.digest import DigestBuilder, build_evidence_index, compute_session_content_hash, estimate_tokens
from ocmem.enrich.redaction import SecretRedactor
from test_enrich_common import MemoryFixture


class DigestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.fixture = MemoryFixture(Path(self.temporary.name) / "fixture.db")

    def tearDown(self) -> None:
        self.fixture.close()
        self.temporary.cleanup()

    def builder(self, config: DigestConfig | None = None) -> DigestBuilder:
        return DigestBuilder(self.fixture.connection, config, SecretRedactor(False))

    def test_contains_required_sections_and_exact_evidence(self) -> None:
        digest = self.builder().build("ses_a")
        self.assertEqual("ses_a", digest["session_id"])
        self.assertEqual("personal", digest["workspace_id"])
        self.assertEqual("Fix the gallery", digest["session"]["title"])
        self.assertEqual("Project A", digest["session"]["project"])
        self.assertEqual(1000, digest["session"]["time_created"])
        self.assertEqual("model-a", digest["session"]["model"])
        self.assertEqual(2, len(digest["user_prompts"]))
        self.assertEqual(2, len(digest["assistant_last"]))
        self.assertEqual("python -m pytest", digest["commands"][0]["command"])
        self.assertEqual("src/gallery.py", digest["files"][0]["path"])
        self.assertTrue(any("the gallery ended up empty" in item["text"] for item in digest["errors"]))
        self.assertTrue(any("TODO verify mobile" in item["text"] for item in digest["todos"]))
        index = build_evidence_index(digest)
        self.assertIn("msg_u1", index)
        self.assertTrue(any("I need to fix" in text for text in index["msg_u1"]))
        self.assertLessEqual(estimate_tokens(digest), digest["budget"]["max_tokens"])

    def test_budget_and_truncation_are_deterministic(self) -> None:
        self.fixture.connection.execute(
            "UPDATE message SET text = ? WHERE id = 'msg_u1'", ("I need to fix the gallery. " + "data " * 3000,)
        )
        self.fixture.connection.commit()
        config = DigestConfig(max_tokens=600, first_prompt_tokens=800, max_latest_messages=6)
        first = self.builder(config).build("ses_a")
        second = self.builder(config).build("ses_a")
        self.assertEqual(first, second)
        self.assertLessEqual(estimate_tokens(first), 600)
        self.assertTrue(first["user_prompts"][0]["truncated"] or first["budget"]["truncated_for_budget"])
        self.assertTrue(first["budget"]["omitted"] or first["budget"]["truncated_for_budget"])

    def test_empty_canonical_tables_degrade_with_clear_warning(self) -> None:
        self.fixture.add_session("ses_empty", msg_count=5)
        self.fixture.connection.commit()
        digest = self.builder().build("ses_empty")
        self.assertEqual("degraded", digest["status"])
        self.assertTrue(any("Phase 2 incomplete" in warning for warning in digest["warnings"]))
        self.assertFalse(build_evidence_index(digest))

    def test_child_sessions_from_other_tenant_are_not_included(self) -> None:
        self.fixture.add_session("child_personal", parent_id="ses_a", title="Hija personal")
        self.fixture.add_session("child_client", "client:a", parent_id="ses_a", title="Hija cliente")
        self.fixture.connection.commit()
        digest = self.builder().build("ses_a")
        children = {child["session_id"] for child in digest["children"]}
        self.assertIn("child_personal", children)
        self.assertNotIn("child_client", children)

    def test_content_hash_is_repeatable(self) -> None:
        first = compute_session_content_hash(self.fixture.connection, "ses_a")
        second = compute_session_content_hash(self.fixture.connection, "ses_a")
        self.assertEqual(first, second)
        self.assertEqual(64, len(first))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from ocmem.enrich.config import GenerationConfig
from ocmem.enrich.contract import (
    FichaValidationError,
    decode_json_object,
    validate_ficha,
    validate_schema,
)
from ocmem.enrich.digest import DigestBuilder
from ocmem.enrich.ficha import FichaGenerator
from ocmem.enrich.providers import MockProvider
from ocmem.enrich.redaction import SecretRedactor
from test_enrich_common import MemoryFixture, valid_ficha


class ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.fixture = MemoryFixture(Path(self.temporary.name) / "fixture.db")
        self.digest = DigestBuilder(
            self.fixture.connection, redactor=SecretRedactor(False)
        ).build("ses_a")
        self.workspaces = {
            "ses_a": "personal",
            "ses_same": "personal",
            "ses_other": "client:a",
            "ses_other_b": "client:b",
        }

    def tearDown(self) -> None:
        self.fixture.close()
        self.temporary.cleanup()

    def assert_invalid(self, ficha: dict, fragment: str) -> None:
        with self.assertRaises(FichaValidationError) as caught:
            validate_ficha(ficha, self.digest, self.workspaces)
        self.assertIn(fragment, str(caught.exception))

    def test_complete_contract_is_valid(self) -> None:
        value = valid_ficha()
        self.assertEqual([], validate_schema(value))
        self.assertIs(value, validate_ficha(value, self.digest, self.workspaces))

    def test_schema_rejects_additional_properties_and_missing_evidence(self) -> None:
        value = valid_ficha()
        value["unexpected_field"] = "no"
        self.assertTrue(any("additional property" in error for error in validate_schema(value)))
        value = valid_ficha()
        del value["decisiones"][0]["evidencia"]
        self.assertTrue(any("missing property evidencia" in error for error in validate_schema(value)))

    def test_rejects_nonexistent_message_and_inexact_quote(self) -> None:
        value = copy.deepcopy(valid_ficha())
        value["objetivo"]["evidencia"]["message_id"] = "msg_missing"
        self.assert_invalid(value, "message_id does not exist")
        value = copy.deepcopy(valid_ficha())
        value["objetivo"]["evidencia"]["quote"] = "a quote that does not appear"
        self.assert_invalid(value, "not an exact substring")

    def test_rejects_cross_workspace_evidence(self) -> None:
        value = copy.deepcopy(valid_ficha())
        value["objetivo"]["evidencia"]["workspace_id"] = "client:a"
        self.assert_invalid(value, "another session or workspace")
        value = copy.deepcopy(valid_ficha())
        value["workspace_id"] = "client:a"
        self.assert_invalid(value, "tenant mismatch")

    def test_rejects_cross_tenant_or_nonexistent_relation(self) -> None:
        value = copy.deepcopy(valid_ficha())
        value["relacionadas"] = [
            {
                "session_id": "ses_other",
                "workspace_id": "client:a",
                "motivo": "Must not cross",
                "evidencia": value["objetivo"]["evidencia"],
                "confianza": 0.9,
            }
        ]
        self.assert_invalid(value, "cross-workspace relationship")
        value["relacionadas"][0].update(session_id="ses_missing", workspace_id="personal")
        self.assert_invalid(value, "does not exist")

    def test_same_tenant_internal_relation_is_valid(self) -> None:
        value = copy.deepcopy(valid_ficha())
        value["relacionadas"] = [
            {
                "session_id": "ses_same",
                "workspace_id": "personal",
                "motivo": "Same component",
                "evidencia": value["objetivo"]["evidencia"],
                "confianza": 0.8,
            }
        ]
        self.assertIs(value, validate_ficha(value, self.digest, self.workspaces))

    def test_invalid_json_gets_exactly_one_repair(self) -> None:
        valid = valid_ficha()
        mock = MockProvider(["no es json", json.dumps(valid, ensure_ascii=False)])
        generator = FichaGenerator(
            mock,
            model="mock-offline",
            generation=GenerationConfig(max_json_repairs=1),
        )
        result = generator.generate(self.digest, self.workspaces)
        self.assertEqual(2, result.attempts)
        self.assertEqual(2, len(mock.requests))
        self.assertEqual(valid, result.ficha)

    def test_two_invalid_json_responses_are_rejected_without_third_call(self) -> None:
        mock = MockProvider(["invalid one", "invalid two", json.dumps(valid_ficha())])
        generator = FichaGenerator(
            mock,
            model="mock-offline",
            generation=GenerationConfig(max_json_repairs=1),
        )
        with self.assertRaises(FichaValidationError):
            generator.generate(self.digest, self.workspaces)
        self.assertEqual(2, len(mock.requests))

    def test_bad_evidence_is_not_repaired_at_extra_cost(self) -> None:
        invalid = copy.deepcopy(valid_ficha())
        invalid["objetivo"]["evidencia"]["message_id"] = "msg_missing"
        mock = MockProvider([json.dumps(invalid), json.dumps(valid_ficha())])
        generator = FichaGenerator(mock, model="mock-offline")
        with self.assertRaises(FichaValidationError):
            generator.generate(self.digest, self.workspaces)
        self.assertEqual(1, len(mock.requests))

    def test_decoder_rejects_non_finite_numbers_and_duplicate_keys(self) -> None:
        with self.assertRaises(ValueError):
            decode_json_object('{"confianza": NaN}')
        with self.assertRaises(ValueError):
            decode_json_object('{"session_id": "a", "session_id": "b"}')

    def test_decoder_only_accepts_object_or_complete_fence(self) -> None:
        value = valid_ficha()
        fenced = "```json\n" + json.dumps(value) + "\n```"
        self.assertEqual(value, decode_json_object(fenced))
        with self.assertRaises(ValueError):
            decode_json_object("prefijo " + json.dumps(value))
        with self.assertRaises(ValueError):
            decode_json_object("[]")


if __name__ == "__main__":
    unittest.main()

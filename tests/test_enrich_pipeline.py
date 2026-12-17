from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from ocmem.enrich.config import EnrichConfig
from ocmem.enrich.ficha import GenerationResult
from ocmem.enrich.pipeline import EnrichmentRunner
from ocmem.enrich.pilot import SessionCandidate, load_candidates, select_pilot
from ocmem.enrich.providers import MockProvider
from ocmem.enrich.redaction import SecretRedactor
from ocmem.enrich.store import EnrichmentStore, TenantIsolationError
from test_enrich_common import MemoryFixture, generation_result, valid_ficha


def config(model: str = "mock-offline", rate: float = 0.0) -> EnrichConfig:
    return EnrichConfig(
        model=model,
        models={model: {"input_usd_per_million": rate, "output_usd_per_million": rate * 4}},
    )


def candidate(session_id: str = "ses_a", workspace: str = "personal", messages: int = 4) -> SessionCandidate:
    return SessionCandidate(
        id=session_id,
        workspace_id=workspace,
        title="Test session",
        project_id="project-a",
        model="model-a",
        parent_id=None,
        msg_count=messages,
        part_count=3,
        tenant_metodo="proyecto",
        content_hash=None,
    )


def change_tenant(value: dict, session_id: str, workspace_id: str, message_id: str) -> dict:
    value = copy.deepcopy(value)
    value["session_id"] = session_id
    value["workspace_id"] = workspace_id

    def visit(node) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                if key == "evidencia":
                    child["session_id"] = session_id
                    child["workspace_id"] = workspace_id
                    child["message_id"] = message_id
                else:
                    visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(value)
    return value


class PersistenceAndPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.fixture = MemoryFixture(Path(self.temporary.name) / "fixture.db")

    def tearDown(self) -> None:
        self.fixture.close()
        self.temporary.cleanup()

    def runner(self, mock: MockProvider, store: EnrichmentStore | None, cfg: EnrichConfig | None = None) -> EnrichmentRunner:
        return EnrichmentRunner(
            self.fixture.connection,
            cfg or config(),
            provider=mock,
            store=store,
            redactor=SecretRedactor(False),
        )

    def test_persistence_is_idempotent_and_preserves_manual_insight(self) -> None:
        self.fixture.connection.execute(
            "INSERT INTO insight(id, workspace_id, kind, title, body, origin) "
            "VALUES (999, 'personal', 'decision', 'Manual decision', 'Do not touch', 'manual')"
        )
        self.fixture.connection.execute(
            "INSERT INTO session_insight(insight_id, session_id, message_id, quote) "
            "VALUES (999, 'ses_a', 'msg_u1', 'cita manual')"
        )
        self.fixture.connection.commit()
        mock = MockProvider([json.dumps(valid_ficha(), ensure_ascii=False)])
        store = EnrichmentStore(self.fixture.connection, clock=lambda: 123456)
        first = self.runner(mock, store).run([candidate()], model="mock-offline", dry_run=False, max_cost_usd=0)
        self.assertEqual(1, first["saved"])
        self.assertEqual(7, self.fixture.connection.execute("SELECT COUNT(*) FROM insight WHERE origin='llm'").fetchone()[0])
        self.assertEqual(1, self.fixture.connection.execute("SELECT COUNT(*) FROM artifact").fetchone()[0])
        before = self.fixture.connection.execute(
            "SELECT id, title, body, origin FROM insight WHERE id = 999"
        ).fetchone()
        session_after_first = self.fixture.connection.execute(
            "SELECT content_hash, enriched_at, enrich_model, enrich_version FROM session WHERE id='ses_a'"
        ).fetchone()
        self.assertEqual(123456, session_after_first["enriched_at"])
        self.assertEqual("mock-offline", session_after_first["enrich_model"])
        self.assertEqual(1, session_after_first["enrich_version"])

        second = self.runner(mock, store).run([candidate()], model="mock-offline", dry_run=False, max_cost_usd=0)
        self.assertEqual(1, second["cached"])
        self.assertEqual(1, len(mock.requests), "la segunda corrida no debe llamar al provider")
        self.assertEqual(7, self.fixture.connection.execute("SELECT COUNT(*) FROM insight WHERE origin='llm'").fetchone()[0])
        self.assertEqual(tuple(before), tuple(self.fixture.connection.execute(
            "SELECT id, title, body, origin FROM insight WHERE id = 999"
        ).fetchone()))
        self.assertEqual("cita manual", self.fixture.connection.execute(
            "SELECT quote FROM session_insight WHERE insight_id=999"
        ).fetchone()[0])

    def test_artifacts_are_never_shared_across_tenants(self) -> None:
        self.fixture.add_message("msg_other", "ses_other", 1, "user", "I need to fix client A's gallery.")
        self.fixture.connection.commit()
        store = EnrichmentStore(self.fixture.connection, clock=lambda: 100)
        first = valid_ficha()
        store.save(
            session_id="ses_a", workspace_id="personal", content_hash="hash-a", cache_key="cache-a",
            enrich_version=1, generation=generation_result(first),
        )
        second = change_tenant(valid_ficha(), "ses_other", "client:a", "msg_other")
        store.save(
            session_id="ses_other", workspace_id="client:a", content_hash="hash-b", cache_key="cache-b",
            enrich_version=1, generation=generation_result(second),
        )
        rows = self.fixture.connection.execute("SELECT workspace_id, hash FROM artifact ORDER BY id").fetchall()
        self.assertEqual(2, len(rows))
        self.assertEqual({"personal", "client:a"}, {row["workspace_id"] for row in rows})
        self.assertNotEqual(rows[0]["hash"], rows[1]["hash"])
        self.assertEqual(14, self.fixture.connection.execute("SELECT COUNT(*) FROM insight WHERE origin='llm'").fetchone()[0])
        self.assertEqual(0, self.fixture.connection.execute(
            "SELECT COUNT(*) FROM insight WHERE workspace_id NOT IN ('personal', 'client:a')"
        ).fetchone()[0])

    def test_store_rejects_session_workspace_mismatch(self) -> None:
        store = EnrichmentStore(self.fixture.connection)
        invalid = change_tenant(valid_ficha(), "ses_a", "client:a", "msg_u1")
        with self.assertRaises(TenantIsolationError):
            store.save(
                session_id="ses_a", workspace_id="personal", content_hash="hash", cache_key="cache",
                enrich_version=1, generation=generation_result(invalid),
            )

    def test_dry_run_does_not_call_provider_or_write(self) -> None:
        mock = MockProvider()
        self.fixture.connection.execute("PRAGMA query_only = ON")
        summary = self.runner(mock, None).run([candidate()], model="mock-offline", dry_run=True, max_cost_usd=0)
        self.assertEqual("planned", summary["results"][0]["status"])
        self.assertEqual(0, len(mock.requests))
        self.assertIsNone(self.fixture.connection.execute(
            "SELECT enriched_at FROM session WHERE id='ses_a'"
        ).fetchone()[0])

    def test_empty_phase2_tables_skip_without_provider(self) -> None:
        self.fixture.add_session("ses_empty", msg_count=5)
        self.fixture.connection.commit()
        mock = MockProvider()
        store = EnrichmentStore(self.fixture.connection)
        summary = self.runner(mock, store).run(
            [candidate("ses_empty", messages=5)], model="mock-offline", dry_run=False, max_cost_usd=0
        )
        self.assertEqual("skipped", summary["results"][0]["status"])
        self.assertIn("no evidence", summary["results"][0]["reason"])
        self.assertEqual(0, len(mock.requests))

    def test_cost_cap_blocks_before_provider(self) -> None:
        mock = MockProvider([json.dumps(valid_ficha())])
        store = EnrichmentStore(self.fixture.connection)
        summary = self.runner(mock, store, config("paid-model", 1.0)).run(
            [candidate()], model="paid-model", dry_run=False, max_cost_usd=0
        )
        self.assertEqual("skipped", summary["results"][0]["status"])
        self.assertIn("max_cost_usd", summary["results"][0]["reason"])
        self.assertEqual(0, len(mock.requests))
        self.assertGreater(summary["estimated_input_tokens"], 0)
        self.assertGreater(summary["estimated_cost_usd"], 0)

    def test_failed_repair_still_consumes_budget_reservation(self) -> None:
        mock = MockProvider(["invalid json one", "invalid json two", json.dumps(valid_ficha())])
        store = EnrichmentStore(self.fixture.connection)
        cfg = config("paid-model", 1.0)
        planning = self.runner(MockProvider(), None, cfg).run(
            [candidate()], model="paid-model", dry_run=True, max_cost_usd=1000
        )
        worst = planning["results"][0]["worst_case_cost_usd"]
        summary = self.runner(mock, store, cfg).run(
            [candidate(), candidate()], model="paid-model", dry_run=False, max_cost_usd=worst * 1.5
        )
        self.assertEqual(1, summary["errors"])
        self.assertEqual(1, summary["skipped"])
        self.assertIn("max_cost_usd", summary["results"][1]["reason"])
        self.assertEqual(2, len(mock.requests))

    def test_cache_supports_provider_specific_model_alias(self) -> None:
        store = EnrichmentStore(self.fixture.connection, clock=lambda: 100)
        generated = generation_result(valid_ficha(), model="gpt-4o-mini-2024-07-18")
        generated = GenerationResult(
            ficha=generated.ficha, raw_text=generated.raw_text, model=generated.model,
            attempts=1, input_tokens=100, output_tokens=200, cost_usd=0.01,
            requested_model="gpt-4o-mini",
        )
        store.save(
            session_id="ses_a", workspace_id="personal", content_hash="hash", cache_key="cache",
            enrich_version=1, generation=generated,
        )
        self.assertTrue(store.is_cached(
            "ses_a", cache_key="cache", content_hash="hash", model="gpt-4o-mini", enrich_version=1
        ))
        self.assertEqual("gpt-4o-mini-2024-07-18", self.fixture.connection.execute(
            "SELECT enrich_model FROM session WHERE id='ses_a'"
        ).fetchone()[0])

    def test_pilot_is_diverse_and_excludes_review(self) -> None:
        for index in range(30):
            workspace = ("personal", "client:a", "client:b")[index % 3]
            self.fixture.add_session(
                f"ses_pilot_{index:02d}", workspace,
                msg_count=(4, 12, 45, 150)[index % 4],
                model=("model-a", "model-b")[index % 2],
                parent_id="ses_a" if index % 2 else None,
            )
        self.fixture.add_session("ses_review", msg_count=100, tenant_metodo="revision")
        self.fixture.connection.commit()
        candidates = load_candidates(self.fixture.connection)
        selected = select_pilot(candidates, size=10)
        self.assertEqual(10, len(selected))
        self.assertEqual(10, len({item.id for item in selected}))
        self.assertNotIn("ses_review", {item.id for item in selected})
        self.assertIn("personal", {item.workspace_id for item in selected})
        self.assertEqual({"personal", "client:a", "client:b"}, {item.workspace_id for item in selected})
        self.assertGreaterEqual(len({item.size_bucket for item in selected}), 3)
        self.assertEqual({"principal", "subagent"}, {item.session_type for item in selected})

    def test_cli_dry_run_leaves_source_and_work_paths_untouched(self) -> None:
        work = Path(self.temporary.name) / "agent-work" / "memory.enrich.db"
        before = hashlib.sha256(self.fixture.path.read_bytes()).hexdigest()
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        process = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "enriquecer.py"),
                "--db", str(self.fixture.path),
                "--work-db", str(work),
                "--dry-run",
                "--only", "ses_a",
                "--model", "mock-offline",
                "--max-cost-usd", "0",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(0, process.returncode, process.stderr)
        payload = json.loads(process.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertEqual("planned", payload["results"][0]["status"])
        self.assertFalse(work.exists())
        self.assertEqual(before, hashlib.sha256(self.fixture.path.read_bytes()).hexdigest())

    def test_cli_mock_persists_only_in_work_copy(self) -> None:
        work = Path(self.temporary.name) / "agent-work" / "memory.enrich.db"
        fichas = Path(self.temporary.name) / "agent-work" / "fichas"
        before = hashlib.sha256(self.fixture.path.read_bytes()).hexdigest()
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        process = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "enriquecer.py"),
                "--db", str(self.fixture.path), "--work-db", str(work),
                "--only", "ses_a", "--provider", "mock", "--model", "mock-offline",
                "--max-cost-usd", "0", "--fichas-dir", str(fichas),
            ],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(0, process.returncode, process.stderr)
        payload = json.loads(process.stdout)
        self.assertEqual(1, payload["saved"])
        self.assertEqual("mock_offline", payload["network_calls"])
        self.assertTrue(work.is_file())
        self.assertTrue((fichas / "ses_a.json").is_file())
        self.assertTrue((fichas / "ses_a.md").is_file())
        self.assertEqual(before, hashlib.sha256(self.fixture.path.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()

"""Unit tests for workers/run_scan.py (Phase 7): source isolation and runs logging."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers import run_scan  # noqa: E402
from workers.resume import ResumeConfig  # noqa: E402
from workers.sources._common import Job  # noqa: E402


class _FakeRunStore:
    def __init__(self, tables: dict[str, list[dict]]) -> None:
        self.tables = tables
        self.runs: list[dict] = []
        self.cursor_updates: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, str, str]] = []

    def fetch_table(self, table: str, select: str) -> list[dict]:
        return self.tables.get(table, [])

    def update_channel_cursor(self, channel_id: str, last_message_id: int) -> None:
        self.cursor_updates.append((channel_id, last_message_id))

    def delete_older_than(self, table: str, column: str, cutoff_iso: str) -> None:
        self.deleted.append((table, column, cutoff_iso))

    def log_run(
        self,
        started_at: str,
        source: str,
        status: str,
        jobs_found: int = 0,
        gemini_calls: int = 0,
        error: str | None = None,
    ) -> None:
        self.runs.append(
            {
                "started_at": started_at,
                "source": source,
                "status": status,
                "jobs_found": jobs_found,
                "gemini_calls": gemini_calls,
                "error": error,
            }
        )


class TestRunScan(unittest.TestCase):
    def test_broken_source_isolated_and_logged_to_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ResumeConfig(
                gemini_api_key="test-key",
                budget_file=Path(tmp) / "budget.json",
                supabase_url="https://example.supabase.co",
                supabase_service_key="service-key",
            )
            store = _FakeRunStore(
                {
                    "resumes": [
                        {
                            "id": "r1",
                            "user_id": "u1",
                            "raw_text": "Senior Python Engineer",
                            "profile_json": {"seniority": "senior", "skills": ["Python"]},
                            "updated_at": "2026-12-14T00:00:00Z",
                        }
                    ],
                    "companies": [
                        {
                            "id": "c1",
                            "user_id": "u1",
                            "name": "BrokenCo",
                            "careers_url": "https://broken.test/jobs",
                            "ats_type": None,
                            "mode": "apply",
                        },
                        {
                            "id": "c2",
                            "user_id": "u1",
                            "name": "WorkingCo",
                            "careers_url": "https://boards.greenhouse.io/working",
                            "ats_type": "greenhouse",
                            "mode": "apply",
                        },
                    ],
                    "channels": [],
                    "settings": [{"user_id": "u1", "min_score": 70}],
                }
            )

            def fake_company_fetcher(comp_cfg):
                if comp_cfg["company"] == "BrokenCo":
                    raise RuntimeError("503 upstream failure")
                return [
                    Job(
                        source="greenhouse",
                        company="WorkingCo",
                        title="Senior Python Engineer",
                        location="Remote",
                        url="https://boards.greenhouse.io/working/jobs/1",
                        description="Python APIs",
                        posted_at="2026-12-14T10:00:00Z",
                    )
                ]

            matched_calls: list[dict] = []

            def fake_matcher(**kwargs):
                matched_calls.append(kwargs)
                return {"matches": [{"id": "m1"}], "gemini_calls": 1}

            summary = run_scan.run_scan_cycle(
                config=cfg,
                run_store=store,
                company_fetcher=fake_company_fetcher,
                matcher=fake_matcher,
            )

            self.assertEqual(summary["sources_ok"], 1)
            self.assertEqual(summary["sources_failed"], 1)
            self.assertEqual(summary["total_matches"], 1)
            self.assertEqual(len(matched_calls), 1)
            self.assertEqual(len(matched_calls[0]["jobs"]), 1)

            statuses = {r["source"]: r["status"] for r in store.runs}
            self.assertEqual(statuses["company:BrokenCo"], "error")
            self.assertEqual(statuses["company:WorkingCo"], "ok")
            self.assertEqual(statuses["match:u1"], "ok")
            broken_log = next(r for r in store.runs if r["source"] == "company:BrokenCo")
            self.assertIn("503 upstream failure", broken_log["error"])

    def test_scan_workflow_yaml_contains_required_secrets_and_schedule(self) -> None:
        yml = (ROOT / ".github" / "workflows" / "scan.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", yml)
        self.assertIn("workflow_dispatch:", yml)
        for secret in (
            "GEMINI_API_KEY",
            "SUPABASE_URL",
            "SUPABASE_SERVICE_KEY",
            "TELEGRAM_BOT_TOKEN",
            "TG_API_ID",
            "TG_API_HASH",
            "TG_SESSION",
        ):
            self.assertIn(secret, yml)

    def test_per_user_telegram_session_and_cursor_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ResumeConfig(
                gemini_api_key="test-key",
                budget_file=Path(tmp) / "budget.json",
                supabase_url="https://example.supabase.co",
                supabase_service_key="service-key",
            )
            store = _FakeRunStore(
                {
                    "resumes": [
                        {
                            "id": "r1",
                            "user_id": "u1",
                            "raw_text": "Python Engineer",
                            "profile_json": {"seniority": "senior", "skills": ["Python"]},
                            "updated_at": "2026-12-16T00:00:00Z",
                        }
                    ],
                    "companies": [],
                    "channels": [
                        {
                            "id": "ch-1",
                            "user_id": "u1",
                            "type": "telegram",
                            "handle": "@private_jobs",
                            "last_message_id": 10,
                        }
                    ],
                    "telegram_sessions": [
                        {"user_id": "u1", "session_string": "user-specific-session"}
                    ],
                    "settings": [{"user_id": "u1", "min_score": 80}],
                }
            )
            seen_sessions: list[str] = []

            def fake_tg_fetcher(tg_cfg):
                seen_sessions.append(tg_cfg["session"])
                self.assertEqual(tg_cfg["last_message_ids"]["private_jobs"], 10)
                tg_cfg["last_message_ids"]["private_jobs"] = 42
                return [
                    Job(
                        source="telegram",
                        company="Acme",
                        title="Python Engineer",
                        location="Remote",
                        url="https://t.me/private_jobs/42",
                        description="Python SQL",
                        posted_at="2026-12-16T10:00:00Z",
                    )
                ]

            summary = run_scan.run_scan_cycle(
                config=cfg,
                run_store=store,
                telegram_fetcher=fake_tg_fetcher,
                matcher=lambda **kwargs: {"matches": [{"id": "m1"}], "gemini_calls": 1},
            )
            self.assertEqual(summary["sources_ok"], 1)
            self.assertEqual(seen_sessions, ["user-specific-session"])
            self.assertEqual(store.cursor_updates, [("ch-1", 42)])

    def test_deploy_pages_workflow_excludes_backend_secrets(self) -> None:
        yml = (ROOT / ".github" / "workflows" / "deploy-app.yml").read_text(encoding="utf-8")
        self.assertIn("VITE_SUPABASE_ANON_KEY", yml)
        for forbidden in (
            "GEMINI_API_KEY",
            "SUPABASE_SERVICE_KEY",
            "TELEGRAM_BOT_TOKEN",
            "TG_API_ID",
            "TG_API_HASH",
            "TG_SESSION",
        ):
            self.assertNotIn(forbidden, yml)

    def test_prune_expired_records_enforces_seven_day_retention(self) -> None:
        from datetime import datetime, timezone

        store = _FakeRunStore({})
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        run_scan.prune_expired_records(store, retention_days=7, now_utc=now)
        self.assertEqual(
            store.deleted,
            [
                ("matches", "created_at", "2026-12-09T12:00:00Z"),
                ("jobs", "fetched_at", "2026-12-09T12:00:00Z"),
            ],
        )

    def test_scan_workflow_runs_every_15_minutes(self) -> None:
        yml = (ROOT / ".github" / "workflows" / "scan.yml").read_text(encoding="utf-8")
        self.assertIn("*/15 * * * *", yml)


if __name__ == "__main__":
    unittest.main()

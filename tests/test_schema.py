"""Static validation tests for Phase 1 Supabase schema and RLS SQL."""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "supabase" / "schema.sql"
RLS_TEST_PATH = ROOT / "tests" / "test_rls.sql"

EXPECTED_TABLES = {
    "users": ["id", "email", "telegram_chat_id"],
    "resumes": ["id", "user_id", "raw_text", "profile_json", "updated_at"],
    "companies": ["id", "user_id", "name", "careers_url", "ats_type", "mode"],
    "channels": ["id", "user_id", "type", "handle", "last_message_id"],
    "telegram_sessions": ["user_id", "session_string", "updated_at"],
    "jobs": [
        "id",
        "hash",
        "source",
        "company",
        "title",
        "location",
        "url",
        "description",
        "posted_at",
        "fetched_at",
    ],
    "matches": [
        "id",
        "user_id",
        "job_id",
        "score",
        "matched_skills",
        "missing_skills",
        "resume_edits",
        "level",
        "notified",
        "created_at",
    ],
    "settings": ["user_id", "digest_time", "timezone", "channels_enabled", "min_score"],
    "runs": ["id", "started_at", "source", "status", "jobs_found", "gemini_calls", "error"],
}


class TestSchemaSQL(unittest.TestCase):
    """Verify SPEC.md Section 4 tables, unique index, and RLS coverage."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.sql = SCHEMA_PATH.read_text(encoding="utf-8")
        cls.rls_test_sql = RLS_TEST_PATH.read_text(encoding="utf-8")

    def test_all_tables_and_columns_defined(self) -> None:
        for table, columns in EXPECTED_TABLES.items():
            pattern = rf"create table if not exists public\.{table}\s*\((.*?)\);"
            match = re.search(pattern, self.sql, flags=re.IGNORECASE | re.DOTALL)
            self.assertIsNotNone(match, f"Missing table definition: public.{table}")
            body = match.group(1)
            for col in columns:
                self.assertRegex(
                    body,
                    rf"(?m)^\s*{re.escape(col)}\b",
                    f"Missing column '{col}' in public.{table}",
                )

    def test_unique_index_on_jobs_hash(self) -> None:
        self.assertRegex(
            self.sql,
            r"create\s+unique\s+index\s+if\s+not\s+exists\s+\w+\s+on\s+public\.jobs\s*\(\s*hash\s*\)",
            "Missing unique index on public.jobs(hash)",
        )
        self.assertRegex(
            self.sql,
            r"create\s+unique\s+index\s+if\s+not\s+exists\s+\w+\s+on\s+public\.users\s*\(\s*lower\(email\)\s*\)",
            "Missing unique index on public.users(lower(email))",
        )

    def test_rls_enabled_on_every_table(self) -> None:
        for table in EXPECTED_TABLES:
            self.assertRegex(
                self.sql,
                rf"alter\s+table\s+public\.{table}\s+enable\s+row\s+level\s+security\s*;",
                f"RLS not enabled on public.{table}",
            )

    def test_user_id_policies_exist(self) -> None:
        for table in ("resumes", "companies", "channels", "telegram_sessions", "matches", "settings"):
            self.assertIn(f"on public.{table}", self.sql)
            self.assertRegex(
                self.sql,
                rf"on\s+public\.{table}[\s\S]*?auth\.uid\(\)\s*=\s*user_id",
                f"Missing auth.uid() = user_id policy on public.{table}",
            )

        self.assertRegex(
            self.sql,
            r"on\s+public\.users[\s\S]*?auth\.uid\(\)\s*=\s*id",
            "Missing auth.uid() = id policy on public.users",
        )

    def test_two_user_rls_test_script_present(self) -> None:
        self.assertIn("user_a", self.rls_test_sql)
        self.assertIn("user_b", self.rls_test_sql)
        self.assertIn("request.jwt.claims", self.rls_test_sql)
        self.assertIn("rollback;", self.rls_test_sql.lower())


if __name__ == "__main__":
    unittest.main()

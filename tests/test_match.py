"""Unit tests for workers/match.py (Phase 5)."""

from __future__ import annotations

from email.message import Message
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib import error as urllib_error

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers import match  # noqa: E402
from workers.resume import BudgetExceededError, ResumeConfig  # noqa: E402
from workers.sources._common import Job  # noqa: E402

FIXTURE_PATH = ROOT / "tests" / "fixtures" / "match_gemini_batch.json"


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_job(idx: int, title: str, desc: str, company: str = "Acme") -> Job:
    return Job(
        source="greenhouse",
        company=company,
        title=title,
        location="Remote",
        url=f"https://boards.greenhouse.io/acme/jobs/{idx}",
        description=desc,
        posted_at="2026-12-14T10:00:00Z",
    )


class TestMatchPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gemini_fixture = FIXTURE_PATH.read_bytes()
        cls.profile = {
            "_source_hash": "resume-hash-1",
            "seniority": "senior",
            "years": 6,
            "skills": ["Python", "PostgreSQL", "FastAPI", "AWS", "Docker", "Distributed Systems"],
            "titles": ["Senior Backend Engineer"],
            "domains": ["Fintech"],
            "education": [
                {
                    "degree": "B.S.",
                    "field": "Computer Science",
                    "institution": "State University",
                    "year": "2020",
                }
            ],
            "target_titles_one_level_above": ["Staff Backend Engineer"],
            "work_experience": [
                {
                    "title": "Senior Backend Engineer",
                    "company": "FinPay",
                    "duration_years": 3.5,
                    "highlights": ["Led Python APIs and ledger throughput optimization"],
                }
            ],
        }

    def test_prefilter_evaluates_all_aspects_and_tags_level_up(self) -> None:
        jobs = [
            _make_job(
                1,
                "Senior Backend Engineer",
                "5+ years experience. B.S. in Computer Science. Python PostgreSQL FastAPI AWS Docker Fintech ledger.",
            ),
            _make_job(
                2,
                "Staff Backend Engineer",
                "6+ years experience. Python Distributed Systems AWS PostgreSQL.",
            ),
            _make_job(
                3,
                "Backend Engineer",
                "12+ years experience. PhD Physics. Python Docker FastAPI.",
            ),
        ] + [
            _make_job(i, "Account Executive", "Enterprise SaaS sales quota")
            for i in range(4, 11)
        ]

        survivors = match.prefilter_jobs(jobs, self.profile, keep_ratio=0.30)
        self.assertEqual(len(survivors), 3)
        # Job 1 matches skills, work_experience ("ledger"), years (6 >= 5), and education (CS).
        self.assertEqual(survivors[0].job["title"], "Senior Backend Engineer")
        self.assertGreater(survivors[0].local_score, survivors[2].local_score)
        levels = {s.job["title"]: s.tentative_level for s in survivors}
        self.assertEqual(levels["Staff Backend Engineer"], "above")

    def test_match_pipeline_caches_by_hash_filters_min_score_and_retries_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ResumeConfig(
                gemini_api_key="test-key",
                gemini_model="gemini-2.5-flash-lite",
                gemini_daily_budget=5,
                budget_file=Path(tmp) / "budget.json",
                supabase_url="https://example.supabase.co",
                supabase_service_key="service-key",
                max_retries=1,
                base_backoff_seconds=1.0,
            )
            cache = match.ScoreCache(Path(tmp) / "score_cache.json")
            jobs = [
                _make_job(1, "Senior Backend Engineer", "Python PostgreSQL FastAPI"),
                _make_job(2, "Staff Backend Engineer", "Python Distributed Systems AWS"),
                _make_job(3, "Backend Engineer", "Docker Java"),
            ] + [
                _make_job(i, "Office Coordinator", "Front desk scheduling")
                for i in range(4, 11)
            ]

            gemini_attempts = 0
            sleeps: list[float] = []
            saved_matches: list[dict] = []

            def fake_opener(req):
                nonlocal gemini_attempts
                if "generativelanguage.googleapis.com" in req.full_url:
                    gemini_attempts += 1
                    if gemini_attempts == 1:
                        headers = Message()
                        headers["Retry-After"] = "2"
                        raise urllib_error.HTTPError(
                            req.full_url, 429, "Too Many Requests", headers, None
                        )
                    return _FakeHTTPResponse(self.gemini_fixture)
                if "/rest/v1/jobs" in req.full_url:
                    rows = json.loads(req.data.decode("utf-8"))
                    return _FakeHTTPResponse(
                        json.dumps(
                            [{"id": f"jid-{i}", "hash": r["hash"]} for i, r in enumerate(rows)]
                        ).encode("utf-8")
                    )
                if "/rest/v1/matches" in req.full_url and req.get_method() == "GET":
                    return _FakeHTTPResponse(b"[]")
                if "/rest/v1/matches" in req.full_url and req.get_method() == "POST":
                    payload = json.loads(req.data.decode("utf-8"))
                    saved_matches.extend(payload)
                    return _FakeHTTPResponse(json.dumps(payload).encode("utf-8"))
                raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

            res = match.match_jobs_for_user(
                user_id="user-1",
                profile=self.profile,
                jobs=jobs,
                config=cfg,
                score_cache=cache,
                http_opener=fake_opener,
                sleep_fn=sleeps.append,
            )

            self.assertEqual(gemini_attempts, 2)
            self.assertEqual(sleeps, [2.0])
            self.assertEqual(res["gemini_calls"], 1)
            # Default min_score is 80: only score 86 is persisted (78 and 54 are dropped).
            self.assertEqual(len(saved_matches), 1)
            self.assertEqual(saved_matches[0]["score"], 86)
            self.assertEqual(saved_matches[0]["level"], "same")

            # Second run with identical jobs hits cache -> 0 Gemini calls.
            saved_matches.clear()
            res2 = match.match_jobs_for_user(
                user_id="user-1",
                profile=self.profile,
                jobs=jobs,
                config=cfg,
                score_cache=cache,
                http_opener=fake_opener,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(res2["gemini_calls"], 0)
            self.assertEqual(res2["cached_hits"], 3)

    def test_respects_daily_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ResumeConfig(
                gemini_api_key="test-key",
                gemini_daily_budget=0,
                budget_file=Path(tmp) / "budget.json",
            )
            candidates = match.prefilter_jobs(
                [_make_job(1, "Senior Backend Engineer", "Python PostgreSQL")],
                self.profile,
                keep_ratio=1.0,
            )
            with self.assertRaises(BudgetExceededError):
                match.score_jobs_with_gemini(self.profile, candidates, cfg)

    def test_sanitize_posted_at(self) -> None:
        self.assertEqual(match._sanitize_posted_at("2026-12-15T10:00:00Z"), "2026-12-15T10:00:00Z")
        self.assertEqual(match._sanitize_posted_at("2026-12-15"), "2026-12-15")
        self.assertIsNone(match._sanitize_posted_at("2 days ago"))
        self.assertIsNone(match._sanitize_posted_at("Recent"))

    def test_prefilter_deduplicates_identical_jobs(self) -> None:
        dup_a = _make_job(99, "Senior Backend Engineer", "Python PostgreSQL FastAPI AWS")
        dup_b = _make_job(99, "Senior Backend Engineer", "Python PostgreSQL FastAPI AWS")
        survivors = match.prefilter_jobs([dup_a, dup_b], self.profile, keep_ratio=1.0)
        self.assertEqual(len(survivors), 1)

    def test_score_cache_expires_after_seven_days(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = match.ScoreCache(Path(tmp) / "cache.json", ttl_seconds=7 * 24 * 60 * 60)
            cache.set("r1", "j1", {"score": 85}, now_ts=1_000_000.0)
            self.assertEqual(cache.get("r1", "j1", now_ts=1_000_000.0 + 3600), {"score": 85})
            self.assertIsNone(cache.get("r1", "j1", now_ts=1_000_000.0 + 8 * 24 * 60 * 60))

    def test_get_existing_matched_job_ids_chunks_large_lists(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req):
            seen_urls.append(req.full_url)
            idx = len(seen_urls)
            return _FakeHTTPResponse(json.dumps([{"job_id": f"id-{idx}"}]).encode("utf-8"))

        store = match.SupabaseMatchStore(
            "https://example.supabase.co",
            "service-key",
            http_opener=fake_opener,
        )
        job_ids = [f"uuid-{i:04d}" for i in range(120)]
        found = store.get_existing_matched_job_ids("user-1", job_ids)
        self.assertEqual(len(seen_urls), 3)
        self.assertEqual(found, {"id-1", "id-2", "id-3"})


if __name__ == "__main__":
    unittest.main()

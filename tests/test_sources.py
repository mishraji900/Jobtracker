"""Unit tests for Phase 3 job source adapters, ATS detector, and Playwright fallback."""

from __future__ import annotations

from email.message import Message
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib import error as urllib_error

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers.resume import ResumeConfig  # noqa: E402
from workers.sources import (  # noqa: E402
    RobotsDisallowedError,
    ashby,
    detect_ats,
    fetch_company_jobs,
    generic_playwright,
    greenhouse,
    lever,
    probe_ats,
    workable,
)

FIXTURES = ROOT / "tests" / "fixtures"
JOB_KEYS = {"source", "company", "title", "location", "url", "description", "posted_at"}


class _FakeResponse:
    def __init__(self, body: str | bytes) -> None:
        self._bytes = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class TestATSAdapters(unittest.TestCase):
    def _assert_common_job_shape(self, jobs: list[dict], expected_source: str) -> None:
        self.assertGreater(len(jobs), 0)
        for job in jobs:
            self.assertEqual(set(job.keys()), JOB_KEYS)
            self.assertEqual(job["source"], expected_source)
            self.assertTrue(job["company"])
            self.assertTrue(job["title"])
            self.assertTrue(job["url"])

    def test_greenhouse_fetch_with_fixture(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req):
            seen_urls.append(req.full_url)
            return _FakeResponse(_fixture_bytes("greenhouse_jobs.json"))

        jobs = greenhouse.fetch(
            {
                "company": "Acme Corp",
                "careers_url": "https://boards.greenhouse.io/embed/job_board?for=acme",
                "delay_seconds": 0,
                "http_opener": fake_opener,
            }
        )
        self.assertEqual(
            seen_urls,
            ["https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"],
        )
        self._assert_common_job_shape(jobs, "greenhouse")
        self.assertEqual(len(jobs), 2)
        self.assertIn("Python services.", jobs[0]["description"])
        self.assertEqual(jobs[0]["posted_at"], "2026-12-01T10:00:00-05:00")

    def test_lever_fetch_with_fixture(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req):
            seen_urls.append(req.full_url)
            return _FakeResponse(_fixture_bytes("lever_jobs.json"))

        jobs = lever.fetch(
            {
                "company": "Beta Inc",
                "careers_url": "https://jobs.eu.lever.co/beta",
                "delay_seconds": 0,
                "http_opener": fake_opener,
            }
        )
        self.assertEqual(seen_urls, ["https://api.eu.lever.co/v0/postings/beta?mode=json"])
        self._assert_common_job_shape(jobs, "lever")
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["location"], "New York, NY")
        self.assertTrue(jobs[0]["posted_at"].endswith("Z"))
        self.assertEqual(jobs[1]["location"], "remote")
        self.assertIsNone(jobs[1]["posted_at"])

    def test_ashby_fetch_filters_unlisted_and_maps_fields(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req):
            seen_urls.append(req.full_url)
            return _FakeResponse(_fixture_bytes("ashby_jobs.json"))

        jobs = ashby.fetch(
            {
                "company": "Gamma Labs",
                "careers_url": "https://jobs.ashbyhq.com/gamma",
                "delay_seconds": 0,
                "http_opener": fake_opener,
            }
        )
        self.assertEqual(seen_urls, ["https://api.ashbyhq.com/posting-api/job-board/gamma"])
        self._assert_common_job_shape(jobs, "ashby")
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["title"], "Founding Systems Engineer")

    def test_workable_fetch_formats_locations(self) -> None:
        seen_urls: list[str] = []

        def fake_opener(req):
            seen_urls.append(req.full_url)
            return _FakeResponse(_fixture_bytes("workable_jobs.json"))

        jobs = workable.fetch(
            {
                "company": "Delta Systems",
                "careers_url": "https://apply.workable.com/delta/",
                "delay_seconds": 0,
                "http_opener": fake_opener,
            }
        )
        self.assertEqual(
            seen_urls,
            ["https://apply.workable.com/api/v1/widget/accounts/delta?details=true"],
        )
        self._assert_common_job_shape(jobs, "workable")
        self.assertEqual(jobs[0]["location"], "Austin, TX, United States (Remote)")
        self.assertEqual(jobs[1]["location"], "Remote")
        self.assertIn("Automated test suites.", jobs[1]["description"])


class TestDetectorAndFallback(unittest.TestCase):
    def test_detect_ats_from_urls_and_embedded_html(self) -> None:
        self.assertEqual(
            detect_ats("https://job-boards.greenhouse.io/stripe"),
            ("greenhouse", "stripe"),
        )
        self.assertEqual(detect_ats("https://jobs.lever.co/openai"), ("lever", "openai"))
        self.assertEqual(detect_ats("https://jobs.ashbyhq.com/linear"), ("ashby", "linear"))
        self.assertEqual(
            detect_ats("https://apply.workable.com/canonical/"),
            ("workable", "canonical"),
        )
        self.assertEqual(detect_ats("https://custom.example.com/careers"), (None, None))

        embedded_html = '<iframe src="https://boards.greenhouse.io/embed/job_board?for=embeddedco"></iframe>'
        self.assertEqual(
            detect_ats("https://custom.example.com/careers", html=embedded_html),
            ("greenhouse", "embeddedco"),
        )

    def test_probe_ats_fetches_html_respecting_robots(self) -> None:
        def fake_opener(req):
            if req.full_url.endswith("/robots.txt"):
                return _FakeResponse("User-agent: *\nAllow: /\n")
            return _FakeResponse('<a href="https://jobs.lever.co/probedco">Jobs</a>')

        detected = probe_ats(
            "https://custom.example.com/careers",
            config={"delay_seconds": 0, "http_opener": fake_opener},
        )
        self.assertEqual(detected, ("lever", "probedco"))

    def test_fallback_rejected_when_ats_detected(self) -> None:
        with self.assertRaises(ValueError):
            generic_playwright.fetch(
                {
                    "company": "Stripe",
                    "careers_url": "https://boards.greenhouse.io/stripe",
                    "delay_seconds": 0,
                }
            )

    def test_fallback_respects_robots_disallow(self) -> None:
        called_loader = False

        def fake_opener(req):
            if req.full_url.endswith("/robots.txt"):
                return _FakeResponse("User-agent: *\nDisallow: /careers\n")
            raise AssertionError("Should not call Gemini when robots.txt blocks URL")

        def fake_loader(_url: str, _ua: str):
            nonlocal called_loader
            called_loader = True
            return "", []

        with self.assertRaises(RobotsDisallowedError):
            generic_playwright.fetch(
                {
                    "company": "BlockedCo",
                    "careers_url": "https://blocked.example.com/careers",
                    "delay_seconds": 0,
                    "http_opener": fake_opener,
                    "page_loader": fake_loader,
                }
            )
        self.assertFalse(called_loader)

    def test_fetch_company_jobs_routes_ats_without_playwright(self) -> None:
        def fail_loader(_url: str, _ua: str):
            raise AssertionError("Playwright fallback must not run for detected ATS")

        def fake_opener(req):
            return _FakeResponse(_fixture_bytes("greenhouse_jobs.json"))

        jobs = fetch_company_jobs(
            {
                "company": "Acme",
                "careers_url": "https://boards.greenhouse.io/acme",
                "delay_seconds": 0,
                "http_opener": fake_opener,
                "page_loader": fail_loader,
            }
        )
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0]["source"], "greenhouse")

    def test_fetch_company_jobs_runs_fallback_with_429_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gemini_cfg = ResumeConfig(
                gemini_api_key="test-key",
                gemini_model="gemini-2.5-flash-lite",
                gemini_daily_budget=5,
                budget_file=Path(tmp) / "budget.json",
                max_retries=1,
                base_backoff_seconds=2.0,
            )
            gemini_attempts = 0
            sleeps: list[float] = []

            def fake_opener(req):
                nonlocal gemini_attempts
                if req.full_url.endswith("/robots.txt"):
                    raise urllib_error.HTTPError(req.full_url, 404, "Not Found", Message(), None)
                if "generativelanguage.googleapis.com" in req.full_url:
                    gemini_attempts += 1
                    if gemini_attempts == 1:
                        headers = Message()
                        headers["Retry-After"] = "1"
                        raise urllib_error.HTTPError(
                            req.full_url, 429, "Too Many Requests", headers, None
                        )
                    return _FakeResponse(_fixture_bytes("generic_playwright_gemini.json"))
                raise AssertionError(f"Unexpected HTTP call: {req.full_url}")

            def fake_loader(url: str, _ua: str):
                self.assertEqual(url, "https://custom.example.com/careers")
                return (
                    "Open Roles: Senior ML Engineer (Remote), Site Reliability Engineer (London)",
                    [("Senior ML Engineer", "/careers/ml-engineer")],
                )

            jobs = fetch_company_jobs(
                {
                    "company": "CustomCo",
                    "careers_url": "https://custom.example.com/careers",
                    "delay_seconds": 0,
                    "http_opener": fake_opener,
                    "sleep_fn": sleeps.append,
                    "page_loader": fake_loader,
                    "gemini_config": gemini_cfg,
                }
            )
            self.assertEqual(gemini_attempts, 2)
            self.assertEqual(sleeps, [1.0])
            self.assertEqual(len(jobs), 2)
            self.assertEqual(jobs[0]["source"], "generic_playwright")
            self.assertEqual(jobs[0]["url"], "https://custom.example.com/careers/ml-engineer")
            self.assertIsNone(jobs[1]["posted_at"])

    def test_launch_chromium_prefers_signed_channel_on_windows(self) -> None:
        calls: list[dict] = []

        class _FakeChromium:
            def launch(self, **kwargs):
                calls.append(kwargs)
                return "browser"

        class _FakePW:
            chromium = _FakeChromium()

        with patch.object(generic_playwright.sys, "platform", "win32"), patch.dict(
            "os.environ", {}, clear=False
        ):
            generic_playwright.os.environ.pop("PLAYWRIGHT_CHANNEL", None)
            browser = generic_playwright._launch_chromium(_FakePW())
            self.assertEqual(browser, "browser")
            self.assertEqual(calls, [{"headless": True, "channel": "msedge"}])


if __name__ == "__main__":
    unittest.main()

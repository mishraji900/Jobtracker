"""Unit tests for Phase 4 Telegram source: workers/sources/telegram.py."""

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

from workers.resume import ResumeConfig  # noqa: E402
from workers.sources import telegram  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
JOB_KEYS = {"source", "company", "title", "location", "url", "description", "posted_at"}


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestTelegramSource(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.batch_fixture = (FIXTURES / "telegram_gemini_batch.json").read_bytes()

    def test_batches_new_messages_into_one_gemini_call_and_updates_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "tg_state.json"
            state_file.write_text(json.dumps({"pythonjobs": 100}), encoding="utf-8")

            gemini_cfg = ResumeConfig(
                gemini_api_key="test-key",
                gemini_model="gemini-2.5-flash-lite",
                gemini_daily_budget=5,
                budget_file=Path(tmp) / "budget.json",
                max_retries=1,
                base_backoff_seconds=1.0,
            )
            gemini_calls = 0
            sleeps: list[float] = []

            def fake_fetcher(handles, last_ids, max_per_channel):
                self.assertEqual(max_per_channel, 100)
                self.assertEqual(handles, ["pythonjobs", "data_roles"])
                self.assertEqual(last_ids["pythonjobs"], 100)
                self.assertEqual(last_ids.get("data_roles", 0), 0)
                return {
                    "pythonjobs": [
                        {"id": 100, "text": "Already seen", "date": "2026-12-13T10:00:00Z"},
                        {
                            "id": 101,
                            "text": "NovaPay hiring Senior Python Backend Engineer Remote",
                            "date": "2026-12-14T10:00:00Z",
                        },
                        {"id": 102, "text": "Friday meme thread!", "date": "2026-12-14T11:00:00Z"},
                    ],
                    "data_roles": [
                        {
                            "id": 55,
                            "text": "Staff Data Engineer in Berlin - Spark/Kafka",
                            "date": "2026-12-14T12:00:00Z",
                        }
                    ],
                }

            def fake_opener(req):
                nonlocal gemini_attempts
                if "novapay.example" in req.full_url:
                    if req.full_url.endswith("/robots.txt"):
                        return _FakeHTTPResponse(b"User-agent: *\nAllow: /\n")
                    return _FakeHTTPResponse(
                        b"<html><body><h1>Senior Python Backend Engineer</h1>"
                        b"<p>Full JD: Python, FastAPI, PostgreSQL, async workers, Kubernetes.</p>"
                        b"</body></html>"
                    )
                gemini_attempts += 1
                if gemini_attempts == 1:
                    headers = Message()
                    headers["Retry-After"] = "2"
                    raise urllib_error.HTTPError(
                        req.full_url, 429, "Too Many Requests", headers, None
                    )
                sent = json.loads(req.data.decode("utf-8"))
                prompt_text = sent["contents"][0]["parts"][0]["text"]
                self.assertNotIn("Already seen", prompt_text)
                self.assertIn("NovaPay", prompt_text)
                self.assertIn("Staff Data Engineer", prompt_text)
                return _FakeHTTPResponse(self.batch_fixture)

            gemini_attempts = 0
            jobs = telegram.fetch(
                {
                    "channels": ["@pythonjobs", "https://t.me/data_roles"],
                    "state_file": state_file,
                    "delay_seconds": 0,
                    "message_fetcher": fake_fetcher,
                    "gemini_config": gemini_cfg,
                    "http_opener": fake_opener,
                    "sleep_fn": sleeps.append,
                }
            )
            # 1 initial call + 1 retry after 429 = single logical batched Gemini call.
            self.assertEqual(gemini_attempts, 2)
            self.assertEqual(sleeps, [2.0])
            self.assertEqual(len(jobs), 2)
            for job in jobs:
                self.assertEqual(set(job.keys()), JOB_KEYS)
                self.assertEqual(job["source"], "telegram")

            self.assertEqual(jobs[0]["company"], "NovaPay")
            self.assertEqual(jobs[0]["url"], "https://novapay.example/jobs/42")
            self.assertIn("Kubernetes", jobs[0]["description"])
            # Missing company/url/posted_at fall back to channel & t.me permalink & message date.
            self.assertEqual(jobs[1]["company"], "@data_roles")
            self.assertEqual(jobs[1]["url"], "https://t.me/data_roles/55")
            self.assertEqual(jobs[1]["posted_at"], "2026-12-14T12:00:00Z")

            saved_state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved_state, {"pythonjobs": 102, "data_roles": 55})

    def test_no_new_messages_skips_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def fail_opener(_req):
                raise AssertionError("Gemini must not be called when there are no new messages")

            jobs = telegram.fetch(
                {
                    "channels": ["@pythonjobs"],
                    "last_message_ids": {"pythonjobs": 50},
                    "message_fetcher": lambda _h, _l, _m: {"pythonjobs": [{"id": 50, "text": "old"}]},
                    "http_opener": fail_opener,
                    "gemini_config": ResumeConfig(
                        gemini_api_key="k",
                        budget_file=Path(tmp) / "budget.json",
                    ),
                }
            )
            self.assertEqual(jobs, [])

    def test_telegram_opens_ats_link_and_matches_by_job_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gh_fixture = (FIXTURES / "greenhouse_jobs.json").read_bytes()
            gemini_reply = json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "jobs": [
                                                    {
                                                        "message_index": 0,
                                                        "is_job": True,
                                                        "company": "Acme",
                                                        "title": "Staff Infrastructure Engineer",
                                                        "location": "",
                                                        "url": "https://boards.greenhouse.io/acme",
                                                        "description": "",
                                                        "posted_at": "",
                                                    }
                                                ]
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            def fake_opener(req):
                if "generativelanguage.googleapis.com" in req.full_url:
                    return _FakeHTTPResponse(gemini_reply)
                if "boards-api.greenhouse.io" in req.full_url:
                    return _FakeHTTPResponse(gh_fixture)
                raise AssertionError(f"Unexpected URL: {req.full_url}")

            jobs = telegram.fetch(
                {
                    "channels": ["@jobs"],
                    "last_message_ids": {},
                    "delay_seconds": 0,
                    "message_fetcher": lambda _h, _l, _m: {
                        "jobs": [
                            {
                                "id": 1,
                                "text": "Acme - Staff Infrastructure Engineer https://boards.greenhouse.io/acme",
                                "date": "2026-12-14T10:00:00Z",
                            }
                        ]
                    },
                    "http_opener": fake_opener,
                    "gemini_config": ResumeConfig(
                        gemini_api_key="k",
                        budget_file=Path(tmp) / "budget.json",
                    ),
                }
            )
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["title"], "Staff Infrastructure Engineer")
            self.assertEqual(jobs[0]["location"], "San Francisco, CA")
            self.assertEqual(jobs[0]["url"], "https://boards.greenhouse.io/acme/jobs/1002")
            self.assertIn("Kubernetes and Terraform", jobs[0]["description"])

    def test_telegram_never_scrapes_linkedin_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gemini_reply = json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "jobs": [
                                                    {
                                                        "message_index": 0,
                                                        "is_job": True,
                                                        "company": "Acme",
                                                        "title": "Backend Engineer",
                                                        "location": "Remote",
                                                        "url": "https://www.linkedin.com/jobs/view/12345/",
                                                        "description": "Acme Backend Engineer",
                                                        "posted_at": "",
                                                    }
                                                ]
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            def fake_opener(req):
                if "linkedin.com" in req.full_url:
                    raise AssertionError("Must never make HTTP requests to linkedin.com")
                return _FakeHTTPResponse(gemini_reply)

            jobs = telegram.fetch(
                {
                    "channels": ["@jobs"],
                    "last_message_ids": {},
                    "delay_seconds": 0,
                    "message_fetcher": lambda _h, _l, _m: {
                        "jobs": [{"id": 1, "text": "Acme Backend Engineer https://www.linkedin.com/jobs/view/12345/"}]
                    },
                    "http_opener": fake_opener,
                    "gemini_config": ResumeConfig(
                        gemini_api_key="k",
                        budget_file=Path(tmp) / "budget.json",
                    ),
                }
            )
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["url"], "https://www.linkedin.com/jobs/view/12345/")

    def test_public_web_fallback_runs_without_telethon_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tme_html = (
                b'<div class="tgme_widget_message" data-post="CS_Algo/200">'
                b'<div class="tgme_widget_message_text"><b>Acme</b><br/><b>Data Analyst</b><br/>'
                b'<a href="https://acme.example/jobs/1">Apply</a></div>'
                b'<time datetime="2026-12-16T10:00:00Z"></time></div>'
            )
            gemini_reply = json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "jobs": [
                                                    {
                                                        "message_index": 0,
                                                        "is_job": True,
                                                        "company": "Acme",
                                                        "title": "Data Analyst",
                                                        "location": "Remote",
                                                        "url": "https://acme.example/jobs/1",
                                                        "description": "SQL Python",
                                                        "posted_at": "2026-12-16T10:00:00Z",
                                                    }
                                                ]
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            ).encode("utf-8")

            def fake_opener(req):
                if "t.me/s/CS_Algo" in req.full_url:
                    return _FakeHTTPResponse(tme_html)
                if "acme.example" in req.full_url:
                    if req.full_url.endswith("/robots.txt"):
                        return _FakeHTTPResponse(b"User-agent: *\nAllow: /\n")
                    return _FakeHTTPResponse(b"<html><body>Data Analyst Python SQL</body></html>")
                return _FakeHTTPResponse(gemini_reply)

            cursor_map = {"CS_Algo": 100}
            jobs = telegram.fetch(
                {
                    "channels": ["@CS_Algo"],
                    "last_message_ids": cursor_map,
                    "delay_seconds": 0,
                    "http_opener": fake_opener,
                    "gemini_config": ResumeConfig(
                        gemini_api_key="k",
                        budget_file=Path(tmp) / "budget.json",
                    ),
                }
            )
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["company"], "Acme")
            self.assertEqual(cursor_map["CS_Algo"], 200)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for workers/notify.py (Phase 6)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import unittest
from urllib import parse as urllib_parse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers import notify  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestNotify(unittest.TestCase):
    def test_is_digest_due_respects_timezone(self) -> None:
        now_utc = datetime(2026, 12, 15, 3, 30, tzinfo=timezone.utc)
        self.assertTrue(notify.is_digest_due("09:00:00", "Asia/Kolkata", now_utc))
        self.assertFalse(notify.is_digest_due("09:00:00", "America/New_York", now_utc))
        self.assertTrue(notify.is_digest_due("03:00", "Invalid/Zone", now_utc))

    def test_send_due_digests_delivers_only_to_due_users_and_marks_notified(self) -> None:
        now_utc = datetime(2026, 12, 15, 9, 15, tzinfo=timezone.utc)
        cfg = notify.NotifyConfig(
            supabase_url="https://example.supabase.co",
            supabase_service_key="service-key",
            telegram_bot_token="bot-token",
        )
        telegram_sent: list[dict] = []
        patched_ids: list[str] = []

        def fake_opener(req):
            if "/rest/v1/settings" in req.full_url:
                return _FakeHTTPResponse(
                    [
                        {
                            "user_id": "u-due",
                            "digest_time": "09:00:00",
                            "timezone": "UTC",
                            "channels_enabled": ["telegram"],
                            "min_score": 80,
                            "users": {
                                "id": "u-due",
                                "email": "alice@example.com",
                                "telegram_chat_id": "123456",
                            },
                        },
                        {
                            "user_id": "u-later",
                            "digest_time": "18:00:00",
                            "timezone": "UTC",
                            "channels_enabled": ["telegram"],
                            "min_score": 80,
                            "users": {
                                "id": "u-later",
                                "email": "bob@example.com",
                                "telegram_chat_id": "999999",
                            },
                        },
                    ]
                )
            if "/rest/v1/matches" in req.full_url and req.get_method() == "GET":
                self.assertIn("u-due", req.full_url)
                return _FakeHTTPResponse(
                    [
                        {
                            "id": "m-1",
                            "score": 88,
                            "level": "above",
                            "missing_skills": ["Kafka"],
                            "resume_edits": ["Highlight async throughput"],
                            "jobs": {
                                "title": "Staff Backend Engineer",
                                "company": "FinPay",
                                "location": "Remote",
                                "url": "https://finpay.test/jobs/1",
                            },
                        },
                        {
                            "id": "m-below-80",
                            "score": 75,
                            "level": "same",
                            "missing_skills": ["Go"],
                            "resume_edits": ["Add Go projects"],
                            "jobs": {
                                "title": "Go Engineer",
                                "company": "LowScoreCo",
                                "location": "Remote",
                                "url": "https://low.test/jobs/2",
                            },
                        },
                    ]
                )
            if "api.telegram.org" in req.full_url:
                telegram_sent.append(json.loads(req.data.decode("utf-8")))
                return _FakeHTTPResponse({"ok": True})
            if "/rest/v1/matches" in req.full_url and req.get_method() == "PATCH":
                qs = urllib_parse.parse_qs(urllib_parse.urlsplit(req.full_url).query)
                patched_ids.append(qs["id"][0])
                return _FakeHTTPResponse([])
            raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

        result = notify.send_due_digests(
            now_utc=now_utc,
            config=cfg,
            http_opener=fake_opener,
        )

        self.assertEqual(result["users_checked"], 2)
        self.assertEqual(result["users_notified"], 1)
        self.assertEqual(result["matches_notified"], 1)
        self.assertEqual(result["errors"], [])

        self.assertEqual(len(telegram_sent), 1)
        self.assertEqual(telegram_sent[0]["chat_id"], "123456")
        self.assertIn("[LEVEL-UP]", telegram_sent[0]["text"])
        self.assertIn("Staff Backend Engineer", telegram_sent[0]["text"])
        self.assertNotIn("LowScoreCo", telegram_sent[0]["text"])
        self.assertEqual(patched_ids, ["in.(m-1)"])

    def test_sync_telegram_bot_links_pairs_start_uuid(self) -> None:
        cfg = notify.NotifyConfig(
            supabase_url="https://example.supabase.co",
            supabase_service_key="service-key",
            telegram_bot_token="bot-token",
        )
        updated: list[tuple[str, str]] = []
        uid = "11111111-1111-1111-1111-111111111111"

        def fake_opener(req):
            if "getUpdates" in req.full_url:
                return _FakeHTTPResponse(
                    {
                        "ok": True,
                        "result": [
                            {"message": {"text": f"/start {uid}", "chat": {"id": 987654321}}},
                            {"message": {"text": "/start not-a-uuid", "chat": {"id": 111}}},
                        ],
                    }
                )
            if "/rest/v1/users" in req.full_url and req.get_method() == "PATCH":
                body = json.loads(req.data.decode("utf-8"))
                updated.append((req.full_url, body["telegram_chat_id"]))
                return _FakeHTTPResponse([])
            raise AssertionError(f"Unexpected call: {req.full_url}")

        linked = notify.sync_telegram_bot_links(config=cfg, http_opener=fake_opener)
        self.assertEqual(linked, 1)
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0][1], "987654321")


if __name__ == "__main__":
    unittest.main()

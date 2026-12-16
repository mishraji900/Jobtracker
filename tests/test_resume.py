"""Unit tests for workers/resume.py using saved fixtures and mocks (no live API calls)."""

from __future__ import annotations

from email.message import Message
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib import error as urllib_error
import zipfile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workers import resume  # noqa: E402

FIXTURE_PATH = ROOT / "tests" / "fixtures" / "resume_profile_response.json"


class _FakeHTTPResponse:
    def __init__(self, payload: dict | list) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _build_minimal_pdf_bytes(text: str) -> bytes:
    """Build a tiny valid single-page PDF containing uncompressed Tj text."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("latin-1"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("latin-1")
    )
    return bytes(out)


def _build_docx_bytes(paragraphs: list[str]) -> bytes:
    """Build a minimal valid DOCX zip archive with the given paragraphs."""
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{ns}"><w:body>{body_xml}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


class TestResumeExtraction(unittest.TestCase):
    def test_extract_docx_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resume.docx"
            path.write_bytes(_build_docx_bytes(["Senior Backend Engineer", "Python  PostgreSQL"]))
            text = resume.extract_text(path)
            self.assertEqual(text, "Senior Backend Engineer\nPython PostgreSQL")

    def test_extract_pdf_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resume.pdf"
            path.write_bytes(_build_minimal_pdf_bytes("Alice Senior Engineer 6 years Python"))
            text = resume.extract_text(path)
            self.assertIn("Alice Senior Engineer 6 years Python", text)

    def test_rejects_unsupported_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "resume.txt"
            path.write_text("hello", encoding="utf-8")
            with self.assertRaises(ValueError):
                resume.extract_text(path)


class TestGeminiParsingAndCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gemini_fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.expected_profile = json.loads(
            cls.gemini_fixture["candidates"][0]["content"]["parts"][0]["text"]
        )

    def _config(self, tmp: str, budget: int = 10) -> resume.ResumeConfig:
        return resume.ResumeConfig(
            gemini_api_key="test-gemini-key",
            gemini_model="gemini-2.5-flash-lite",
            gemini_daily_budget=budget,
            budget_file=Path(tmp) / "budget.json",
            supabase_url="https://example.supabase.co",
            supabase_service_key="test-service-key",
            max_retries=2,
            base_backoff_seconds=1.5,
        )

    def test_validate_profile_rejects_bad_schema(self) -> None:
        bad = dict(self.expected_profile)
        bad["seniority"] = "wizard"
        with self.assertRaises(resume.ResumeParseError):
            resume.validate_profile(bad)

        missing_exp = dict(self.expected_profile)
        del missing_exp["work_experience"]
        with self.assertRaises(resume.ResumeParseError):
            resume.validate_profile(missing_exp)

    def test_parse_with_429_retry_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp, budget=5)
            calls = 0
            sleeps: list[float] = []

            def fake_opener(req):
                nonlocal calls
                calls += 1
                self.assertIn("gemini-2.5-flash-lite", req.full_url)
                sent = json.loads(req.data.decode("utf-8"))
                self.assertEqual(sent["generationConfig"]["responseMimeType"], "application/json")
                self.assertEqual(sent["generationConfig"]["responseSchema"], resume.RESUME_PROFILE_SCHEMA)
                if calls == 1:
                    headers = Message()
                    headers["Retry-After"] = "3"
                    raise urllib_error.HTTPError(req.full_url, 429, "Too Many Requests", headers, None)
                return _FakeHTTPResponse(self.gemini_fixture)

            profile = resume.parse_resume_with_gemini(
                "Senior Backend Engineer at FinPay for 3.5 years",
                config=cfg,
                http_opener=fake_opener,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(calls, 2)
            self.assertEqual(sleeps, [3.0])
            self.assertEqual(profile["seniority"], "senior")
            self.assertEqual(profile["years"], 6.5)
            self.assertEqual(len(profile["work_experience"]), 2)

    def test_daily_budget_exceeded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp, budget=1)

            def fake_opener(_req):
                return _FakeHTTPResponse(self.gemini_fixture)

            resume.parse_resume_with_gemini("First resume", config=cfg, http_opener=fake_opener)
            with self.assertRaises(resume.BudgetExceededError):
                resume.parse_resume_with_gemini("Second resume", config=cfg, http_opener=fake_opener)

    def test_cache_hit_skips_gemini_when_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            raw = "Senior Backend Engineer\nPython PostgreSQL"
            cached_profile = {**self.expected_profile, "_source_hash": resume.compute_text_hash(raw)}
            gemini_calls = 0
            supabase_writes = 0

            def fake_opener(req):
                nonlocal gemini_calls, supabase_writes
                if "generativelanguage.googleapis.com" in req.full_url:
                    gemini_calls += 1
                    return _FakeHTTPResponse(self.gemini_fixture)
                if req.get_method() == "GET":
                    return _FakeHTTPResponse(
                        [
                            {
                                "id": "res-1",
                                "user_id": "user-1",
                                "raw_text": raw,
                                "profile_json": cached_profile,
                            }
                        ]
                    )
                supabase_writes += 1
                return _FakeHTTPResponse([])

            # Extra spaces/blank lines normalize to the exact same text hash -> cache hit.
            result = resume.sync_resume_profile(
                user_id="user-1",
                raw_text="Senior  Backend   Engineer\n\nPython   PostgreSQL\n",
                config=cfg,
                http_opener=fake_opener,
            )
            self.assertEqual(gemini_calls, 0)
            self.assertEqual(supabase_writes, 0)
            self.assertEqual(result["seniority"], "senior")

    def test_cache_miss_reparses_and_patches_when_changed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            old_raw = "Software Engineer\nPython"
            new_raw = "Senior Backend Engineer\nPython PostgreSQL AWS"
            gemini_calls = 0
            patch_payloads: list[dict] = []

            def fake_opener(req):
                nonlocal gemini_calls
                if "generativelanguage.googleapis.com" in req.full_url:
                    gemini_calls += 1
                    body_text = req.data.decode("utf-8")
                    self.assertNotIn("user-1", body_text)
                    return _FakeHTTPResponse(self.gemini_fixture)
                if req.get_method() == "GET":
                    return _FakeHTTPResponse(
                        [
                            {
                                "id": "res-1",
                                "user_id": "user-1",
                                "raw_text": old_raw,
                                "profile_json": {
                                    **self.expected_profile,
                                    "_source_hash": resume.compute_text_hash(old_raw),
                                },
                            }
                        ]
                    )
                if req.get_method() == "PATCH":
                    patch_payloads.append(json.loads(req.data.decode("utf-8")))
                    return _FakeHTTPResponse([{"id": "res-1"}])
                raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

            result = resume.sync_resume_profile(
                user_id="user-1",
                raw_text=new_raw,
                config=cfg,
                http_opener=fake_opener,
            )
            self.assertEqual(gemini_calls, 1)
            self.assertEqual(len(patch_payloads), 1)
            self.assertEqual(patch_payloads[0]["raw_text"], new_raw)
            self.assertEqual(
                patch_payloads[0]["profile_json"]["_source_hash"],
                resume.compute_text_hash(new_raw),
            )
            self.assertEqual(result["years"], 6.5)


if __name__ == "__main__":
    unittest.main()

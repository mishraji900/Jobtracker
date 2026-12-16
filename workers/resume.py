"""Resume text extraction, Gemini structured profile parsing, and Supabase caching."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import xml.etree.ElementTree as ET
import zipfile

VALID_SENIORITIES = (
    "intern",
    "junior",
    "mid",
    "senior",
    "staff",
    "principal",
    "lead",
    "manager",
    "director",
    "executive",
)

# Gemini responseSchema focusing on seniority, skills, work experience, education, and years.
RESUME_PROFILE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "seniority": {
            "type": "STRING",
            "enum": list(VALID_SENIORITIES),
        },
        "years": {"type": "NUMBER"},
        "skills": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "work_experience": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "company": {"type": "STRING"},
                    "duration_years": {"type": "NUMBER"},
                    "dates": {"type": "STRING"},
                    "highlights": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                },
                "required": ["title", "company", "duration_years", "dates", "highlights"],
            },
        },
        "education": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "degree": {"type": "STRING"},
                    "field": {"type": "STRING"},
                    "institution": {"type": "STRING"},
                    "year": {"type": "STRING"},
                },
                "required": ["degree", "field", "institution", "year"],
            },
        },
        "titles": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "domains": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "target_titles_one_level_above": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
    },
    "required": [
        "seniority",
        "years",
        "skills",
        "work_experience",
        "education",
        "titles",
        "domains",
        "target_titles_one_level_above",
    ],
}

EXTRACTION_PROMPT = (
    "Extract a structured candidate profile from the resume text below. "
    "Focus carefully on:\n"
    "1. seniority: determine the candidate's true current career level from role scope, ownership, "
    "leadership, and tenure.\n"
    "2. years: total years of professional work experience (exclude internships unless sole experience).\n"
    "3. skills: concrete technical, tooling, and domain skills demonstrated in the resume.\n"
    "4. work_experience: each role with title, company, duration_years, dates, and concise highlights.\n"
    "5. education: each degree with degree, field, institution, and graduation year (empty string if omitted).\n"
    "6. titles, domains, and target_titles_one_level_above (realistic next-step titles one level above current seniority).\n\n"
    "Resume text:\n"
)

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class BudgetExceededError(RuntimeError):
    """Raised when the daily Gemini API call budget is exhausted."""


class ResumeParseError(RuntimeError):
    """Raised when Gemini returns an invalid or unparseable resume profile."""


@dataclass(frozen=True)
class ResumeConfig:
    """Configuration for resume parsing and Supabase persistence."""

    gemini_api_key: str
    gemini_model: str = "gemini-3.1-flash-lite"
    gemini_daily_budget: int = 20
    budget_file: Path = Path(".gemini_budget.json")
    supabase_url: str = ""
    supabase_service_key: str = ""
    max_retries: int = 3
    base_backoff_seconds: float = 2.0

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> ResumeConfig:
        """Load configuration from environment variables (and optional .env file)."""
        load_dotenv(dotenv_path)
        return cls(
            gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
            gemini_model=os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite").strip(),
            gemini_daily_budget=int(os.environ.get("GEMINI_DAILY_BUDGET", "20")),
            budget_file=Path(os.environ.get("GEMINI_BUDGET_FILE", ".gemini_budget.json")),
            supabase_url=os.environ.get("SUPABASE_URL", "").strip().rstrip("/"),
            supabase_service_key=os.environ.get("SUPABASE_SERVICE_KEY", "").strip(),
            max_retries=int(os.environ.get("GEMINI_MAX_RETRIES", "3")),
            base_backoff_seconds=float(os.environ.get("GEMINI_BACKOFF_SECONDS", "2.0")),
        )


def load_dotenv(dotenv_path: Path | None = None) -> None:
    """Populate os.environ from a .env file without overriding existing variables."""
    path = dotenv_path or Path(".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def normalize_text(text: str) -> str:
    """Normalize whitespace so minor extractor spacing differences do not bust the cache."""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.replace("\r\n", "\n").splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def compute_text_hash(raw_text: str) -> str:
    """Return a deterministic SHA-256 hash of normalized resume text."""
    return hashlib.sha256(normalize_text(raw_text).encode("utf-8")).hexdigest()


def extract_text(file_path: str | Path) -> str:
    """Extract normalized plain text from a PDF or DOCX resume file."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Resume file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        raw = _extract_pdf_text(path)
    elif suffix == ".docx":
        raw = _extract_docx_text(path)
    else:
        raise ValueError(f"Unsupported resume format '{suffix}'. Expected .pdf or .docx.")

    normalized = normalize_text(raw)
    if not normalized:
        raise ValueError(f"No readable text extracted from resume: {path}")
    return normalized


def _extract_pdf_text(path: Path) -> str:
    """Extract text from all pages of a PDF using pypdf."""
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ImportError("pypdf is required for PDF extraction. Install requirements.txt.") from exc

    reader = PdfReader(str(path))
    pages = [page.extract_text() or "" for page in reader.pages]
    return "\n".join(pages)


def _extract_docx_text(path: Path) -> str:
    """Extract paragraph and table text from a DOCX archive using the standard library."""
    with zipfile.ZipFile(path, "r") as archive:
        if "word/document.xml" not in archive.namelist():
            raise ValueError(f"Invalid DOCX file (missing word/document.xml): {path}")
        xml_bytes = archive.read("word/document.xml")

    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    # Iterating over <w:p> preserves reading order across body paragraphs and table cells.
    for para in root.iter(f"{_WORD_NS}p"):
        runs = [node.text for node in para.iter(f"{_WORD_NS}t") if node.text]
        joined = "".join(runs).strip()
        if joined:
            paragraphs.append(joined)
    return "\n".join(paragraphs)


class DailyBudget:
    """Persistent UTC-daily counter capping Gemini API calls."""

    def __init__(self, limit: int, state_path: Path) -> None:
        self.limit = limit
        self.state_path = state_path
        self._lock = threading.Lock()

    def consume(self) -> int:
        """Increment today's call count or raise BudgetExceededError if the cap is reached."""
        with self._lock:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            state = self._read_state(today)
            if state["calls"] >= self.limit:
                raise BudgetExceededError(
                    f"Daily Gemini budget reached ({state['calls']}/{self.limit}) for {today}."
                )
            state["calls"] += 1
            self._write_state(state)
            return state["calls"]

    def _read_state(self, today: str) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if data.get("date") == today and isinstance(data.get("calls"), int):
                    return {"date": today, "calls": data["calls"]}
            except (json.JSONDecodeError, OSError):
                pass
        return {"date": today, "calls": 0}

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state), encoding="utf-8")


def validate_profile(profile: Any) -> dict[str, Any]:
    """Validate that a parsed Gemini profile matches the strict resume schema."""
    if not isinstance(profile, dict):
        raise ResumeParseError("Profile payload must be a JSON object.")

    required_keys = set(RESUME_PROFILE_SCHEMA["required"])
    missing = required_keys - set(profile.keys())
    if missing:
        raise ResumeParseError(f"Profile missing required keys: {sorted(missing)}")

    seniority = profile.get("seniority")
    if seniority not in VALID_SENIORITIES:
        raise ResumeParseError(f"Invalid seniority '{seniority}'.")

    years = profile.get("years")
    if not isinstance(years, (int, float)) or isinstance(years, bool) or years < 0:
        raise ResumeParseError(f"Invalid years value: {years!r}")

    for list_key in ("skills", "titles", "domains", "target_titles_one_level_above"):
        val = profile.get(list_key)
        if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
            raise ResumeParseError(f"Field '{list_key}' must be a list of strings.")

    work_exp = profile.get("work_experience")
    if not isinstance(work_exp, list):
        raise ResumeParseError("Field 'work_experience' must be a list.")
    for entry in work_exp:
        if not isinstance(entry, dict):
            raise ResumeParseError("Each work_experience entry must be an object.")
        for str_key in ("title", "company", "dates"):
            if not isinstance(entry.get(str_key), str):
                raise ResumeParseError(f"work_experience.{str_key} must be a string.")
        dur = entry.get("duration_years")
        if not isinstance(dur, (int, float)) or isinstance(dur, bool) or dur < 0:
            raise ResumeParseError("work_experience.duration_years must be a non-negative number.")
        highlights = entry.get("highlights")
        if not isinstance(highlights, list) or not all(isinstance(h, str) for h in highlights):
            raise ResumeParseError("work_experience.highlights must be a list of strings.")

    education = profile.get("education")
    if not isinstance(education, list):
        raise ResumeParseError("Field 'education' must be a list.")
    for edu in education:
        if not isinstance(edu, dict):
            raise ResumeParseError("Each education entry must be an object.")
        for str_key in ("degree", "field", "institution", "year"):
            if not isinstance(edu.get(str_key), str):
                raise ResumeParseError(f"education.{str_key} must be a string.")

    return profile


def parse_resume_with_gemini(
    raw_text: str,
    config: ResumeConfig,
    budget: DailyBudget | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Parse resume text into the strict profile JSON via Gemini with 429 backoff and budget checks."""
    cleaned = normalize_text(raw_text)
    if not cleaned:
        raise ValueError("Resume text must not be empty.")
    if not config.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required to parse resumes.")

    tracker = budget or DailyBudget(config.gemini_daily_budget, config.budget_file)
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib_parse.quote(config.gemini_model, safe='')}:generateContent"
    )
    # Send only resume text to Gemini (no user identifiers or email addresses).
    payload = {
        "contents": [{"role": "user", "parts": [{"text": EXTRACTION_PROMPT + cleaned}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": RESUME_PROFILE_SCHEMA,
        },
    }
    body = json.dumps(payload).encode("utf-8")

    last_error: Exception | None = None
    tracker.consume()
    for attempt in range(config.max_retries + 1):
        req = urllib_request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": config.gemini_api_key,
            },
            method="POST",
        )
        try:
            with http_opener(req) as resp:
                response_data = json.loads(resp.read().decode("utf-8"))
            return _extract_profile_from_gemini_response(response_data)
        except urllib_error.HTTPError as exc:
            last_error = exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            code = exc.code
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            exc.close()
            if code not in (429, 503) or attempt >= config.max_retries:
                if err_body:
                    raise ResumeParseError(f"Gemini HTTP {code}: {err_body[:400]}") from exc
                raise
            delay = _compute_backoff(retry_after, config.base_backoff_seconds, attempt)
            sleep_fn(delay)

    raise ResumeParseError(f"Gemini request failed after retries: {last_error}")


def _compute_backoff(retry_after: str | None, base_seconds: float, attempt: int) -> float:
    """Honor numeric Retry-After header when present, otherwise use exponential backoff."""
    if retry_after:
        try:
            parsed = float(retry_after)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return base_seconds * (2**attempt)


def _extract_profile_from_gemini_response(response_data: dict[str, Any]) -> dict[str, Any]:
    """Decode and validate the JSON text returned by Gemini generateContent."""
    try:
        text = response_data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ResumeParseError(f"Unexpected Gemini response structure: {response_data!r}") from exc

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ResumeParseError(f"Gemini returned invalid JSON: {text!r}") from exc

    return validate_profile(parsed)


class SupabaseResumeStore:
    """Minimal PostgREST client for reading and caching rows in public.resumes."""

    def __init__(
        self,
        supabase_url: str,
        service_key: str,
        http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    ) -> None:
        if not supabase_url or not service_key:
            raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_KEY are required.")
        self.base_url = supabase_url.rstrip("/")
        self.service_key = service_key
        self.http_opener = http_opener

    def get_latest_resume(self, user_id: str) -> dict[str, Any] | None:
        """Fetch the most recent resume row for user_id, or None if not found."""
        query = urllib_parse.urlencode(
            {
                "user_id": f"eq.{user_id}",
                "select": "id,user_id,raw_text,profile_json,updated_at",
                "order": "updated_at.desc",
                "limit": "1",
            }
        )
        req = self._build_request(f"{self.base_url}/rest/v1/resumes?{query}", method="GET")
        with self.http_opener(req) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        return rows[0] if rows else None

    def upsert_resume(
        self,
        user_id: str,
        raw_text: str,
        profile_json: dict[str, Any],
        resume_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert or update a resume row and return the persisted record."""
        payload = json.dumps(
            {
                "user_id": user_id,
                "raw_text": raw_text,
                "profile_json": profile_json,
            }
        ).encode("utf-8")

        if resume_id:
            url = f"{self.base_url}/rest/v1/resumes?id=eq.{urllib_parse.quote(resume_id, safe='')}"
            method = "PATCH"
        else:
            url = f"{self.base_url}/rest/v1/resumes"
            method = "POST"

        req = self._build_request(
            url,
            method=method,
            data=payload,
            extra_headers={"Prefer": "return=representation"},
        )
        with self.http_opener(req) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        return rows[0] if isinstance(rows, list) and rows else rows

    def _build_request(
        self,
        url: str,
        method: str,
        data: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> urllib_request.Request:
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        return urllib_request.Request(url, data=data, headers=headers, method=method)


def _is_cache_valid(existing_row: dict[str, Any] | None, normalized_text: str, text_hash: str) -> bool:
    """Return True only if existing_row has a valid cached profile for the exact same text."""
    if not existing_row:
        return False
    cached_profile = existing_row.get("profile_json")
    if not isinstance(cached_profile, dict):
        return False

    # Match either the stored content hash or normalized raw_text so legacy rows still hit cache.
    same_text = (
        cached_profile.get("_source_hash") == text_hash
        or normalize_text(existing_row.get("raw_text") or "") == normalized_text
    )
    if not same_text:
        return False

    try:
        validate_profile(cached_profile)
        return True
    except ResumeParseError:
        return False


def sync_resume_profile(
    user_id: str,
    raw_text: str,
    config: ResumeConfig | None = None,
    store: SupabaseResumeStore | None = None,
    budget: DailyBudget | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Return cached resumes.profile_json if unchanged, or re-parse via Gemini and persist."""
    cfg = config or ResumeConfig.from_env()
    resume_store = store or SupabaseResumeStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    normalized = normalize_text(raw_text)
    if not normalized:
        raise ValueError("Resume text must not be empty.")
    text_hash = compute_text_hash(normalized)

    existing = resume_store.get_latest_resume(user_id)
    if _is_cache_valid(existing, normalized, text_hash):
        return existing["profile_json"]

    profile = parse_resume_with_gemini(
        normalized,
        config=cfg,
        budget=budget,
        http_opener=http_opener,
        sleep_fn=sleep_fn,
    )
    cached_payload = {**profile, "_source_hash": text_hash}
    resume_id = existing.get("id") if existing else None
    resume_store.upsert_resume(user_id, normalized, cached_payload, resume_id=resume_id)
    return cached_payload


def process_resume_file(
    user_id: str,
    file_path: str | Path,
    config: ResumeConfig | None = None,
    store: SupabaseResumeStore | None = None,
    budget: DailyBudget | None = None,
) -> dict[str, Any]:
    """Extract text from PDF/DOCX and sync the parsed profile to Supabase."""
    raw_text = extract_text(file_path)
    return sync_resume_profile(
        user_id=user_id,
        raw_text=raw_text,
        config=config,
        store=store,
        budget=budget,
    )


def _main() -> None:
    parser = argparse.ArgumentParser(description="Parse a PDF/DOCX resume and cache profile_json.")
    parser.add_argument("--user-id", required=True, help="Supabase user UUID")
    parser.add_argument("--file", required=True, help="Path to .pdf or .docx resume")
    args = parser.parse_args()

    profile = process_resume_file(user_id=args.user_id, file_path=args.file)
    print(json.dumps(profile, indent=2))


if __name__ == "__main__":
    _main()

"""Shared types, polite HTTP/HTML utilities, and Gemini JSON helper for job sources."""

from __future__ import annotations

from html import unescape
from html.parser import HTMLParser
import json
import os
import time
from typing import Any, Callable, Mapping, TypedDict
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
from urllib.robotparser import RobotFileParser

from workers.resume import DailyBudget, ResumeConfig, _compute_backoff, normalize_text

DEFAULT_USER_AGENT = "JobMonitorBot/1.0 (+https://github.com/job-monitor)"
DEFAULT_DELAY_SECONDS = 0.5


class Job(TypedDict):
    """Common Job shape returned by every source adapter (SPEC.md Section 4)."""

    source: str
    company: str
    title: str
    location: str
    url: str
    description: str
    posted_at: str | None


class RobotsDisallowedError(RuntimeError):
    """Raised when robots.txt disallows scraping the target URL."""


class _TextExtractor(HTMLParser):
    """Minimal stdlib HTML-to-text parser inserting newlines at block boundaries."""

    _BLOCK_TAGS = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if data:
            self._parts.append(data)

    def get_text(self) -> str:
        return normalize_text("".join(self._parts))


def html_to_text(raw_html: str) -> str:
    """Strip HTML tags and normalize whitespace into plain text."""
    if not raw_html:
        return ""
    parser = _TextExtractor()
    # Unescape first because Greenhouse returns entity-encoded HTML tags (&lt;p&gt;...).
    parser.feed(unescape(raw_html))
    parser.close()
    return parser.get_text()


def make_job(
    source: str,
    company: str,
    title: str,
    location: str,
    url: str,
    description: str,
    posted_at: str | None,
) -> Job:
    """Construct a normalized Job dictionary matching SPEC.md."""
    return Job(
        source=source.strip(),
        company=company.strip(),
        title=title.strip(),
        location=location.strip(),
        url=url.strip(),
        description=description.strip(),
        posted_at=posted_at.strip() if isinstance(posted_at, str) and posted_at.strip() else None,
    )


def get_http_opener(config: Mapping[str, Any] | None) -> Callable[[urllib_request.Request], Any]:
    """Return injectable http_opener from config or default urllib.request.urlopen."""
    if config and callable(config.get("http_opener")):
        return config["http_opener"]
    return urllib_request.urlopen


def get_sleep_fn(config: Mapping[str, Any] | None) -> Callable[[float], None]:
    """Return injectable sleep function from config or time.sleep."""
    if config and callable(config.get("sleep_fn")):
        return config["sleep_fn"]
    return time.sleep


def polite_delay(config: Mapping[str, Any] | None) -> None:
    """Sleep for configured delay_seconds (default 0.5s) before making a request."""
    delay = DEFAULT_DELAY_SECONDS
    if config and "delay_seconds" in config:
        delay = float(config["delay_seconds"])
    if delay > 0:
        get_sleep_fn(config)(delay)


def is_allowed_by_robots(
    url: str,
    user_agent: str = DEFAULT_USER_AGENT,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> bool:
    """Fetch and evaluate /robots.txt for url; allow when robots.txt is absent."""
    parsed = urllib_parse.urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return False
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    req = urllib_request.Request(robots_url, headers={"User-Agent": user_agent}, method="GET")
    try:
        with http_opener(req) as resp:
            content = resp.read().decode("utf-8", errors="replace")
    except urllib_error.HTTPError as exc:
        code = exc.code
        exc.close()
        # Standard robots.txt semantics: 4xx (except 401/403) means no restrictions.
        if code in (401, 403):
            return False
        return True
    except urllib_error.URLError:
        return True

    rp = RobotFileParser()
    rp.parse(content.splitlines())
    return rp.can_fetch(user_agent, url)


def fetch_text_url(
    url: str,
    config: Mapping[str, Any] | None = None,
    check_robots: bool = False,
) -> str:
    """Fetch a URL as UTF-8 text after optional robots.txt check and polite delay."""
    opener = get_http_opener(config)
    user_agent = str((config or {}).get("user_agent", DEFAULT_USER_AGENT))
    if check_robots and not is_allowed_by_robots(url, user_agent=user_agent, http_opener=opener):
        raise RobotsDisallowedError(f"Blocked by robots.txt: {url}")

    polite_delay(config)
    req = urllib_request.Request(
        url,
        headers={"User-Agent": user_agent, "Accept": "application/json, text/html"},
        method="GET",
    )
    with opener(req) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_json(url: str, config: Mapping[str, Any] | None = None) -> Any:
    """Fetch and decode JSON from a public ATS endpoint with a polite delay."""
    raw = fetch_text_url(url, config=config, check_robots=False)
    return json.loads(raw)


def call_gemini_json(
    prompt: str,
    response_schema: dict[str, Any],
    config: ResumeConfig,
    budget: DailyBudget | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Call Gemini generateContent with strict JSON schema, 429 backoff, and budget tracking."""
    if not config.gemini_api_key:
        raise ValueError("GEMINI_API_KEY is required.")

    tracker = budget or DailyBudget(config.gemini_daily_budget, config.budget_file)
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite").strip()
    models_to_try = [config.gemini_model]
    if fallback_model and fallback_model != config.gemini_model:
        models_to_try.append(fallback_model)

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": response_schema,
        },
    }
    body = json.dumps(payload).encode("utf-8")

    last_error: Exception | None = None
    tracker.consume()
    for model_idx, model_name in enumerate(models_to_try):
        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib_parse.quote(model_name, safe='')}:generateContent"
        )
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
                    data = json.loads(resp.read().decode("utf-8"))
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text)
            except urllib_error.HTTPError as exc:
                last_error = exc
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                code = exc.code
                err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                exc.close()
                if code in (429, 503) and attempt >= config.max_retries and model_idx < len(models_to_try) - 1:
                    break
                if code not in (429, 503) or attempt >= config.max_retries:
                    if err_body:
                        raise RuntimeError(f"Gemini HTTP {code}: {err_body[:400]}") from exc
                    raise
                sleep_fn(_compute_backoff(retry_after, config.base_backoff_seconds, attempt))

    raise RuntimeError(f"Gemini request failed after retries: {last_error}")

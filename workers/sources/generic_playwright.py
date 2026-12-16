"""Playwright + Gemini fallback adapter for career sites without a known ATS."""

from __future__ import annotations

import os
import sys
from typing import Any, Callable, Mapping
from urllib import parse as urllib_parse

from workers.resume import DailyBudget, ResumeConfig
from workers.sources._common import (
    DEFAULT_USER_AGENT,
    Job,
    RobotsDisallowedError,
    call_gemini_json,
    get_http_opener,
    get_sleep_fn,
    is_allowed_by_robots,
    make_job,
    polite_delay,
)
from workers.sources.detector import detect_ats

FALLBACK_JOBS_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "jobs": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "location": {"type": "STRING"},
                    "url": {"type": "STRING"},
                    "description": {"type": "STRING"},
                    "posted_at": {"type": "STRING"},
                },
                "required": ["title", "location", "url", "description", "posted_at"],
            },
        }
    },
    "required": ["jobs"],
}

_MAX_PAGE_CHARS = 15000
_MAX_LINKS = 150


def _launch_chromium(playwright: Any) -> Any:
    """Launch Playwright Chromium, preferring signed system browsers on Windows."""
    configured = os.environ.get("PLAYWRIGHT_CHANNEL", "").strip()
    if configured:
        return playwright.chromium.launch(headless=True, channel=configured)

    if sys.platform == "win32":
        # Signed Edge/Chrome avoid Windows Smart App Control blocks on unsigned headless-shell.
        for channel in ("msedge", "chrome"):
            try:
                return playwright.chromium.launch(headless=True, channel=channel)
            except Exception:
                continue

    return playwright.chromium.launch(headless=True)


def _render_with_playwright(url: str, user_agent: str) -> tuple[str, list[tuple[str, str]]]:
    """Render a JS-heavy career page with Playwright and return (visible_text, links)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ImportError(
            "playwright is required for generic_playwright fallback. Install requirements.txt."
        ) from exc

    with sync_playwright() as p:
        browser = _launch_chromium(p)
        try:
            page = browser.new_page(user_agent=user_agent)
            # Use domcontentloaded so analytics/beacons never hang indefinitely on networkidle.
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            try:
                page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:
                page.wait_for_timeout(2500)
            visible_text = page.inner_text("body")
            raw_links = page.eval_on_selector_all(
                "a[href]",
                f"""els => {{
                    const contentLinks = els.filter(e => !e.closest('header, nav, footer'));
                    const pool = contentLinks.length >= 3 ? contentLinks : els;
                    return pool.slice(0, {_MAX_LINKS}).map(e => [e.innerText.trim(), e.getAttribute('href') || '']);
                }}""",
            )
            links = [(str(t), str(h)) for t, h in raw_links if h]
            return visible_text, links
        finally:
            browser.close()


def _build_extraction_prompt(
    company: str,
    careers_url: str,
    visible_text: str,
    links: list[tuple[str, str]],
) -> str:
    """Format rendered career page text and links into a strict Gemini extraction prompt."""
    formatted_links = "\n".join(f"- {text or '(link)'}: {href}" for text, href in links[:_MAX_LINKS])
    trimmed_text = visible_text[:_MAX_PAGE_CHARS]
    return (
        f"Extract all open job listings for '{company}' from the career page below.\n"
        f"Base URL: {careers_url}\n"
        "Return an empty jobs array if no job postings appear. "
        "Use empty string for unknown location, description, or posted_at.\n\n"
        f"Links:\n{formatted_links}\n\n"
        f"Page text:\n{trimmed_text}"
    )


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Extract jobs from an unknown career page using Playwright and Gemini.

    Only runs when no supported ATS is detected for config['careers_url'].
    """
    careers_url = str(config.get("careers_url") or "").strip()
    if not careers_url:
        raise ValueError("generic_playwright config requires 'careers_url'.")

    detected_ats, _ = detect_ats(careers_url)
    if detected_ats is not None:
        raise ValueError(
            f"generic_playwright fallback only runs when no ATS is detected "
            f"(detected '{detected_ats}' for {careers_url})."
        )

    opener = get_http_opener(config)
    sleep_fn = get_sleep_fn(config)
    user_agent = str(config.get("user_agent", DEFAULT_USER_AGENT))
    if not is_allowed_by_robots(careers_url, user_agent=user_agent, http_opener=opener):
        raise RobotsDisallowedError(f"Blocked by robots.txt: {careers_url}")

    polite_delay(config)
    page_loader: Callable[[str, str], tuple[str, list[tuple[str, str]]]] = (
        config.get("page_loader")
        if callable(config.get("page_loader"))
        else _render_with_playwright
    )
    visible_text, links = page_loader(careers_url, user_agent)

    company = str(config.get("company") or config.get("name") or careers_url)
    gemini_cfg = config.get("gemini_config") or ResumeConfig.from_env()
    budget: DailyBudget | None = config.get("budget")

    prompt = _build_extraction_prompt(company, careers_url, visible_text, links)
    parsed = call_gemini_json(
        prompt=prompt,
        response_schema=FALLBACK_JOBS_SCHEMA,
        config=gemini_cfg,
        budget=budget,
        http_opener=opener,
        sleep_fn=sleep_fn,
    )

    jobs: list[Job] = []
    for item in parsed.get("jobs", []):
        title = str(item.get("title") or "").strip()
        raw_url = str(item.get("url") or "").strip()
        if not title:
            continue
        abs_url = urllib_parse.urljoin(careers_url, raw_url) if raw_url else careers_url
        jobs.append(
            make_job(
                source="generic_playwright",
                company=company,
                title=title,
                location=str(item.get("location") or ""),
                url=abs_url,
                description=str(item.get("description") or ""),
                posted_at=str(item.get("posted_at") or "") or None,
            )
        )
    return jobs

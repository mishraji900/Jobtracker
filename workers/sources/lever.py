"""Lever public postings API source adapter."""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Mapping
from urllib import parse as urllib_parse

from workers.sources._common import Job, fetch_json, html_to_text, make_job
from workers.resume import normalize_text

_LEVER_URL_RE = re.compile(
    r"https?://(?:jobs(?:\.eu)?|api(?:\.eu)?)\.lever\.co/(?:v0/postings/)?([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


def extract_company_slug(config: Mapping[str, Any]) -> tuple[str, str]:
    """Return (slug, api_host) from config['slug'] or config['careers_url']."""
    slug = str(config.get("slug") or "").strip()
    careers_url = str(config.get("careers_url") or "").strip()
    api_host = "api.eu.lever.co" if ".eu.lever.co" in careers_url.lower() else "api.lever.co"

    if slug:
        return slug, api_host
    if not careers_url:
        raise ValueError("Lever config requires 'slug' or 'careers_url'.")

    match = _LEVER_URL_RE.search(careers_url)
    if match:
        return match.group(1), api_host

    raise ValueError(f"Could not extract Lever company slug from URL: {careers_url}")


def _ms_to_iso(created_at_ms: Any) -> str | None:
    """Convert Lever's millisecond epoch timestamp to an ISO-8601 UTC string."""
    if not isinstance(created_at_ms, (int, float)) or isinstance(created_at_ms, bool):
        return None
    dt = datetime.fromtimestamp(created_at_ms / 1000.0, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Fetch open jobs from Lever's public postings API."""
    slug, api_host = extract_company_slug(config)
    company = str(config.get("company") or config.get("name") or slug)
    endpoint = f"https://{api_host}/v0/postings/{urllib_parse.quote(slug, safe='')}?mode=json"
    postings = fetch_json(endpoint, config=config)

    jobs: list[Job] = []
    for item in postings if isinstance(postings, list) else []:
        categories = item.get("categories") or {}
        location = categories.get("location") or item.get("workplaceType") or ""
        description = item.get("descriptionPlain") or html_to_text(str(item.get("description") or ""))
        jobs.append(
            make_job(
                source="lever",
                company=company,
                title=str(item.get("text") or ""),
                location=str(location),
                url=str(item.get("hostedUrl") or item.get("applyUrl") or ""),
                description=normalize_text(str(description)),
                posted_at=_ms_to_iso(item.get("createdAt")),
            )
        )
    return jobs

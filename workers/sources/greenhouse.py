"""Greenhouse public job board source adapter."""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib import parse as urllib_parse

from workers.sources._common import Job, fetch_json, html_to_text, make_job

_GREENHOUSE_URL_RE = re.compile(
    r"https?://(?:boards|job-boards(?:\.eu)?)\.greenhouse\.io/(?:v1/boards/)?([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_GREENHOUSE_API_RE = re.compile(
    r"https?://boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def extract_board_token(config: Mapping[str, Any]) -> str:
    """Resolve the Greenhouse board token from config['token'] or config['careers_url']."""
    token = str(config.get("token") or "").strip()
    if token:
        return token

    careers_url = str(config.get("careers_url") or "").strip()
    if not careers_url:
        raise ValueError("Greenhouse config requires 'token' or 'careers_url'.")

    parsed = urllib_parse.urlsplit(careers_url)
    query_token = urllib_parse.parse_qs(parsed.query).get("for", [None])[0]
    if query_token and "greenhouse.io" in parsed.netloc.lower():
        return query_token.strip()

    for pattern in (_GREENHOUSE_API_RE, _GREENHOUSE_URL_RE):
        match = pattern.search(careers_url)
        if match and match.group(1).lower() != "embed":
            return match.group(1)

    raise ValueError(f"Could not extract Greenhouse board token from URL: {careers_url}")


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Fetch open jobs from Greenhouse's public boards API."""
    token = extract_board_token(config)
    company = str(config.get("company") or config.get("name") or token)
    endpoint = f"https://boards-api.greenhouse.io/v1/boards/{urllib_parse.quote(token, safe='')}/jobs?content=true"
    payload = fetch_json(endpoint, config=config)

    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        location = (item.get("location") or {}).get("name") or ""
        posted_at = item.get("first_published") or item.get("updated_at") or None
        jobs.append(
            make_job(
                source="greenhouse",
                company=company,
                title=str(item.get("title") or ""),
                location=str(location),
                url=str(item.get("absolute_url") or ""),
                description=html_to_text(str(item.get("content") or "")),
                posted_at=str(posted_at) if posted_at else None,
            )
        )
    return jobs

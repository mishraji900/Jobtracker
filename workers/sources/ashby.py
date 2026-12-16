"""Ashby public posting API source adapter."""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib import parse as urllib_parse

from workers.resume import normalize_text
from workers.sources._common import Job, fetch_json, html_to_text, make_job

_ASHBY_URL_RE = re.compile(
    r"https?://(?:jobs|api)\.ashbyhq\.com/(?:posting-api/job-board/)?([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


def extract_board_name(config: Mapping[str, Any]) -> str:
    """Resolve the Ashby job board slug from config['board'] or config['careers_url']."""
    board = str(config.get("board") or "").strip()
    if board:
        return board

    careers_url = str(config.get("careers_url") or "").strip()
    if not careers_url:
        raise ValueError("Ashby config requires 'board' or 'careers_url'.")

    match = _ASHBY_URL_RE.search(careers_url)
    if match:
        return match.group(1)

    raise ValueError(f"Could not extract Ashby board name from URL: {careers_url}")


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Fetch open jobs from Ashby's public posting API."""
    board = extract_board_name(config)
    company = str(config.get("company") or config.get("name") or board)
    endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{urllib_parse.quote(board, safe='')}"
    payload = fetch_json(endpoint, config=config)

    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        if item.get("isListed") is False:
            continue
        location = item.get("location") or item.get("locationName") or (
            "Remote" if item.get("isRemote") else ""
        )
        description = item.get("descriptionPlain") or html_to_text(
            str(item.get("descriptionHtml") or "")
        )
        posted_at = item.get("publishedAt") or None
        jobs.append(
            make_job(
                source="ashby",
                company=company,
                title=str(item.get("title") or ""),
                location=str(location),
                url=str(item.get("jobUrl") or item.get("applyUrl") or ""),
                description=normalize_text(str(description)),
                posted_at=str(posted_at) if posted_at else None,
            )
        )
    return jobs

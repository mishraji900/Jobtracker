"""Workable public widget API source adapter."""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib import parse as urllib_parse

from workers.sources._common import Job, fetch_json, html_to_text, make_job

_WORKABLE_APPLY_RE = re.compile(
    r"https?://apply\.workable\.com/(?:api/v\d+/(?:widget/)?accounts/)?([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_WORKABLE_SUBDOMAIN_RE = re.compile(
    r"https?://([A-Za-z0-9_-]+)\.workable\.com",
    re.IGNORECASE,
)


def extract_account_slug(config: Mapping[str, Any]) -> str:
    """Resolve the Workable account slug from config['account'] or config['careers_url']."""
    account = str(config.get("account") or "").strip()
    if account:
        return account

    careers_url = str(config.get("careers_url") or "").strip()
    if not careers_url:
        raise ValueError("Workable config requires 'account' or 'careers_url'.")

    for pattern in (_WORKABLE_APPLY_RE, _WORKABLE_SUBDOMAIN_RE):
        match = pattern.search(careers_url)
        if match and match.group(1).lower() not in {"apply", "www"}:
            return match.group(1)

    raise ValueError(f"Could not extract Workable account from URL: {careers_url}")


def _format_location(item: Mapping[str, Any]) -> str:
    """Build a readable location string from Workable location fields."""
    parts = [str(item.get(k) or "").strip() for k in ("city", "state", "country")]
    joined = ", ".join(p for p in parts if p)
    if item.get("telecommuting"):
        return f"{joined} (Remote)" if joined else "Remote"
    return joined


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Fetch open jobs from Workable's public widget JSON endpoint."""
    account = extract_account_slug(config)
    company = str(config.get("company") or config.get("name") or account)
    endpoint = (
        f"https://apply.workable.com/api/v1/widget/accounts/"
        f"{urllib_parse.quote(account, safe='')}?details=true"
    )
    payload = fetch_json(endpoint, config=config)

    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        posted_at = item.get("published_on") or None
        jobs.append(
            make_job(
                source="workable",
                company=company,
                title=str(item.get("title") or ""),
                location=_format_location(item),
                url=str(item.get("url") or item.get("shortlink") or ""),
                description=html_to_text(str(item.get("description") or "")),
                posted_at=str(posted_at) if posted_at else None,
            )
        )
    return jobs

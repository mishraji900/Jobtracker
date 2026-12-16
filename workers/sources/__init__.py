"""Source adapters and ATS routing for Job Monitor."""

from __future__ import annotations

from typing import Any, Callable, Mapping

from workers.sources import (
    ashby,
    generic_playwright,
    greenhouse,
    lever,
    telegram,
    workable,
)
from workers.sources._common import Job, RobotsDisallowedError
from workers.sources.detector import detect_ats, probe_ats

_ADAPTERS: dict[str, Callable[[Mapping[str, Any]], list[Job]]] = {
    "greenhouse": greenhouse.fetch,
    "lever": lever.fetch,
    "ashby": ashby.fetch,
    "workable": workable.fetch,
}


def fetch_company_jobs(config: Mapping[str, Any], probe_html: bool = False) -> list[Job]:
    """Detect the company's ATS (if any) and route to the appropriate source adapter.

    Playwright + Gemini fallback only runs when no ATS is detected.
    """
    explicit_ats = str(config.get("ats_type") or "").strip().lower()
    if explicit_ats in _ADAPTERS:
        return _ADAPTERS[explicit_ats](config)

    careers_url = str(config.get("careers_url") or "").strip()
    should_probe = probe_html or bool(config.get("probe_html", False))
    ats_type, token = (
        probe_ats(careers_url, config=config) if should_probe else detect_ats(careers_url)
    )

    if ats_type in _ADAPTERS:
        enriched = dict(config)
        if token:
            token_key = {
                "greenhouse": "token",
                "lever": "slug",
                "ashby": "board",
                "workable": "account",
            }[ats_type]
            enriched.setdefault(token_key, token)
        return _ADAPTERS[ats_type](enriched)

    return generic_playwright.fetch(config)


__all__ = [
    "Job",
    "RobotsDisallowedError",
    "detect_ats",
    "fetch_company_jobs",
    "probe_ats",
    "telegram",
]

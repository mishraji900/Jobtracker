"""ATS detector from career site URLs and optional embedded HTML."""

from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from workers.sources import ashby, greenhouse, lever, workable
from workers.sources._common import RobotsDisallowedError, fetch_text_url

_ATS_EXTRACTORS: tuple[tuple[str, Callable[[Mapping[str, Any]], str]], ...] = (
    ("greenhouse", greenhouse.extract_board_token),
    ("lever", lambda cfg: lever.extract_company_slug(cfg)[0]),
    ("ashby", ashby.extract_board_name),
    ("workable", workable.extract_account_slug),
)

_EMBED_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "greenhouse",
        re.compile(
            r"https?://(?:boards|job-boards(?:\.eu)?)\.greenhouse\.io/[^\s\"'<>]+",
            re.IGNORECASE,
        ),
    ),
    (
        "lever",
        re.compile(r"https?://jobs(?:\.eu)?\.lever\.co/[A-Za-z0-9_.-]+", re.IGNORECASE),
    ),
    (
        "ashby",
        re.compile(r"https?://jobs\.ashbyhq\.com/[A-Za-z0-9_.-]+", re.IGNORECASE),
    ),
    (
        "workable",
        re.compile(r"https?://apply\.workable\.com/[A-Za-z0-9_-]+", re.IGNORECASE),
    ),
)


def detect_ats(careers_url: str, html: str | None = None) -> tuple[str | None, str | None]:
    """Detect supported ATS type and board/slug from careers_url or embedded HTML."""
    url = (careers_url or "").strip()
    if url:
        for ats_type, extractor in _ATS_EXTRACTORS:
            try:
                token = extractor({"careers_url": url})
                if token:
                    return ats_type, token
            except ValueError:
                continue

    if html:
        for ats_type, pattern in _EMBED_URL_PATTERNS:
            for match in pattern.finditer(html):
                found_url = match.group(0)
                detected, token = detect_ats(found_url)
                if detected == ats_type and token:
                    return detected, token

    return None, None


def probe_ats(
    careers_url: str,
    config: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Detect ATS from URL first, then inspect page HTML (respecting robots.txt) if unknown."""
    ats_type, token = detect_ats(careers_url)
    if ats_type is not None:
        return ats_type, token

    try:
        html = fetch_text_url(careers_url, config=config, check_robots=True)
    except RobotsDisallowedError:
        raise
    except Exception:
        return None, None

    return detect_ats(careers_url, html=html)

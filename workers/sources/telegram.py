"""Telegram channel source adapter using Telethon + batched Gemini extraction."""

from __future__ import annotations

import asyncio
from datetime import timezone
from difflib import SequenceMatcher
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping

from workers.resume import DailyBudget, ResumeConfig, load_dotenv, normalize_text
from workers.sources import ashby, greenhouse, lever, workable
from workers.sources._common import (
    Job,
    call_gemini_json,
    fetch_text_url,
    get_http_opener,
    get_sleep_fn,
    html_to_text,
    make_job,
)
from workers.sources.detector import detect_ats

TELEGRAM_BATCH_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "jobs": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "message_index": {"type": "INTEGER"},
                    "is_job": {"type": "BOOLEAN"},
                    "company": {"type": "STRING"},
                    "title": {"type": "STRING"},
                    "location": {"type": "STRING"},
                    "url": {"type": "STRING"},
                    "description": {"type": "STRING"},
                    "posted_at": {"type": "STRING"},
                },
                "required": [
                    "message_index",
                    "is_job",
                    "company",
                    "title",
                    "location",
                    "url",
                    "description",
                    "posted_at",
                ],
            },
        }
    },
    "required": ["jobs"],
}

_MAX_MSG_CHARS = 1500
_MAX_LINK_DESC_CHARS = 4000
_ATS_FETCHERS: dict[str, Callable[[Mapping[str, Any]], list[Job]]] = {
    "greenhouse": greenhouse.fetch,
    "lever": lever.fetch,
    "ashby": ashby.fetch,
    "workable": workable.fetch,
}
_LINKEDIN_HOST_RE = re.compile(r"(?:^|\.)linkedin\.com$", re.IGNORECASE)


def normalize_channel_handle(raw_handle: str) -> str:
    """Normalize a Telegram channel handle or t.me URL into a bare handle without '@'."""
    handle = raw_handle.strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if handle.lower().startswith(prefix):
            handle = handle[len(prefix) :]
            break
    handle = handle.lstrip("@").split("/")[0].split("?")[0].strip()
    if not handle:
        raise ValueError(f"Invalid Telegram channel handle: {raw_handle!r}")
    return handle


def _extract_handles(config: Mapping[str, Any]) -> list[str]:
    """Extract normalized channel handles from config['channels'] or config['handle']."""
    raw_channels = config.get("channels")
    handles: list[str] = []
    if isinstance(raw_channels, list):
        for entry in raw_channels:
            if isinstance(entry, Mapping):
                val = entry.get("handle") or ""
            else:
                val = str(entry)
            if str(val).strip():
                handles.append(normalize_channel_handle(str(val)))
    elif config.get("handle"):
        handles.append(normalize_channel_handle(str(config["handle"])))

    if not handles:
        raise ValueError("Telegram config requires non-empty 'channels' or 'handle'.")
    return list(dict.fromkeys(handles))


def _load_state(state_path: Path) -> dict[str, int]:
    """Load per-channel last_message_id cursor from disk."""
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): int(v) for k, v in data.items() if isinstance(v, int)}
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return {}


def _save_state(state_path: Path, state: Mapping[str, int]) -> None:
    """Persist per-channel last_message_id cursor to disk."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(dict(state), indent=2), encoding="utf-8")


async def _telethon_collect(
    handles: list[str],
    last_ids: Mapping[str, int],
    max_per_channel: int,
    api_id: int,
    api_hash: str,
    session: str,
) -> dict[str, list[dict[str, Any]]]:
    """Connect via Telethon StringSession and read messages newer than min_id."""
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError as exc:
        raise ImportError("telethon is required for Telegram source. Install requirements.txt.") from exc

    collected: dict[str, list[dict[str, Any]]] = {}
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("TG_SESSION is invalid or expired. Regenerate TG_SESSION locally.")
        for handle in handles:
            entity: str | int = int(handle) if handle.lstrip("-").isdigit() else handle
            min_id = last_ids.get(handle, 0)
            msgs: list[dict[str, Any]] = []
            async for msg in client.iter_messages(
                entity,
                min_id=min_id,
                limit=max_per_channel,
            ):
                text = normalize_text(msg.message or "")
                if not text:
                    continue
                date_iso = (
                    msg.date.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    if msg.date
                    else None
                )
                msgs.append({"id": int(msg.id), "text": text, "date": date_iso})
            # Process oldest-to-newest for consistent ordering and cursor advancement.
            msgs.reverse()
            collected[handle] = msgs
    finally:
        await client.disconnect()
    return collected


def _build_batch_prompt(items: list[dict[str, Any]]) -> str:
    """Build a single batched Gemini prompt for all new Telegram channel posts."""
    serialized = [
        {
            "message_index": idx,
            "channel": item["channel"],
            "date": item.get("date") or "",
            "text": item["text"][:_MAX_MSG_CHARS],
        }
        for idx, item in enumerate(items)
    ]
    return (
        "You are filtering and extracting job postings from Telegram channel messages.\n"
        "For each message, decide if it is an actual job posting (is_job=true) or noise/chatter/promo "
        "(is_job=false). Ignore non-job posts by setting is_job=false (or omitting them).\n"
        "For job posts, extract: company, title, location, url (empty string if none in post), "
        "concise description, and posted_at (ISO date/timestamp or empty string). "
        "Keep message_index aligned with the input.\n\n"
        f"Messages:\n{json.dumps(serialized, ensure_ascii=False)}"
    )


def _public_web_collect(
    handles: list[str],
    last_ids: Mapping[str, int],
    max_per_channel: int,
    config: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """Fallback collector reading public https://t.me/s/<handle> channel web previews."""
    collected: dict[str, list[dict[str, Any]]] = {}
    for handle in handles:
        if handle.lstrip("-").isdigit():
            # Numeric private channel IDs cannot be read from public t.me/s/ web previews.
            collected[handle] = []
            continue
        url = f"https://t.me/s/{handle}"
        try:
            html = fetch_text_url(url, config=config, check_robots=False)
        except Exception:
            collected[handle] = []
            continue

        min_id = int(last_ids.get(handle, 0))
        msgs: list[dict[str, Any]] = []
        for chunk in html.split('data-post="')[1:]:
            post_match = re.match(r'[^"/]+/(\d+)"', chunk)
            if not post_match:
                continue
            msg_id = int(post_match.group(1))
            if msg_id <= min_id:
                continue
            text_match = re.search(r"tgme_widget_message_text[^>]*>(.*?)</div>", chunk, re.S | re.I)
            if not text_match:
                continue
            body_html = text_match.group(1)
            links = [
                href
                for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', body_html, re.I)
                if not re.match(r"^https?://(?:t\.me|telegram\.me)/", href, re.I)
            ]
            plain = html_to_text(re.sub(r"<br\s*/?>", "\n", body_html, flags=re.I))
            if not plain:
                continue
            if links:
                plain = f"{plain}\nLinks: {' '.join(dict.fromkeys(links))}"
            time_match = re.search(r'<time[^>]*datetime=["\']([^"\']+)["\']', chunk, re.I)
            msgs.append({"id": msg_id, "text": plain, "date": time_match.group(1) if time_match else None})

        collected[handle] = msgs[-max_per_channel:]
    return collected


def fetch(config: Mapping[str, Any]) -> list[Job]:
    """Fetch new Telegram channel messages since last run and extract Jobs in one Gemini call."""
    load_dotenv()
    handles = _extract_handles(config)
    state_path = Path(
        config.get("state_file") or os.environ.get("TG_STATE_FILE", ".telegram_state.json")
    )
    last_ids = dict(config.get("last_message_ids") or _load_state(state_path))
    max_per_channel = int(
        config.get("max_messages_per_channel") or os.environ.get("TG_MAX_MESSAGES", "100")
    )

    fetcher: Callable[[list[str], Mapping[str, int], int], dict[str, list[dict[str, Any]]]] | None = (
        config.get("message_fetcher")
    )
    if callable(fetcher):
        per_channel = fetcher(handles, last_ids, max_per_channel)
    else:
        api_id = int(config.get("api_id") or os.environ.get("TG_API_ID") or 0)
        api_hash = str(config.get("api_hash") or os.environ.get("TG_API_HASH") or "").strip()
        session = str(config.get("session") or os.environ.get("TG_SESSION") or "").strip()
        if api_id and api_hash and session:
            per_channel = asyncio.run(
                _telethon_collect(handles, last_ids, max_per_channel, api_id, api_hash, session)
            )
        elif any(not h.lstrip("-").isdigit() for h in handles):
            per_channel = _public_web_collect(handles, last_ids, max_per_channel, config)
        else:
            raise ValueError("TG_API_ID, TG_API_HASH, and TG_SESSION are required for private channels.")

    batch_items: list[dict[str, Any]] = []
    max_seen_ids = dict(last_ids)
    for handle in handles:
        for msg in per_channel.get(handle, []):
            msg_id = int(msg["id"])
            if msg_id <= last_ids.get(handle, 0):
                continue
            max_seen_ids[handle] = max(max_seen_ids.get(handle, 0), msg_id)
            text = normalize_text(str(msg.get("text") or ""))
            if not text:
                continue
            batch_items.append(
                {
                    "channel": handle,
                    "id": msg_id,
                    "text": text,
                    "date": msg.get("date"),
                    "fallback_url": f"https://t.me/{handle}/{msg_id}",
                }
            )

    if not batch_items:
        return []

    gemini_cfg = config.get("gemini_config") or ResumeConfig.from_env()
    budget: DailyBudget | None = config.get("budget")
    parsed = call_gemini_json(
        prompt=_build_batch_prompt(batch_items),
        response_schema=TELEGRAM_BATCH_SCHEMA,
        config=gemini_cfg,
        budget=budget,
        http_opener=get_http_opener(config),
        sleep_fn=get_sleep_fn(config),
    )

    jobs: list[Job] = []
    for entry in parsed.get("jobs", []):
        if not entry.get("is_job"):
            continue
        idx = entry.get("message_index")
        if not isinstance(idx, int) or idx < 0 or idx >= len(batch_items):
            continue
        src_msg = batch_items[idx]
        title = str(entry.get("title") or "").strip()
        if not title:
            continue
        company = str(entry.get("company") or "").strip() or f"@{src_msg['channel']}"
        url = str(entry.get("url") or "").strip() or src_msg["fallback_url"]
        posted_at = str(entry.get("posted_at") or "").strip() or src_msg.get("date")
        description = str(entry.get("description") or "").strip() or src_msg["text"]
        raw_job = make_job(
            source="telegram",
            company=company,
            title=title,
            location=str(entry.get("location") or ""),
            url=url,
            description=description,
            posted_at=posted_at,
        )
        if config.get("resolve_links", True):
            raw_job = _enrich_job_from_link(raw_job, config)
        jobs.append(raw_job)

    # Advance cursors only after Gemini succeeds so failed runs do not drop unread posts.
    if config.get("persist_state", True) and "last_message_ids" not in config:
        _save_state(state_path, max_seen_ids)
    elif isinstance(config.get("last_message_ids"), dict):
        config["last_message_ids"].update(max_seen_ids)

    return jobs


def _title_similarity(a: str, b: str) -> float:
    """Compute normalized similarity between two job titles."""
    a_norm = re.sub(r"[^a-z0-9]+", " ", a.lower()).strip()
    b_norm = re.sub(r"[^a-z0-9]+", " ", b.lower()).strip()
    if not a_norm or not b_norm:
        return 0.0
    if a_norm == b_norm or a_norm in b_norm or b_norm in a_norm:
        return 1.0
    a_toks = set(a_norm.split())
    b_toks = set(b_norm.split())
    jaccard = len(a_toks & b_toks) / max(1, len(a_toks | b_toks))
    return 0.5 * SequenceMatcher(None, a_norm, b_norm).ratio() + 0.5 * jaccard


def _pick_matching_ats_job(target_url: str, target_title: str, ats_jobs: list[Job]) -> Job | None:
    """Match the specific ATS job by exact job URL first, then by job title similarity."""
    clean_url = target_url.rstrip("/").split("?")[0].lower()
    for candidate in ats_jobs:
        cand_url = candidate["url"].rstrip("/").split("?")[0].lower()
        # Only exact job-URL match short-circuits; board-root links must match by job title.
        if cand_url and cand_url == clean_url:
            return candidate

    best_job: Job | None = None
    best_score = 0.55
    for candidate in ats_jobs:
        sim = _title_similarity(target_title, candidate["title"])
        if sim >= best_score:
            best_score = sim
            best_job = candidate
    return best_job


def _extract_relevant_page_section(page_text: str, title: str) -> str:
    """Extract job description text matching title from an opened career/posting page."""
    if not page_text:
        return ""
    lower_text = page_text.lower()
    lower_title = title.lower().strip()
    pos = lower_text.find(lower_title)
    if pos >= 0:
        return page_text[pos : pos + _MAX_LINK_DESC_CHARS].strip()

    # Fallback: match on significant title tokens when exact title phrasing differs slightly.
    tokens = [tok for tok in re.findall(r"[a-z0-9]+", lower_title) if len(tok) > 2]
    if tokens:
        for idx, line in enumerate(page_text.splitlines()):
            line_lower = line.lower()
            if sum(1 for t in tokens if t in line_lower) >= max(1, len(tokens) // 2):
                snippet = "\n".join(page_text.splitlines()[idx:])
                return snippet[:_MAX_LINK_DESC_CHARS].strip()

    return page_text[:_MAX_LINK_DESC_CHARS].strip()


def _enrich_job_from_link(job: Job, config: Mapping[str, Any]) -> Job:
    """Open an external job posting link from Telegram and enrich Job details by job title."""
    url = job["url"]
    if not url or url.startswith("https://t.me/") or url.startswith("http://t.me/"):
        return job

    from urllib import parse as urllib_parse

    host = urllib_parse.urlsplit(url).hostname or ""
    if _LINKEDIN_HOST_RE.search(host):
        # Never scrape LinkedIn over HTTP.
        return job

    sub_cfg: dict[str, Any] = {
        "company": job["company"],
        "careers_url": url,
        "http_opener": get_http_opener(config),
        "sleep_fn": get_sleep_fn(config),
        "delay_seconds": config.get("delay_seconds", 0.5),
    }

    try:
        ats_type, _ = detect_ats(url)
        if ats_type in _ATS_FETCHERS:
            matched = _pick_matching_ats_job(url, job["title"], _ATS_FETCHERS[ats_type](sub_cfg))
            if matched:
                return make_job(
                    source="telegram",
                    company=job["company"],
                    title=job["title"],
                    location=job["location"] or matched["location"],
                    url=matched["url"] or url,
                    description=matched["description"] or job["description"],
                    posted_at=job["posted_at"] or matched["posted_at"],
                )
            return job

        html = fetch_text_url(url, config=sub_cfg, check_robots=True)
        embedded_ats, embedded_token = detect_ats(url, html=html)
        if embedded_ats in _ATS_FETCHERS and embedded_token:
            token_key = {
                "greenhouse": "token",
                "lever": "slug",
                "ashby": "board",
                "workable": "account",
            }[embedded_ats]
            matched = _pick_matching_ats_job(
                url,
                job["title"],
                _ATS_FETCHERS[embedded_ats]({**sub_cfg, token_key: embedded_token}),
            )
            if matched:
                return make_job(
                    source="telegram",
                    company=job["company"],
                    title=job["title"],
                    location=job["location"] or matched["location"],
                    url=matched["url"] or url,
                    description=matched["description"] or job["description"],
                    posted_at=job["posted_at"] or matched["posted_at"],
                )

        page_text = html_to_text(html)
        extracted = _extract_relevant_page_section(page_text, job["title"])
        if extracted:
            return make_job(
                source="telegram",
                company=job["company"],
                title=job["title"],
                location=job["location"],
                url=url,
                description=extracted,
                posted_at=job["posted_at"],
            )
    except Exception:
        # Keep the Telegram post summary if opening the external link fails or is blocked.
        return job

    return job

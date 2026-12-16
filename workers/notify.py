"""Daily digest builder and optional Telegram Bot notifier."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
from typing import Any, Callable, Mapping, Sequence
from urllib import parse as urllib_parse
from urllib import request as urllib_request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from workers.resume import load_dotenv

_TELEGRAM_MAX_CHARS = 4000
DEFAULT_MIN_SHARE_SCORE = 80
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


@dataclass(frozen=True)
class NotifyConfig:
    """Configuration for Supabase access and optional Telegram Bot notifications."""

    supabase_url: str = ""
    supabase_service_key: str = ""
    telegram_bot_token: str = ""

    @classmethod
    def from_env(cls) -> NotifyConfig:
        load_dotenv()
        return cls(
            supabase_url=os.environ.get("SUPABASE_URL", "").strip().rstrip("/"),
            supabase_service_key=os.environ.get("SUPABASE_SERVICE_KEY", "").strip(),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        )


def is_digest_due(
    digest_time: str,
    tz_name: str,
    now_utc: datetime | None = None,
) -> bool:
    """Return True when the current local hour in tz_name matches digest_time's hour."""
    current_utc = now_utc or datetime.now(timezone.utc)
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=timezone.utc)

    try:
        tz = ZoneInfo((tz_name or "UTC").strip() or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc

    try:
        target_hour = int(str(digest_time or "09:00").split(":", 1)[0])
    except ValueError:
        target_hour = 9

    local_now = current_utc.astimezone(tz)
    return local_now.hour == target_hour


def _flatten_match_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize nested Supabase matches+jobs join row into a flat digest item."""
    job = row.get("jobs") if isinstance(row.get("jobs"), Mapping) else {}
    return {
        "id": row.get("id", ""),
        "score": int(row.get("score") or 0),
        "level": str(row.get("level") or "same"),
        "missing_skills": [str(s) for s in (row.get("missing_skills") or [])],
        "resume_edits": [str(s) for s in (row.get("resume_edits") or [])],
        "title": str(job.get("title") or row.get("title") or "Untitled Role"),
        "company": str(job.get("company") or row.get("company") or "Unknown Company"),
        "location": str(job.get("location") or row.get("location") or ""),
        "url": str(job.get("url") or row.get("url") or ""),
    }


def build_digest_text(matches: Sequence[Mapping[str, Any]], max_items: int = 15) -> str:
    """Format top matches into a plain-text / Telegram digest message."""
    items = [_flatten_match_row(m) for m in matches][:max_items]
    lines = [f"Daily Job Digest ({len(items)} matches):"]
    for idx, item in enumerate(items, start=1):
        tag = " [LEVEL-UP]" if item["level"] == "above" else ""
        loc = f" | {item['location']}" if item["location"] else ""
        lines.append(f"\n{idx}. [{item['score']}/100]{tag} {item['title']} — {item['company']}{loc}")
        if item["url"]:
            lines.append(f"   Link: {item['url']}")
        if item["missing_skills"]:
            lines.append(f"   Missing skills: {', '.join(item['missing_skills'][:5])}")
        if item["resume_edits"]:
            lines.append(f"   Resume edits: {'; '.join(item['resume_edits'][:3])}")

    text = "\n".join(lines)
    if len(text) > _TELEGRAM_MAX_CHARS:
        return text[: _TELEGRAM_MAX_CHARS - 20] + "\n... (truncated)"
    return text


def send_telegram_message(
    chat_id: str,
    text: str,
    bot_token: str,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> dict[str, Any]:
    """Send a digest message via Telegram Bot API."""
    if not bot_token or not chat_id:
        raise ValueError("bot_token and chat_id are required for Telegram notification.")
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with http_opener(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


class SupabaseNotifyStore:
    """Minimal PostgREST client for reading user settings/matches and marking notified."""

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

    def list_user_settings(self) -> list[dict[str, Any]]:
        """Fetch all user settings joined with user contact fields."""
        query = urllib_parse.urlencode(
            {
                "select": "user_id,digest_time,timezone,channels_enabled,min_score,users(id,email,telegram_chat_id)"
            }
        )
        req = self._request(f"{self.base_url}/rest/v1/settings?{query}", method="GET")
        with self.http_opener(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_unnotified_matches(self, user_id: str, min_score: int) -> list[dict[str, Any]]:
        """Fetch unnotified matches >= min_score joined with jobs, ordered by score desc."""
        query = urllib_parse.urlencode(
            {
                "user_id": f"eq.{user_id}",
                "notified": "eq.false",
                "score": f"gte.{min_score}",
                "select": "id,score,matched_skills,missing_skills,resume_edits,level,jobs(title,company,location,url)",
                "order": "score.desc",
            }
        )
        req = self._request(f"{self.base_url}/rest/v1/matches?{query}", method="GET")
        with self.http_opener(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def mark_notified(self, match_ids: Sequence[str]) -> None:
        """Mark delivered matches as notified=true."""
        if not match_ids:
            return
        chunk_size = 50
        for start in range(0, len(match_ids), chunk_size):
            chunk = match_ids[start : start + chunk_size]
            query = urllib_parse.urlencode({"id": f"in.({','.join(chunk)})"})
            req = self._request(
                f"{self.base_url}/rest/v1/matches?{query}",
                method="PATCH",
                data=json.dumps({"notified": True}).encode("utf-8"),
            )
            with self.http_opener(req):
                pass

    def set_user_telegram_chat_id(self, user_id: str, chat_id: str) -> None:
        """Link a user's Telegram chat_id in public.users."""
        query = urllib_parse.urlencode({"id": f"eq.{user_id}"})
        req = self._request(
            f"{self.base_url}/rest/v1/users?{query}",
            method="PATCH",
            data=json.dumps({"telegram_chat_id": chat_id}).encode("utf-8"),
        )
        with self.http_opener(req):
            pass

    def _request(
        self,
        url: str,
        method: str,
        data: bytes | None = None,
    ) -> urllib_request.Request:
        return urllib_request.Request(
            url,
            data=data,
            headers={
                "apikey": self.service_key,
                "Authorization": f"Bearer {self.service_key}",
                "Content-Type": "application/json",
            },
            method=method,
        )


def sync_telegram_bot_links(
    config: NotifyConfig | None = None,
    store: SupabaseNotifyStore | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> int:
    """Pair users who tapped t.me/<bot>?start=<user_id> via Bot getUpdates."""
    cfg = config or NotifyConfig.from_env()
    if not cfg.telegram_bot_token:
        return 0
    notify_store = store or SupabaseNotifyStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    req = urllib_request.Request(
        f"https://api.telegram.org/bot{cfg.telegram_bot_token}/getUpdates?limit=100",
        method="GET",
    )
    with http_opener(req) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    linked = 0
    seen_users: set[str] = set()
    for update in reversed(payload.get("result", [])):
        msg = update.get("message") or {}
        text = str(msg.get("text") or "").strip()
        chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
        if not text.startswith("/start ") or not chat_id:
            continue
        candidate_uid = text.split(None, 1)[1].strip()
        if not _UUID_RE.match(candidate_uid) or candidate_uid in seen_users:
            continue
        seen_users.add(candidate_uid)
        notify_store.set_user_telegram_chat_id(candidate_uid, chat_id)
        linked += 1
    return linked


def send_due_digests(
    now_utc: datetime | None = None,
    config: NotifyConfig | None = None,
    store: SupabaseNotifyStore | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> dict[str, Any]:
    """Send optional Telegram Bot digests only to users whose digest slot is due this hour."""
    cfg = config or NotifyConfig.from_env()
    notify_store = store or SupabaseNotifyStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    if cfg.telegram_bot_token:
        try:
            sync_telegram_bot_links(config=cfg, store=notify_store, http_opener=http_opener)
        except Exception:
            pass
    current_utc = now_utc or datetime.now(timezone.utc)
    all_settings = notify_store.list_user_settings()

    users_notified = 0
    matches_notified = 0
    errors: list[str] = []

    for row in all_settings:
        user_id = str(row.get("user_id") or "")
        if not user_id:
            continue
        if not is_digest_due(str(row.get("digest_time") or "09:00"), str(row.get("timezone") or "UTC"), current_utc):
            continue

        raw_min = row.get("min_score")
        min_score = int(raw_min) if raw_min is not None else DEFAULT_MIN_SHARE_SCORE
        matches = [
            m
            for m in notify_store.get_unnotified_matches(user_id, min_score)
            if int(m.get("score") or 0) >= min_score
        ]
        if not matches:
            continue

        user_info = row.get("users") if isinstance(row.get("users"), Mapping) else {}
        channels = [str(c).lower() for c in (row.get("channels_enabled") or [])]
        text_body = build_digest_text(matches)
        delivered = False

        if "telegram" in channels and user_info.get("telegram_chat_id") and cfg.telegram_bot_token:
            try:
                send_telegram_message(
                    chat_id=str(user_info["telegram_chat_id"]),
                    text=text_body,
                    bot_token=cfg.telegram_bot_token,
                    http_opener=http_opener,
                )
                delivered = True
            except Exception as exc:
                errors.append(f"telegram:{user_id}:{exc}")

        if delivered:
            match_ids = [str(m["id"]) for m in matches if m.get("id")]
            notify_store.mark_notified(match_ids)
            users_notified += 1
            matches_notified += len(match_ids)

    return {
        "users_checked": len(all_settings),
        "users_notified": users_notified,
        "matches_notified": matches_notified,
        "errors": errors,
    }

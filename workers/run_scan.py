"""Scheduled orchestrator for scanning job sources, matching, digests, and runs logging."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from typing import Any, Callable, Mapping
from urllib import request as urllib_request

from workers import match, notify, resume
from workers.resume import DailyBudget, ResumeConfig, load_dotenv
from workers.sources import Job, fetch_company_jobs, telegram
from workers.sources.telegram import normalize_channel_handle


class SupabaseRunStore:
    """Minimal PostgREST client for reading scan inputs and logging to public.runs."""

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

    def fetch_table(self, table: str, select: str) -> list[dict[str, Any]]:
        req = self._request(f"{self.base_url}/rest/v1/{table}?select={select}", method="GET")
        with self.http_opener(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def update_channel_cursor(self, channel_id: str, last_message_id: int) -> None:
        req = self._request(
            f"{self.base_url}/rest/v1/channels?id=eq.{channel_id}",
            method="PATCH",
            data=json.dumps({"last_message_id": last_message_id}).encode("utf-8"),
        )
        with self.http_opener(req):
            pass

    def delete_older_than(self, table: str, column: str, cutoff_iso: str) -> None:
        """Delete rows older than cutoff_iso for 1-week rolling retention."""
        from urllib import parse as urllib_parse

        query = urllib_parse.urlencode({column: f"lt.{cutoff_iso}"})
        req = self._request(f"{self.base_url}/rest/v1/{table}?{query}", method="DELETE")
        with self.http_opener(req):
            pass

    def log_run(
        self,
        started_at: str,
        source: str,
        status: str,
        jobs_found: int = 0,
        gemini_calls: int = 0,
        error: str | None = None,
    ) -> None:
        payload = {
            "started_at": started_at,
            "source": source,
            "status": status,
            "jobs_found": jobs_found,
            "gemini_calls": gemini_calls,
            "error": error[:1000] if error else None,
        }
        req = self._request(
            f"{self.base_url}/rest/v1/runs",
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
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


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")


def prune_expired_records(store: Any, retention_days: int = 7, now_utc: datetime | None = None) -> None:
    """Remove matches and jobs older than retention_days so the app refreshes weekly."""
    if not hasattr(store, "delete_older_than"):
        return
    cutoff = _utc_iso((now_utc or datetime.now(timezone.utc)) - timedelta(days=retention_days))
    for table, col in (("matches", "created_at"), ("jobs", "fetched_at")):
        try:
            store.delete_older_than(table, col, cutoff)
        except Exception:
            pass


def _budget_calls_used(budget: DailyBudget) -> int:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return int(budget._read_state(today).get("calls", 0))


def run_scan_cycle(
    config: ResumeConfig | None = None,
    run_store: SupabaseRunStore | None = None,
    company_fetcher: Callable[[Mapping[str, Any]], list[Job]] = fetch_company_jobs,
    telegram_fetcher: Callable[[Mapping[str, Any]], list[Job]] = telegram.fetch,
    matcher: Callable[..., dict[str, Any]] = match.match_jobs_for_user,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> dict[str, Any]:
    """Fetch all configured sources with per-source error isolation, then match per user."""
    load_dotenv()
    cfg = config or ResumeConfig.from_env()
    store = run_store or SupabaseRunStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    if run_store is None and os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        try:
            notify.sync_telegram_bot_links(http_opener=http_opener)
        except Exception:
            pass
    prune_expired_records(store, retention_days=7)
    budget = DailyBudget(cfg.gemini_daily_budget, cfg.budget_file)

    resumes_rows = store.fetch_table("resumes", "id,user_id,raw_text,profile_json,updated_at")
    companies_rows = store.fetch_table("companies", "id,user_id,name,careers_url,ats_type,mode")
    channels_rows = store.fetch_table("channels", "id,user_id,type,handle,last_message_id")
    settings_rows = store.fetch_table("settings", "user_id,min_score")
    try:
        tg_sessions_rows = store.fetch_table("telegram_sessions", "user_id,session_string")
    except Exception:
        tg_sessions_rows = []
    tg_session_by_user = {
        str(r["user_id"]): str(r["session_string"]).strip()
        for r in tg_sessions_rows
        if r.get("session_string")
    }

    min_score_by_user = {str(r["user_id"]): int(r.get("min_score") or 80) for r in settings_rows}
    latest_resume_by_user: dict[str, dict[str, Any]] = {}
    for row in sorted(resumes_rows, key=lambda r: str(r.get("updated_at") or "")):
        latest_resume_by_user[str(row["user_id"])] = row

    jobs_by_user: dict[str, list[Job]] = {}
    sources_ok = 0
    sources_failed = 0

    # 1. Company career sites (dedupe identical careers_url fetches/errors within the same run).
    company_cache: dict[str, list[Job]] = {}
    failed_company_errors: dict[str, str] = {}
    for comp in companies_rows:
        user_id = str(comp["user_id"])
        url = str(comp.get("careers_url") or "").strip()
        name = str(comp.get("name") or url)
        if not url:
            continue
        if url in company_cache:
            jobs_by_user.setdefault(user_id, []).extend(company_cache[url])
            continue
        if url in failed_company_errors:
            continue

        started_at = _utc_iso()
        calls_before = _budget_calls_used(budget)
        source_label = f"company:{name}"
        try:
            fetched = company_fetcher(
                {
                    "company": name,
                    "careers_url": url,
                    "ats_type": comp.get("ats_type") or "",
                    "probe_html": True,
                    "gemini_config": cfg,
                    "budget": budget,
                    "http_opener": http_opener,
                }
            )
            company_cache[url] = fetched
            jobs_by_user.setdefault(user_id, []).extend(fetched)
            store.log_run(
                started_at=started_at,
                source=source_label,
                status="ok",
                jobs_found=len(fetched),
                gemini_calls=max(0, _budget_calls_used(budget) - calls_before),
            )
            sources_ok += 1
        except Exception as exc:
            failed_company_errors[url] = str(exc)
            sources_failed += 1
            store.log_run(
                started_at=started_at,
                source=source_label,
                status="error",
                jobs_found=0,
                gemini_calls=max(0, _budget_calls_used(budget) - calls_before),
                error=str(exc),
            )

    # 2. Telegram channels grouped per user (using per-user TG session or fallback TG_SESSION).
    tg_rows_by_user: dict[str, list[dict[str, Any]]] = {}
    for ch in channels_rows:
        if str(ch.get("type") or "").lower() == "telegram" and ch.get("handle"):
            tg_rows_by_user.setdefault(str(ch["user_id"]), []).append(ch)

    default_tg_session = os.environ.get("TG_SESSION", "").strip()
    for user_id, ch_rows in tg_rows_by_user.items():
        user_session = tg_session_by_user.get(user_id) or default_tg_session
        handles = [str(r["handle"]) for r in ch_rows]
        if not user_session and all(normalize_channel_handle(h).lstrip("-").isdigit() for h in handles):
            continue
        started_at = _utc_iso()
        calls_before = _budget_calls_used(budget)
        cursor_map: dict[str, int] = {}
        for row in ch_rows:
            norm = normalize_channel_handle(str(row["handle"]))
            cursor_map[norm] = max(cursor_map.get(norm, 0), int(row.get("last_message_id") or 0))
        initial_cursors = dict(cursor_map)

        try:
            fetched = telegram_fetcher(
                {
                    "channels": handles,
                    "session": user_session,
                    "last_message_ids": cursor_map,
                    "gemini_config": cfg,
                    "budget": budget,
                    "http_opener": http_opener,
                }
            )
            jobs_by_user.setdefault(user_id, []).extend(fetched)
            for row in ch_rows:
                norm = normalize_channel_handle(str(row["handle"]))
                new_id = int(cursor_map.get(norm, 0))
                if new_id > initial_cursors.get(norm, 0) and row.get("id") and hasattr(store, "update_channel_cursor"):
                    store.update_channel_cursor(str(row["id"]), new_id)
            store.log_run(
                started_at=started_at,
                source=f"telegram:{user_id}",
                status="ok",
                jobs_found=len(fetched),
                gemini_calls=max(0, _budget_calls_used(budget) - calls_before),
            )
            sources_ok += 1
        except Exception as exc:
            sources_failed += 1
            store.log_run(
                started_at=started_at,
                source=f"telegram:{user_id}",
                status="error",
                error=str(exc),
                gemini_calls=max(0, _budget_calls_used(budget) - calls_before),
            )

    # 3. Match jobs for every user who has a resume (newest users first so active accounts aren't starved).
    total_matches = 0
    ordered_resumes = sorted(
        latest_resume_by_user.items(),
        key=lambda kv: str(kv[1].get("updated_at") or ""),
        reverse=True,
    )
    for user_id, resume_row in ordered_resumes:
        profile = resume_row.get("profile_json")
        if not isinstance(profile, dict) and resume_row.get("raw_text"):
            try:
                profile = resume.sync_resume_profile(
                    user_id=user_id,
                    raw_text=str(resume_row["raw_text"]),
                    config=cfg,
                    budget=budget,
                    http_opener=http_opener,
                )
            except Exception as exc:
                sources_failed += 1
                store.log_run(_utc_iso(), f"resume:{user_id}", "error", error=str(exc))
                continue

        if not isinstance(profile, dict):
            continue

        candidate_jobs = list(jobs_by_user.get(user_id, []))
        if not candidate_jobs:
            continue

        started_at = _utc_iso()
        try:
            res = matcher(
                user_id=user_id,
                profile=profile,
                jobs=candidate_jobs,
                min_score=min_score_by_user.get(user_id, 80),
                config=cfg,
                budget=budget,
                http_opener=http_opener,
            )
            matched_count = len(res.get("matches", []))
            total_matches += matched_count
            store.log_run(
                started_at=started_at,
                source=f"match:{user_id}",
                status="ok",
                jobs_found=matched_count,
                gemini_calls=int(res.get("gemini_calls", 0)),
            )
        except Exception as exc:
            sources_failed += 1
            store.log_run(started_at, f"match:{user_id}", "error", error=str(exc))

    return {
        "sources_ok": sources_ok,
        "sources_failed": sources_failed,
        "total_matches": total_matches,
    }


def run_digest_cycle(
    config: notify.NotifyConfig | None = None,
    run_store: SupabaseRunStore | None = None,
    notifier: Callable[..., dict[str, Any]] = notify.send_due_digests,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
) -> dict[str, Any]:
    """Run hourly digest delivery and log status to public.runs."""
    cfg = config or notify.NotifyConfig.from_env()
    store = run_store or SupabaseRunStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    started_at = _utc_iso()
    try:
        summary = notifier(config=cfg, http_opener=http_opener)
        errs = summary.get("errors") or []
        store.log_run(
            started_at=started_at,
            source="notify:digest",
            status="error" if errs else "ok",
            jobs_found=int(summary.get("matches_notified", 0)),
            error="; ".join(errs) if errs else None,
        )
        return summary
    except Exception as exc:
        store.log_run(started_at=started_at, source="notify:digest", status="error", error=str(exc))
        return {"users_notified": 0, "matches_notified": 0, "errors": [str(exc)]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Job Monitor scan and/or hourly digest.")
    parser.add_argument(
        "--mode",
        choices=("scan", "all", "digest", "auto"),
        default="scan",
        help="scan fetches and scores jobs (no emails); digest/all also sends notifications.",
    )
    args = parser.parse_args()

    mode = args.mode
    if mode == "auto":
        run_scan_now = datetime.now(timezone.utc).hour % 4 == 0
        mode = "all" if run_scan_now else "digest"

    summary: dict[str, Any] = {"mode": mode}
    if mode in ("scan", "all"):
        summary["scan"] = run_scan_cycle()
    if mode in ("digest", "all"):
        summary["digest"] = run_digest_cycle()

    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

"""Job matching pipeline: local pre-filter, hash cache, and batched Gemini scoring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Mapping, Sequence
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from workers.resume import BudgetExceededError, DailyBudget, ResumeConfig, load_dotenv
from workers.sources._common import Job, call_gemini_json

MATCH_BATCH_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "results": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "job_index": {"type": "INTEGER"},
                    "score": {"type": "INTEGER"},
                    "matched_skills": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "missing_skills": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "resume_edits_to_reach_90": {
                        "type": "ARRAY",
                        "items": {"type": "STRING"},
                    },
                    "level": {"type": "STRING", "enum": ["same", "above"]},
                },
                "required": [
                    "job_index",
                    "score",
                    "matched_skills",
                    "missing_skills",
                    "resume_edits_to_reach_90",
                    "level",
                ],
            },
        }
    },
    "required": ["results"],
}

_SENIORITY_RANK = {
    "intern": 0,
    "junior": 1,
    "mid": 2,
    "senior": 3,
    "staff": 4,
    "lead": 4,
    "principal": 5,
    "manager": 5,
    "director": 6,
    "executive": 7,
}
_TOKEN_RE = re.compile(r"[a-z0-9+#.]{2,}")
_YEARS_REQ_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|-\s*\d{1,2}|to\s*\d{1,2})?\s*years?\s+(?:of\s+)?(?:experience|exp|work)?",
    re.IGNORECASE,
)
_DEGREE_KEYWORDS = ("phd", "doctorate", "master", "m.s", "msc", "bachelor", "b.s", "bsc", "b.tech", "m.tech")
_STOP_WORDS = {
    "and", "the", "for", "with", "that", "this", "from", "into", "across", "using",
    "built", "led", "worked", "team", "teams", "work", "experience", "years", "year",
}
_MAX_JOB_DESC_CHARS = 1800
DEFAULT_MIN_SCORE = 80
DEFAULT_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class PreFilteredJob:
    """Candidate job that survived local all-aspects pre-filtering."""

    job: Job
    job_hash: str
    local_score: float
    tentative_level: str


def compute_job_hash(job: Mapping[str, Any]) -> str:
    """Compute SPEC.md dedupe hash: sha1(company + title + url)."""
    raw = f"{job.get('company', '')}{job.get('title', '')}{job.get('url', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOP_WORDS}


def _infer_job_seniority_rank(title: str) -> int | None:
    lower = title.lower()
    for label, rank in sorted(_SENIORITY_RANK.items(), key=lambda item: -len(item[0])):
        if re.search(rf"\b{re.escape(label)}\b", lower):
            return rank
    return None


def _best_title_similarity(job_title: str, targets: Sequence[str]) -> float:
    if not targets:
        return 0.0
    job_lower = job_title.lower().strip()
    job_tokens = _tokenize(job_lower)
    best = 0.0
    for target in targets:
        t_lower = str(target).lower().strip()
        if not t_lower:
            continue
        seq = SequenceMatcher(None, job_lower, t_lower).ratio()
        t_tokens = _tokenize(t_lower)
        jaccard = len(job_tokens & t_tokens) / max(1, len(job_tokens | t_tokens))
        best = max(best, 0.5 * seq + 0.5 * jaccard)
    return best


def _score_experience_and_years(
    haystack: str,
    hay_tokens: set[str],
    profile: Mapping[str, Any],
    job_rank: int | None,
    user_rank: int,
) -> tuple[float, float, float]:
    """Return (work_experience_score, years_seniority_score, seniority_penalty)."""
    exp_tokens: set[str] = set()
    for entry in profile.get("work_experience", []):
        if isinstance(entry, Mapping):
            exp_tokens |= _tokenize(str(entry.get("title") or ""))
            for hl in entry.get("highlights", []):
                exp_tokens |= _tokenize(str(hl))
    exp_score = len(exp_tokens & hay_tokens) / max(1, min(len(exp_tokens), 12)) if exp_tokens else 0.0
    exp_score = min(1.0, exp_score)

    candidate_years = float(profile.get("years") or 0)
    req_matches = [int(m.group(1)) for m in _YEARS_REQ_RE.finditer(haystack) if int(m.group(1)) <= 25]
    if req_matches:
        req_years = max(req_matches)
        if candidate_years >= req_years:
            years_score = 1.0
        elif candidate_years >= req_years - 1.5:
            years_score = 0.5
        else:
            years_score = 0.0
    else:
        years_score = 0.5

    seniority_penalty = 0.0
    seniority_score = 0.5
    if job_rank is not None:
        diff = job_rank - user_rank
        if diff in (0, 1):
            seniority_score = 1.0
        elif abs(diff) >= 2:
            seniority_score = 0.0
            seniority_penalty = 0.20

    return exp_score, 0.5 * years_score + 0.5 * seniority_score, seniority_penalty


def _score_education(haystack: str, hay_tokens: set[str], profile: Mapping[str, Any]) -> float:
    """Score degree and field-of-study alignment when the job mentions education."""
    edu_entries = [e for e in profile.get("education", []) if isinstance(e, Mapping)]
    if not edu_entries:
        return 0.0
    mentions_degree = any(kw in haystack for kw in _DEGREE_KEYWORDS)
    edu_tokens: set[str] = set()
    for edu in edu_entries:
        edu_tokens |= _tokenize(f"{edu.get('degree', '')} {edu.get('field', '')}")
    if not mentions_degree and not (edu_tokens & hay_tokens):
        return 0.5
    overlap = len(edu_tokens & hay_tokens)
    return 1.0 if overlap > 0 else 0.2


def prefilter_jobs(
    jobs: Sequence[Job],
    profile: Mapping[str, Any],
    keep_ratio: float = 0.30,
) -> list[PreFilteredJob]:
    """Locally score jobs across all resume aspects (skills, titles, work_experience, years, seniority, education, domains, location)."""
    if not jobs:
        return []

    skills = [str(s).lower().strip() for s in profile.get("skills", []) if str(s).strip()]
    same_titles = [str(t) for t in profile.get("titles", [])]
    above_titles = [str(t) for t in profile.get("target_titles_one_level_above", [])]
    domains = [str(d).lower().strip() for d in profile.get("domains", []) if str(d).strip()]
    user_rank = _SENIORITY_RANK.get(str(profile.get("seniority", "")).lower(), 2)

    scored: list[PreFilteredJob] = []
    seen_hashes: set[str] = set()
    for job in jobs:
        j_hash = compute_job_hash(job)
        if j_hash in seen_hashes:
            continue
        seen_hashes.add(j_hash)
        title = str(job.get("title") or "")
        desc = str(job.get("description") or "")
        location = str(job.get("location") or "")
        haystack = f"{title}\n{desc}".lower()
        hay_tokens = _tokenize(haystack)

        if skills:
            skill_hits = sum(
                1 for sk in skills if sk in haystack or (_tokenize(sk) and _tokenize(sk) <= hay_tokens)
            )
            skill_score = skill_hits / len(skills)
        else:
            skill_score = 0.0

        same_sim = _best_title_similarity(title, same_titles)
        above_sim = _best_title_similarity(title, above_titles)
        title_sim = max(same_sim, above_sim)

        job_rank = _infer_job_seniority_rank(title)
        tentative_level = "same"
        if above_sim > same_sim and above_sim >= 0.35:
            tentative_level = "above"
        if job_rank is not None and (job_rank - user_rank) == 1:
            tentative_level = "above"

        exp_score, years_sen_score, seniority_penalty = _score_experience_and_years(
            haystack, hay_tokens, profile, job_rank, user_rank
        )
        edu_score = _score_education(haystack, hay_tokens, profile)
        domain_hits = sum(1 for d in domains if d in haystack)
        domain_score = domain_hits / len(domains) if domains else 0.0
        location_bonus = 1.0 if "remote" in location.lower() else 0.0

        local_score = (
            0.40 * skill_score
            + 0.25 * title_sim
            + 0.15 * exp_score
            + 0.10 * years_sen_score
            + 0.05 * edu_score
            + 0.03 * domain_score
            + 0.02 * location_bonus
            - seniority_penalty
        )
        scored.append(
            PreFilteredJob(
                job=job,
                job_hash=j_hash,
                local_score=local_score,
                tentative_level=tentative_level,
            )
        )

    scored.sort(key=lambda item: item.local_score, reverse=True)
    positive = [item for item in scored if item.local_score > 0]
    if not positive:
        return []
    keep_count = max(1, math.ceil(len(scored) * keep_ratio))
    return positive[:keep_count]


class ScoreCache:
    """Local JSON cache keyed by (resume_hash, job_hash) with a 7-day TTL."""

    def __init__(self, cache_path: Path, ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS) -> None:
        self.cache_path = cache_path
        self.ttl_seconds = ttl_seconds
        self._data: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.cache_path.is_file():
            return {}
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (json.JSONDecodeError, OSError):
            pass
        return {}

    def get(self, resume_hash: str, job_hash: str, now_ts: float | None = None) -> dict[str, Any] | None:
        entry = self._data.get(f"{resume_hash}:{job_hash}")
        if not entry:
            return None
        current_ts = time.time() if now_ts is None else now_ts
        if "result" in entry and isinstance(entry["result"], dict):
            ts = float(entry.get("ts") or 0)
            if current_ts - ts > self.ttl_seconds:
                return None
            return entry["result"]
        return entry

    def set(self, resume_hash: str, job_hash: str, result: dict[str, Any], now_ts: float | None = None) -> None:
        current_ts = time.time() if now_ts is None else now_ts
        self._data[f"{resume_hash}:{job_hash}"] = {"ts": current_ts, "result": result}

    def prune(self, now_ts: float | None = None) -> int:
        """Remove expired cache entries older than ttl_seconds; return removed count."""
        current_ts = time.time() if now_ts is None else now_ts
        expired = [
            key
            for key, entry in self._data.items()
            if "result" in entry and (current_ts - float(entry.get("ts") or 0) > self.ttl_seconds)
        ]
        for key in expired:
            del self._data[key]
        return len(expired)

    def save(self) -> None:
        self.prune()
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self._data), encoding="utf-8")


def _sanitize_posted_at(raw_value: Any) -> str | None:
    """Return raw_value only if it parses as an ISO date/timestamp for Postgres timestamptz."""
    if not isinstance(raw_value, str):
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    try:
        datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return cleaned
    except ValueError:
        return None


class SupabaseMatchStore:
    """Minimal PostgREST client for upserting jobs and persisting matches."""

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

    def _open_json(self, req: urllib_request.Request) -> Any:
        try:
            with self.http_opener(req) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib_error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            exc.close()
            if err_body:
                raise RuntimeError(f"Supabase HTTP {exc.code}: {err_body[:400]}") from exc
            raise

    def upsert_jobs(self, jobs: Sequence[Job]) -> dict[str, str]:
        """Upsert jobs by unique hash and return {hash: job_id}."""
        if not jobs:
            return {}
        rows = []
        seen: set[str] = set()
        for job in jobs:
            j_hash = compute_job_hash(job)
            if j_hash in seen:
                continue
            seen.add(j_hash)
            rows.append(
                {
                    "hash": j_hash,
                    "source": job["source"],
                    "company": job["company"],
                    "title": job["title"],
                    "location": job.get("location") or "",
                    "url": job["url"],
                    "description": job.get("description") or "",
                    "posted_at": _sanitize_posted_at(job.get("posted_at")),
                }
            )
        req = self._request(
            f"{self.base_url}/rest/v1/jobs?on_conflict=hash",
            method="POST",
            data=json.dumps(rows).encode("utf-8"),
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
        )
        saved = self._open_json(req)
        return {str(r["hash"]): str(r["id"]) for r in saved if isinstance(r, dict)}

    def get_existing_matched_job_ids(self, user_id: str, job_ids: Sequence[str]) -> set[str]:
        """Return the subset of job_ids already stored in public.matches for user_id."""
        if not job_ids:
            return set()
        found: set[str] = set()
        chunk_size = 50
        for start in range(0, len(job_ids), chunk_size):
            id_list = ",".join(job_ids[start : start + chunk_size])
            query = urllib_parse.urlencode(
                {
                    "user_id": f"eq.{user_id}",
                    "job_id": f"in.({id_list})",
                    "select": "job_id",
                }
            )
            req = self._request(f"{self.base_url}/rest/v1/matches?{query}", method="GET")
            rows = self._open_json(req)
            for r in rows:
                if isinstance(r, dict) and r.get("job_id"):
                    found.add(str(r["job_id"]))
        return found

    def upsert_matches(self, matches: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Persist scored matches (score >= min_score) into public.matches."""
        if not matches:
            return []
        req = self._request(
            f"{self.base_url}/rest/v1/matches?on_conflict=user_id,job_id",
            method="POST",
            data=json.dumps(list(matches)).encode("utf-8"),
            extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
        )
        return self._open_json(req)

    def _request(
        self,
        url: str,
        method: str,
        data: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> urllib_request.Request:
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        return urllib_request.Request(url, data=data, headers=headers, method=method)


def _build_scoring_prompt(profile: Mapping[str, Any], candidates: Sequence[PreFilteredJob]) -> str:
    """Build a compact batched Gemini prompt containing all resume profile aspects and job text."""
    candidate_summary = {
        "seniority": profile.get("seniority", ""),
        "years": profile.get("years", 0),
        "skills": profile.get("skills", []),
        "titles": profile.get("titles", []),
        "domains": profile.get("domains", []),
        "education": profile.get("education", []),
        "target_titles_one_level_above": profile.get("target_titles_one_level_above", []),
        "work_experience": [
            {
                "title": e.get("title", ""),
                "company": e.get("company", ""),
                "duration_years": e.get("duration_years", 0),
                "highlights": e.get("highlights", []),
            }
            for e in profile.get("work_experience", [])
            if isinstance(e, Mapping)
        ],
    }
    jobs_payload = [
        {
            "job_index": idx,
            "company": item.job["company"],
            "title": item.job["title"],
            "location": item.job.get("location", ""),
            "tentative_level": item.tentative_level,
            "description": str(item.job.get("description", ""))[:_MAX_JOB_DESC_CHARS],
        }
        for idx, item in enumerate(candidates)
    ]
    return (
        "Score each job 0-100 against the candidate profile.\n"
        "Set level='above' if the role is one seniority level above the candidate's current seniority "
        "(or matches target_titles_one_level_above); otherwise set level='same'.\n"
        "Provide matched_skills, missing_skills, and concrete resume_edits_to_reach_90.\n\n"
        f"Candidate profile:\n{json.dumps(candidate_summary, ensure_ascii=False)}\n\n"
        f"Jobs:\n{json.dumps(jobs_payload, ensure_ascii=False)}"
    )


def score_jobs_with_gemini(
    profile: Mapping[str, Any],
    candidates: Sequence[PreFilteredJob],
    config: ResumeConfig,
    budget: DailyBudget | None = None,
    batch_size: int = 20,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Score pre-filtered jobs in batches via Gemini; returns ({job_hash: result}, gemini_calls)."""
    if not candidates:
        return {}, 0

    import time

    sleeper = sleep_fn or time.sleep
    results_by_hash: dict[str, dict[str, Any]] = {}
    gemini_calls = 0

    for start in range(0, len(candidates), batch_size):
        chunk = candidates[start : start + batch_size]
        parsed = call_gemini_json(
            prompt=_build_scoring_prompt(profile, chunk),
            response_schema=MATCH_BATCH_SCHEMA,
            config=config,
            budget=budget,
            http_opener=http_opener,
            sleep_fn=sleeper,
        )
        gemini_calls += 1
        for entry in parsed.get("results", []):
            idx = entry.get("job_index")
            if not isinstance(idx, int) or idx < 0 or idx >= len(chunk):
                continue
            item = chunk[idx]
            raw_score = int(max(0, min(100, round(float(entry.get("score", 0))))))
            level = entry.get("level") if entry.get("level") in ("same", "above") else item.tentative_level
            results_by_hash[item.job_hash] = {
                "score": raw_score,
                "matched_skills": [str(s) for s in entry.get("matched_skills", [])],
                "missing_skills": [str(s) for s in entry.get("missing_skills", [])],
                "resume_edits": [str(s) for s in entry.get("resume_edits_to_reach_90", [])],
                "level": level,
            }

    return results_by_hash, gemini_calls


def match_jobs_for_user(
    user_id: str,
    profile: Mapping[str, Any],
    jobs: Sequence[Job],
    min_score: int = DEFAULT_MIN_SCORE,
    keep_ratio: float = 0.30,
    batch_size: int = 20,
    config: ResumeConfig | None = None,
    store: SupabaseMatchStore | None = None,
    score_cache: ScoreCache | None = None,
    budget: DailyBudget | None = None,
    http_opener: Callable[[urllib_request.Request], Any] = urllib_request.urlopen,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Run pre-filter -> hash dedupe/cache -> batched Gemini scoring -> persist matches >= min_score."""
    load_dotenv()
    cfg = config or ResumeConfig.from_env()
    match_store = store or SupabaseMatchStore(
        cfg.supabase_url,
        cfg.supabase_service_key,
        http_opener=http_opener,
    )
    cache = score_cache or ScoreCache(
        Path(os.environ.get("MATCH_CACHE_FILE", ".match_score_cache.json"))
    )
    resume_hash = str(profile.get("_source_hash") or "") or hashlib.sha256(
        json.dumps(profile, sort_keys=True).encode("utf-8")
    ).hexdigest()

    # Deduplicate jobs by hash; reuse existing DB ids without re-upserting already stored rows.
    unique_jobs: list[Job] = []
    seen_all_hashes: set[str] = set()
    hash_to_job_id: dict[str, str] = {}
    jobs_to_insert: list[Job] = []
    for job in jobs:
        jh = str(job.get("hash") or "") or compute_job_hash(job)
        if jh in seen_all_hashes:
            continue
        seen_all_hashes.add(jh)
        unique_jobs.append(job)
        existing_id = job.get("id")
        if existing_id:
            hash_to_job_id[jh] = str(existing_id)
        else:
            jobs_to_insert.append(job)

    survivors = prefilter_jobs(unique_jobs, profile, keep_ratio=keep_ratio)
    if jobs_to_insert:
        hash_to_job_id.update(match_store.upsert_jobs(jobs_to_insert))
    if not survivors:
        return {"matches": [], "prefiltered": 0, "cached_hits": 0, "gemini_calls": 0}
    existing_job_ids = match_store.get_existing_matched_job_ids(
        user_id, list(hash_to_job_id.values())
    )

    to_score: list[PreFilteredJob] = []
    scored_results: dict[str, dict[str, Any]] = {}
    cached_hits = 0

    for item in survivors:
        job_id = hash_to_job_id.get(item.job_hash)
        if job_id and job_id in existing_job_ids:
            cached_hits += 1
            continue
        cached = cache.get(resume_hash, item.job_hash)
        if cached is not None:
            cached_hits += 1
            scored_results[item.job_hash] = cached
            continue
        to_score.append(item)

    gemini_calls = 0
    budget_hit = False
    for start in range(0, len(to_score), batch_size):
        chunk = to_score[start : start + batch_size]
        try:
            fresh_chunk, chunk_calls = score_jobs_with_gemini(
                profile=profile,
                candidates=chunk,
                config=cfg,
                budget=budget,
                batch_size=batch_size,
                http_opener=http_opener,
                sleep_fn=sleep_fn,
            )
        except BudgetExceededError:
            budget_hit = True
            break
        gemini_calls += chunk_calls
        for j_hash, result in fresh_chunk.items():
            cache.set(resume_hash, j_hash, result)
            scored_results[j_hash] = result
        if fresh_chunk:
            cache.save()

    rows_to_insert: list[dict[str, Any]] = []
    seen_match_keys: set[tuple[str, str]] = set()
    for item in survivors:
        res = scored_results.get(item.job_hash)
        job_id = hash_to_job_id.get(item.job_hash)
        if not res or not job_id:
            continue
        if res["score"] < min_score:
            continue
        match_key = (user_id, job_id)
        if match_key in seen_match_keys:
            continue
        seen_match_keys.add(match_key)
        rows_to_insert.append(
            {
                "user_id": user_id,
                "job_id": job_id,
                "score": res["score"],
                "matched_skills": res["matched_skills"],
                "missing_skills": res["missing_skills"],
                "resume_edits": res["resume_edits"],
                "level": res["level"],
                "notified": False,
            }
        )

    persisted = match_store.upsert_matches(rows_to_insert)
    return {
        "matches": persisted,
        "prefiltered": len(survivors),
        "cached_hits": cached_hits,
        "gemini_calls": gemini_calls,
        "budget_exhausted": budget_hit,
    }

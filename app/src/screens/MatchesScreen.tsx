import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronUp, ExternalLink, RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { extractEdgeFunctionError, supabase } from "@/lib/supabase";
import type { MatchRow } from "@/types";

const ONE_WEEK_MS = 7 * 24 * 60 * 60 * 1000;
const AUTO_SCAN_INTERVAL_MS = 15 * 60 * 1000;
const AUTO_POLL_MS = 30 * 1000;
const CLOUD_POLL_MS = 10 * 1000;
const CLOUD_WAIT_MS = 90 * 1000;
const MAX_AUTO_BATCHES = 8;

function ProgressBar({ percent, tone = "primary" }: { percent: number; tone?: "primary" | "emerald" }) {
  const clamped = Math.max(0, Math.min(100, Math.round(percent)));
  return (
    <div className="h-2 w-full overflow-hidden rounded-full bg-secondary">
      <div
        className={`h-full transition-all duration-300 ${tone === "emerald" ? "bg-emerald-600" : "bg-primary"}`}
        style={{ width: `${clamped}%` }}
      />
    </div>
  );
}

export function MatchesScreen({ userId }: { userId: string }) {
  const [matches, setMatches] = useState<MatchRow[]>([]);
  const [levelFilter, setLevelFilter] = useState<"all" | "same" | "above">("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [minScoreFilter, setMinScoreFilter] = useState(80);
  const [savedMinScore, setSavedMinScore] = useState(80);
  const [savingScore, setSavingScore] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [scanProgress, setScanProgress] = useState<{ pct: number; label: string } | null>(null);
  const [cloudScanStartedAt, setCloudScanStartedAt] = useState<number | null>(null);
  const [lastRunAt, setLastRunAt] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [scanNotice, setScanNotice] = useState<string | null>(null);
  const [scoreNotice, setScoreNotice] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const lastRunBeforeCloudRef = useRef<string | null>(null);

  const loadMatches = useCallback(async () => {
    const sevenDaysAgo = new Date(Date.now() - ONE_WEEK_MS).toISOString();
    const [matchesRes, settingsRes] = await Promise.all([
      supabase
        .from("matches")
        .select("*, jobs(id,source,company,title,location,url,description,posted_at,fetched_at)")
        .eq("user_id", userId)
        .gte("created_at", sevenDaysAgo)
        .order("score", { ascending: false }),
      supabase.from("settings").select("min_score").eq("user_id", userId).maybeSingle(),
    ]);
    if (matchesRes.error) {
      setError(matchesRes.error.message);
    } else {
      setMatches((matchesRes.data ?? []) as MatchRow[]);
    }
    if (settingsRes.data && typeof settingsRes.data.min_score === "number") {
      setMinScoreFilter(settingsRes.data.min_score);
      setSavedMinScore(settingsRes.data.min_score);
    }
    setLoading(false);
  }, [userId]);

  const loadRunStatus = useCallback(async () => {
    try {
      const { data } = await supabase.functions.invoke("scan-user", { body: { action: "status" } });
      if (data?.last_run_at) {
        const nextRunAt = String(data.last_run_at);
        setLastRunAt(nextRunAt);
        if (lastRunBeforeCloudRef.current && nextRunAt > lastRunBeforeCloudRef.current) {
          lastRunBeforeCloudRef.current = null;
          setCloudScanStartedAt(null);
        }
      }
    } catch {
      // Non-fatal if status check is temporarily unavailable
    }
  }, []);

  useEffect(() => {
    loadMatches();
    loadRunStatus();
  }, [loadMatches, loadRunStatus]);

  // Auto-refresh matches & schedule status periodically (every 30s normally, 10s during active cloud scan).
  useEffect(() => {
    const intervalMs = cloudScanStartedAt ? CLOUD_POLL_MS : AUTO_POLL_MS;
    const id = window.setInterval(() => {
      loadMatches().catch(() => undefined);
      loadRunStatus().catch(() => undefined);
    }, intervalMs);
    const onVis = () => {
      if (document.visibilityState === "visible") {
        loadMatches().catch(() => undefined);
        loadRunStatus().catch(() => undefined);
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [cloudScanStartedAt, loadMatches, loadRunStatus]);

  // Smoothly update countdown/progress bars and clear expired cloud wait indicator.
  useEffect(() => {
    const tickMs = cloudScanStartedAt ? 1000 : 5000;
    const id = window.setInterval(() => {
      const now = Date.now();
      setNowMs(now);
      if (cloudScanStartedAt && now - cloudScanStartedAt > 120000) {
        setCloudScanStartedAt(null);
      }
    }, tickMs);
    return () => window.clearInterval(id);
  }, [cloudScanStartedAt]);

  async function handleScanNow() {
    setScanning(true);
    setScanNotice(null);
    setError(null);
    setScanProgress({ pct: 15, label: "Fetching live ATS, Telegram channels, and public.jobs..." });
    try {
      let totalAboveMin = 0;
      let totalStored = 0;
      let bestScore = 0;
      let totalTgNotified = 0;
      let firstData: Record<string, unknown> | null = null;
      let remaining = 0;

      for (let batchIdx = 0; batchIdx < MAX_AUTO_BATCHES; batchIdx++) {
        const isFirst = batchIdx === 0;
        if (!isFirst) {
          setScanProgress({
            pct: Math.min(90, 30 + batchIdx * 15),
            label: `Scoring batch ${batchIdx + 1} (${remaining} candidate(s) left in public.jobs)...`,
          });
        }
        const { data, error: fnErr } = await supabase.functions.invoke("scan-user", {
          body: {
            action: "scan_now",
            skip_dispatch: !isFirst,
            skip_live_fetch: !isFirst,
          },
        });
        if (fnErr) {
          throw new Error(await extractEdgeFunctionError(fnErr, "Instant scan failed."));
        }
        if (data?.error) throw new Error(String(data.error));
        if (isFirst) firstData = data as Record<string, unknown>;

        totalAboveMin += Number(data?.matches_saved ?? 0);
        totalStored += Number(data?.matches_stored ?? 0);
        bestScore = Math.max(bestScore, Number(data?.best_score ?? 0));
        totalTgNotified += Number(data?.telegram_notified ?? 0);
        remaining = Number(data?.remaining_unscored ?? 0);
        await loadMatches();

        if (remaining <= 0 || Number(data?.prefiltered_count ?? 0) === 0) {
          break;
        }
      }

      setScanProgress({ pct: 100, label: "Instant scan complete." });
      const data = firstData ?? {};
      const companiesChecked = Number(data.companies_checked ?? 0);
      const atsLive = Number(data.ats_live_count ?? 0);
      const nonAts = Number(data.non_ats_skipped ?? 0);
      const channelsChecked = Number(data.channels_checked ?? 0);
      const sitesPart =
        typeof data.companies_checked === "number"
          ? `Checked ${companiesChecked} site(s) (${atsLive} live, ${nonAts} browser-queued)${channelsChecked > 0 ? ` + ${channelsChecked} TG channel(s)` : ""}. `
          : "";
      const sourceBreakdown =
        typeof data.live_jobs_count === "number" && typeof data.cached_db_count === "number"
          ? ` (${data.live_jobs_count} live + ${data.cached_db_count} cached DB)`
          : "";
      const tgNote = totalTgNotified > 0 ? ` Sent ${totalTgNotified} alert(s) to Telegram.` : "";
      const runnerTriggered = Boolean(data.background_runner_triggered);
      const runnerError = data.background_runner_error ? String(data.background_runner_error) : "";
      const runnerConfigured = Boolean(data.background_runner_configured);
      const runnerNote = runnerTriggered
        ? " Cloud Playwright/Telegram scan started (auto-updating below)."
        : runnerError
          ? ` Background runner trigger failed (${runnerError}).`
          : nonAts > 0 && !runnerConfigured
            ? " Custom JS/protected sites need GITHUB_ACTIONS_TOKEN in Supabase Secrets to auto-trigger on Scan Now (otherwise 15-min GitHub schedule)."
            : "";
      const matchSummary =
        totalAboveMin === 0 && totalStored > 0
          ? `0 scored ${minScoreFilter}+ (saved ${totalStored} lower-scoring, best: ${bestScore}/100 — lower Min score to view)`
          : `added ${totalAboveMin} new matches`;
      const remainingNote =
        remaining > 0 ? ` (${remaining} more candidate(s) remaining — click Scan Now again)` : "";
      setScanNotice(
        `${sitesPart}Scanned ${Number(data.jobs_scanned ?? 0)} jobs${sourceBreakdown}, ${matchSummary}.${remainingNote}${tgNote}${runnerNote}`
      );
      if (runnerTriggered) {
        lastRunBeforeCloudRef.current = lastRunAt;
        setCloudScanStartedAt(Date.now());
      }
      loadRunStatus().catch(() => undefined);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Instant scan failed.");
    } finally {
      setScanning(false);
    }
  }

  async function handleSaveMinScore() {
    setSavingScore(true);
    setScoreNotice(null);
    setError(null);
    const clamped = Math.max(0, Math.min(100, minScoreFilter));
    const { error: saveErr } = await supabase
      .from("settings")
      .upsert({ user_id: userId, min_score: clamped });
    if (saveErr) {
      setError(saveErr.message);
    } else {
      setSavedMinScore(clamped);
      setScoreNotice(`Saved ${clamped} as scan default.`);
    }
    setSavingScore(false);
  }

  function toggleExpand(id: string) {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  }

  const query = searchQuery.trim().toLowerCase();
  const lastRunMs = lastRunAt ? Date.parse(lastRunAt) : Number.NaN;
  const hasValidRun = !Number.isNaN(lastRunMs);
  const elapsedSinceRunMs = hasValidRun ? Math.max(0, nowMs - lastRunMs) : 0;
  const autoScanPct = hasValidRun ? Math.min(100, (elapsedSinceRunMs / AUTO_SCAN_INTERVAL_MS) * 100) : 0;
  const remainingAutoSec = hasValidRun
    ? Math.max(0, Math.ceil((AUTO_SCAN_INTERVAL_MS - elapsedSinceRunMs) / 1000))
    : 0;
  const autoMin = Math.floor(remainingAutoSec / 60);
  const autoSec = remainingAutoSec % 60;

  const cloudElapsedMs = cloudScanStartedAt ? Math.max(0, nowMs - cloudScanStartedAt) : 0;
  const cloudPct = cloudScanStartedAt ? Math.min(95, (cloudElapsedMs / CLOUD_WAIT_MS) * 100) : 0;

  const visible = matches.filter((m) => {
    if (m.score < minScoreFilter) return false;
    if (levelFilter !== "all" && m.level !== levelFilter) return false;
    if (!query) return true;
    const haystack = [
      m.jobs?.title ?? "",
      m.jobs?.company ?? "",
      m.jobs?.location ?? "",
      m.jobs?.source ?? "",
      ...m.matched_skills,
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(query);
  });

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold">Valid Jobs ({visible.length})</h2>
          <p className="text-sm text-muted-foreground">
            Roles from the last 7 days (refreshes weekly) scoring {minScoreFilter}+.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={handleScanNow} disabled={scanning}>
            <RefreshCw className={`h-3.5 w-3.5 ${scanning ? "animate-spin" : ""}`} />
            {scanning ? "Scanning..." : "Scan Now"}
          </Button>
          {(["all", "same", "above"] as const).map((lv) => (
            <Button
              key={lv}
              size="sm"
              variant={levelFilter === lv ? "default" : "outline"}
              onClick={() => setLevelFilter(lv)}
            >
              {lv === "above" ? "Level-Up" : lv === "same" ? "Same Level" : "All"}
            </Button>
          ))}
        </div>
      </div>

      <div className="flex flex-wrap gap-3">
        <Input
          className="max-w-sm"
          placeholder="Search title, company, location, skill..."
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
        />
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="text-muted-foreground">Min score:</span>
          <Input
            type="number"
            min={0}
            max={100}
            className="w-20"
            value={minScoreFilter}
            onChange={(e) => {
              const val = Number(e.target.value);
              setMinScoreFilter(Number.isNaN(val) ? 0 : Math.max(0, Math.min(100, val)));
              setScoreNotice(null);
            }}
          />
          {minScoreFilter !== savedMinScore && (
            <Button size="sm" variant="secondary" onClick={handleSaveMinScore} disabled={savingScore}>
              {savingScore ? "Saving..." : "Save default"}
            </Button>
          )}
          {scoreNotice && <span className="text-xs text-emerald-700">{scoreNotice}</span>}
        </div>
      </div>

      <Card>
        <CardContent className="space-y-3 pt-4 pb-4 text-xs">
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium text-foreground">15-Min Auto-Update Schedule</span>
              <span className="text-muted-foreground">
                {!hasValidRun
                  ? "Checking schedule (auto-refreshing list every 30s)"
                  : remainingAutoSec === 0
                    ? `Due / running shortly (Last: ${new Date(lastRunMs).toLocaleTimeString()})`
                    : `Next run in ${autoMin}m ${String(autoSec).padStart(2, "0")}s · Last: ${new Date(lastRunMs).toLocaleTimeString()} · Auto-refresh: 30s`}
              </span>
            </div>
            <ProgressBar percent={autoScanPct} tone="emerald" />
          </div>

          {(scanProgress || cloudScanStartedAt) && (
            <div className="space-y-1.5 border-t pt-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-medium text-foreground">Scan Now Progress</span>
                <span className="text-muted-foreground">
                  {scanning && scanProgress
                    ? `${scanProgress.label} (${Math.round(scanProgress.pct)}%)`
                    : cloudScanStartedAt
                      ? `Cloud Playwright/Telegram runner active — polling every 10s (${Math.round(cloudPct)}%)`
                      : scanProgress?.label}
                </span>
              </div>
              <ProgressBar
                percent={scanning && scanProgress ? scanProgress.pct : cloudScanStartedAt ? cloudPct : scanProgress?.pct ?? 100}
              />
            </div>
          )}
        </CardContent>
      </Card>

      {scanNotice && <p className="text-sm text-emerald-700">{scanNotice}</p>}
      {error && <p className="text-sm text-destructive">{error}</p>}
      {loading ? (
        <p className="text-sm text-muted-foreground">Loading valid jobs...</p>
      ) : visible.length === 0 ? (
        <Card>
          <CardContent className="pt-6 text-sm text-muted-foreground">
            No jobs from the last 7 days scoring {minScoreFilter}+ yet. Click <strong>Scan Now</strong>, lower Min score, or wait for the 15-minute background scan.
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-4">
          {visible.map((m) => {
            const isExpanded = Boolean(expandedIds[m.id]);
            const dateStr = m.jobs?.posted_at || m.jobs?.fetched_at || m.created_at;
            return (
              <Card key={m.id}>
                <CardHeader className="pb-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div>
                      <CardTitle className="text-base">
                        {m.jobs?.title ?? "Job Posting"}
                      </CardTitle>
                      <CardDescription>
                        {m.jobs?.company}
                        {m.jobs?.location ? ` · ${m.jobs.location}` : ""}
                        {m.jobs?.source ? ` · ${m.jobs.source}` : ""}
                        {dateStr ? ` · ${new Date(dateStr).toLocaleDateString()}` : ""}
                      </CardDescription>
                    </div>
                    <div className="flex items-center gap-2">
                      <Badge variant={m.score >= 88 ? "success" : "default"}>{m.score}/100</Badge>
                      {m.level === "above" && <Badge variant="warning">Level-Up</Badge>}
                      {m.jobs?.url && (
                        <a
                          href={m.jobs.url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-secondary"
                        >
                          View Posting <ExternalLink className="h-3.5 w-3.5" />
                        </a>
                      )}
                    </div>
                  </div>
                </CardHeader>
                <CardContent className="space-y-3 text-sm">
                  {m.matched_skills.length > 0 && (
                    <div>
                      <p className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
                        Matched Skills
                      </p>
                      <div className="flex flex-wrap gap-1.5">
                        {m.matched_skills.map((skill) => (
                          <Badge key={skill} variant="success">
                            {skill}
                          </Badge>
                        ))}
                      </div>
                    </div>
                  )}
                  {m.missing_skills.length > 0 && (
                    <div>
                      <p className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
                        Missing Skills
                      </p>
                      <div className="flex flex-wrap gap-1.5">
                        {m.missing_skills.map((skill) => (
                          <Badge key={skill} variant="outline">
                            {skill}
                          </Badge>
                        ))}
                      </div>
                    </div>
                  )}
                  {m.resume_edits.length > 0 && (
                    <div>
                      <p className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
                        Resume Edits to Reach 90
                      </p>
                      <ul className="list-disc space-y-1 pl-5 text-muted-foreground">
                        {m.resume_edits.map((edit, idx) => (
                          <li key={idx}>{edit}</li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {m.jobs?.description && (
                    <div className="pt-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="px-0 text-xs"
                        onClick={() => toggleExpand(m.id)}
                      >
                        {isExpanded ? (
                          <>
                            Hide Job Details <ChevronUp className="h-3.5 w-3.5" />
                          </>
                        ) : (
                          <>
                            Show Full Job Details <ChevronDown className="h-3.5 w-3.5" />
                          </>
                        )}
                      </Button>
                      {isExpanded && (
                        <div className="mt-2 whitespace-pre-wrap rounded-md border bg-muted/40 p-3 text-xs leading-relaxed text-foreground">
                          {m.jobs.description}
                        </div>
                      )}
                    </div>
                  )}
                </CardContent>
              </Card>
            );
          })}
        </div>
      )}
    </div>
  );
}

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, ChevronUp, ExternalLink, RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { extractEdgeFunctionError, supabase } from "@/lib/supabase";
import type { MatchRow } from "@/types";

const ONE_WEEK_MS = 7 * 24 * 60 * 60 * 1000;

export function MatchesScreen({ userId }: { userId: string }) {
  const [matches, setMatches] = useState<MatchRow[]>([]);
  const [levelFilter, setLevelFilter] = useState<"all" | "same" | "above">("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [minScoreFilter, setMinScoreFilter] = useState(80);
  const [savedMinScore, setSavedMinScore] = useState(80);
  const [savingScore, setSavingScore] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [scanNotice, setScanNotice] = useState<string | null>(null);
  const [scoreNotice, setScoreNotice] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const refreshTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (refreshTimerRef.current !== null) window.clearTimeout(refreshTimerRef.current);
    };
  }, []);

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

  useEffect(() => {
    loadMatches();
  }, [loadMatches]);

  async function handleScanNow() {
    setScanning(true);
    setScanNotice(null);
    setError(null);
    try {
      const { data, error: fnErr } = await supabase.functions.invoke("scan-user", {
        body: { action: "scan_now" },
      });
      if (fnErr) {
        throw new Error(await extractEdgeFunctionError(fnErr, "Instant scan failed."));
      }
      if (data?.error) throw new Error(String(data.error));
      await loadMatches();
      const sitesPart =
        typeof data?.companies_checked === "number"
          ? `Checked ${data.companies_checked} site(s) (${data.ats_live_count ?? 0} live, ${data.non_ats_skipped ?? 0} browser-queued)${data.channels_checked > 0 ? ` + ${data.channels_checked} TG channel(s)` : ""}. `
          : "";
      const sourceBreakdown =
        typeof data?.live_jobs_count === "number" && typeof data?.cached_db_count === "number"
          ? ` (${data.live_jobs_count} live + ${data.cached_db_count} cached DB)`
          : "";
      const prefilteredNote =
        typeof data?.prefiltered_count === "number"
          ? ` (${data.prefiltered_count} sent to Gemini)`
          : "";
      const tgNote =
        data?.telegram_notified > 0 ? ` Sent ${data.telegram_notified} alert(s) to Telegram.` : "";
      const runnerNote = data?.background_runner_triggered
        ? " Full Playwright/Telegram cloud scan started (updates in ~60–90s)."
        : data?.background_runner_error
          ? ` Background runner trigger failed (${data.background_runner_error}).`
          : data?.non_ats_skipped > 0 && !data?.background_runner_configured
            ? " Custom JS/protected sites need GITHUB_ACTIONS_TOKEN in Supabase Secrets to auto-trigger on Scan Now (otherwise 15-min GitHub schedule)."
            : "";
      const matchSummary =
        (data?.matches_saved ?? 0) === 0 && (data?.matches_stored ?? 0) > 0
          ? `0 scored ${minScoreFilter}+ (saved ${data.matches_stored} lower-scoring, best: ${data.best_score}/100 — lower Min score to view)`
          : `added ${data?.matches_saved ?? 0} new matches`;
      const remainingNote =
        data?.remaining_unscored > 0
          ? ` (${data.remaining_unscored} more candidate(s) queued — click Scan Now again for next batch)`
          : "";
      setScanNotice(
        `${sitesPart}Scanned ${data?.jobs_scanned ?? 0} jobs${sourceBreakdown}${prefilteredNote}, ${matchSummary}.${remainingNote}${tgNote}${runnerNote}`
      );
      if (data?.background_runner_triggered) {
        if (refreshTimerRef.current !== null) window.clearTimeout(refreshTimerRef.current);
        refreshTimerRef.current = window.setTimeout(() => {
          loadMatches().catch(() => undefined);
        }, 75000);
      }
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

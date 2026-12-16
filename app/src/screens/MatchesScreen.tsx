import { useEffect, useState } from "react";
import { ChevronDown, ChevronUp, ExternalLink } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { supabase } from "@/lib/supabase";
import type { MatchRow } from "@/types";

export function MatchesScreen({ userId }: { userId: string }) {
  const [matches, setMatches] = useState<MatchRow[]>([]);
  const [levelFilter, setLevelFilter] = useState<"all" | "same" | "above">("all");
  const [searchQuery, setSearchQuery] = useState("");
  const [minScoreFilter, setMinScoreFilter] = useState(80);
  const [savedMinScore, setSavedMinScore] = useState(80);
  const [savingScore, setSavingScore] = useState(false);
  const [scoreNotice, setScoreNotice] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      const [matchesRes, settingsRes] = await Promise.all([
        supabase
          .from("matches")
          .select("*, jobs(id,source,company,title,location,url,description,posted_at,fetched_at)")
          .eq("user_id", userId)
          .order("score", { ascending: false }),
        supabase.from("settings").select("min_score").eq("user_id", userId).maybeSingle(),
      ]);
      if (!active) return;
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
    }
    load();
    return () => {
      active = false;
    };
  }, [userId]);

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
            Matched roles scoring {minScoreFilter}+ with full job details, skill gaps, and resume edits.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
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

      {error && <p className="text-sm text-destructive">{error}</p>}
      {loading ? (
        <p className="text-sm text-muted-foreground">Loading valid jobs...</p>
      ) : visible.length === 0 ? (
        <Card>
          <CardContent className="pt-6 text-sm text-muted-foreground">
            No jobs scoring {minScoreFilter}+ found yet. Lower Min score, save it as default, or run a scan (`python -m workers.run_scan`).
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

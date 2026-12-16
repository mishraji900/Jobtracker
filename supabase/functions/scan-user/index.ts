// Instant per-user resume parser and ATS job scanner Edge Function (Supabase Free Tier).
// Deploy with: npx supabase functions deploy scan-user --no-verify-jwt
// Set secret GEMINI_API_KEY in Supabase Dashboard -> Edge Functions -> Secrets.

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

const RESUME_SCHEMA = {
  type: "OBJECT",
  properties: {
    seniority: {
      type: "STRING",
      enum: [
        "intern",
        "junior",
        "mid",
        "senior",
        "staff",
        "principal",
        "lead",
        "manager",
        "director",
        "executive",
      ],
    },
    years: { type: "NUMBER" },
    skills: { type: "ARRAY", items: { type: "STRING" } },
    work_experience: {
      type: "ARRAY",
      items: {
        type: "OBJECT",
        properties: {
          title: { type: "STRING" },
          company: { type: "STRING" },
          duration_years: { type: "NUMBER" },
          dates: { type: "STRING" },
          highlights: { type: "ARRAY", items: { type: "STRING" } },
        },
        required: ["title", "company", "duration_years", "dates", "highlights"],
      },
    },
    education: {
      type: "ARRAY",
      items: {
        type: "OBJECT",
        properties: {
          degree: { type: "STRING" },
          field: { type: "STRING" },
          institution: { type: "STRING" },
          year: { type: "STRING" },
        },
        required: ["degree", "field", "institution", "year"],
      },
    },
    titles: { type: "ARRAY", items: { type: "STRING" } },
    domains: { type: "ARRAY", items: { type: "STRING" } },
    target_titles_one_level_above: { type: "ARRAY", items: { type: "STRING" } },
  },
  required: [
    "seniority",
    "years",
    "skills",
    "work_experience",
    "education",
    "titles",
    "domains",
    "target_titles_one_level_above",
  ],
};

const MATCH_BATCH_SCHEMA = {
  type: "OBJECT",
  properties: {
    results: {
      type: "ARRAY",
      items: {
        type: "OBJECT",
        properties: {
          job_index: { type: "INTEGER" },
          score: { type: "INTEGER" },
          matched_skills: { type: "ARRAY", items: { type: "STRING" } },
          missing_skills: { type: "ARRAY", items: { type: "STRING" } },
          resume_edits_to_reach_90: { type: "ARRAY", items: { type: "STRING" } },
          level: { type: "STRING", enum: ["same", "above"] },
        },
        required: [
          "job_index",
          "score",
          "matched_skills",
          "missing_skills",
          "resume_edits_to_reach_90",
          "level",
        ],
      },
    },
  },
  required: ["results"],
};

const SENIORITY_RANK: Record<string, number> = {
  intern: 0,
  junior: 1,
  mid: 2,
  senior: 3,
  staff: 4,
  lead: 4,
  principal: 5,
  manager: 5,
  director: 6,
  executive: 7,
};

const SENIORITY_REGEXES: Array<[RegExp, number]> = Object.entries(SENIORITY_RANK).map(([label, rank]) => [
  new RegExp(`\\b${label}\\b`, "i"),
  rank,
]);

interface JobItem {
  id?: string;
  hash?: string;
  source: string;
  company: string;
  title: string;
  location: string;
  url: string;
  description: string;
  rawHtml?: string;
  detailUrl?: string;
  posted_at: string | null;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...CORS_HEADERS, "Content-Type": "application/json" },
  });
}

function normalizeText(text: string): string {
  return text
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => line.replace(/[ \t]+/g, " ").trim())
    .filter(Boolean)
    .join("\n");
}

function stripHtml(raw: string): string {
  // Truncate before regex stripping so huge ATS HTML blobs do not burn Edge Function CPU.
  return normalizeText(
    raw
      .slice(0, 6000)
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&amp;/g, "&")
      .replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'")
      .replace(/<[^>]+>/g, " ")
  ).slice(0, 1800);
}

async function digestHex(algo: "SHA-1" | "SHA-256", input: string): Promise<string> {
  const bytes = new TextEncoder().encode(input);
  const buf = await crypto.subtle.digest(algo, bytes);
  return Array.from(new Uint8Array(buf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

function sanitizePostedAt(val: unknown): string | null {
  if (typeof val !== "string" || !val.trim()) return null;
  const parsed = Date.parse(val);
  return Number.isNaN(parsed) ? null : val.trim();
}

async function callGemini(prompt: string, schema: unknown): Promise<Record<string, unknown>> {
  const apiKey = Deno.env.get("GEMINI_API_KEY") ?? "";
  if (!apiKey) throw new Error("GEMINI_API_KEY secret is not configured in Supabase Edge Functions.");

  const primary = Deno.env.get("GEMINI_MODEL") || "gemini-3.5-flash-lite";
  const fallback = Deno.env.get("GEMINI_FALLBACK_MODEL") || "gemini-3.5-flash";
  const models = fallback && fallback !== primary ? [primary, fallback] : [primary];

  const payload = JSON.stringify({
    contents: [{ role: "user", parts: [{ text: prompt }] }],
    generationConfig: {
      temperature: 0.1,
      responseMimeType: "application/json",
      responseSchema: schema,
    },
  });

  let lastStatus = 500;
  let lastBody = "";
  for (let mIdx = 0; mIdx < models.length; mIdx++) {
    const model = models[mIdx];
    const maxAttempts = mIdx === 0 ? 2 : 1;
    const timeoutMs = mIdx === 0 ? 22000 : 12000;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      let res: Response;
      try {
        res = await fetch(
          `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json", "x-goog-api-key": apiKey },
            body: payload,
            signal: AbortSignal.timeout(timeoutMs),
          }
        );
      } catch (err) {
        lastStatus = 504;
        lastBody = err instanceof Error ? err.message : String(err);
        break;
      }
      if (res.ok) {
        const data = await res.json();
        const rawText = data?.candidates?.[0]?.content?.parts?.[0]?.text;
        if (!rawText) {
          throw new Error("Gemini returned an empty response.");
        }
        return JSON.parse(rawText);
      }
      lastStatus = res.status;
      lastBody = await res.text();
      if (res.status !== 429 && res.status !== 503) {
        throw new Error(`Gemini HTTP ${res.status}: ${lastBody.slice(0, 300)}`);
      }
      if (attempt + 1 < maxAttempts) {
        await new Promise((r) => setTimeout(r, 1000));
      }
    }
  }
  throw new Error(`Gemini HTTP ${lastStatus}: ${lastBody.slice(0, 300)}`);
}

async function sbRest(
  supabaseUrl: string,
  serviceKey: string,
  path: string,
  init: RequestInit = {}
): Promise<Response> {
  return fetch(`${supabaseUrl}/rest/v1/${path}`, {
    ...init,
    headers: {
      apikey: serviceKey,
      Authorization: `Bearer ${serviceKey}`,
      "Content-Type": "application/json",
      ...(init.headers ?? {}),
    },
  });
}

async function parseResumeForUser(
  supabaseUrl: string,
  serviceKey: string,
  userId: string
): Promise<{ profile: Record<string, unknown>; cached: boolean }> {
  const res = await sbRest(
    supabaseUrl,
    serviceKey,
    `resumes?user_id=eq.${userId}&select=id,raw_text,profile_json&order=updated_at.desc&limit=1`
  );
  const rows = await res.json();
  if (!Array.isArray(rows) || rows.length === 0) {
    throw new Error("No resume found. Upload or paste your resume first.");
  }
  const row = rows[0];
  const normalized = normalizeText(String(row.raw_text ?? ""));
  if (!normalized) throw new Error("Resume text is empty.");

  const textHash = await digestHex("SHA-256", normalized);
  if (row.profile_json && row.profile_json._source_hash === textHash) {
    return { profile: row.profile_json, cached: true };
  }

  const prompt =
    "Extract a structured candidate profile from the resume text below. " +
    "Focus carefully on seniority, years, skills, work_experience (title, company, duration_years, dates, highlights), " +
    "education (degree, field, institution, year), titles, domains, and target_titles_one_level_above.\n\nResume text:\n" +
    normalized;

  const parsed = await callGemini(prompt, RESUME_SCHEMA);
  const profile = { ...parsed, _source_hash: textHash };

  await sbRest(supabaseUrl, serviceKey, `resumes?id=eq.${row.id}`, {
    method: "PATCH",
    body: JSON.stringify({ raw_text: normalized, profile_json: profile }),
  });

  return { profile, cached: false };
}

function detectAts(careersUrl: string): { type: string; slug: string; host?: string } | null {
  const url = careersUrl.trim();
  const ghQuery = url.match(/greenhouse\.io.*[?&]for=([A-Za-z0-9_-]+)/i);
  if (ghQuery) return { type: "greenhouse", slug: ghQuery[1] };

  const ghPath = url.match(/(?:boards|job-boards(?:\.eu)?)\.greenhouse\.io\/(?:v1\/boards\/)?([A-Za-z0-9_-]+)/i);
  if (ghPath && ghPath[1].toLowerCase() !== "embed") return { type: "greenhouse", slug: ghPath[1] };

  const lever = url.match(/jobs(?:\.eu)?\.lever\.co\/([A-Za-z0-9_.-]+)/i);
  if (lever) {
    return {
      type: "lever",
      slug: lever[1],
      host: url.toLowerCase().includes(".eu.lever.co") ? "api.eu.lever.co" : "api.lever.co",
    };
  }

  const ashby = url.match(/jobs\.ashbyhq\.com\/([A-Za-z0-9_.-]+)/i);
  if (ashby) return { type: "ashby", slug: ashby[1] };

  const workable = url.match(/apply\.workable\.com\/([A-Za-z0-9_-]+)/i);
  if (workable) return { type: "workable", slug: workable[1] };

  return null;
}

async function readLimitedText(res: Response, maxBytes: number): Promise<string> {
  const reader = res.body?.getReader();
  if (!reader) return (await res.text()).slice(0, maxBytes);
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (total < maxBytes) {
      const { value, done } = await reader.read();
      if (done || !value) break;
      const take = Math.min(value.byteLength, maxBytes - total);
      chunks.push(take === value.byteLength ? value : value.subarray(0, take));
      total += take;
    }
  } finally {
    reader.cancel().catch(() => undefined);
  }
  const combined = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(combined);
}

async function probeAts(careersUrl: string): Promise<{ type: string; slug: string; host?: string } | null> {
  const direct = detectAts(careersUrl);
  if (direct) return direct;
  try {
    const res = await fetch(careersUrl, {
      headers: { "User-Agent": "JobMonitorBot/1.0 (+https://github.com/mishraji900/Jobtracker)" },
      signal: AbortSignal.timeout(4000),
    });
    if (!res.ok) return null;
    const html = await readLimitedText(res, 65536);
    const embedMatches = html.match(
      /https?:\/\/(?:(?:boards|job-boards(?:\.eu)?)\.greenhouse\.io|jobs(?:\.eu)?\.lever\.co|jobs\.ashbyhq\.com|apply\.workable\.com)[^\s"'<>]+/gi
    );
    for (const candidate of embedMatches ?? []) {
      const detected = detectAts(candidate);
      if (detected) return detected;
    }
  } catch {
    // Non-ATS or unreachable careers page falls back to the background Python Playwright runner.
  }
  return null;
}

async function fetchAtsJobs(companyName: string, careersUrl: string): Promise<JobItem[] | null> {
  const ats = await probeAts(careersUrl);
  if (!ats) return null;

  if (ats.type === "greenhouse") {
    // Fetch lightweight list (no ?content=true) to stay well within Edge Function CPU/memory limits.
    const r = await fetch(
      `https://boards-api.greenhouse.io/v1/boards/${encodeURIComponent(ats.slug)}/jobs`,
      { signal: AbortSignal.timeout(4500) }
    );
    if (!r.ok) return [];
    const data = await r.json();
    return (data.jobs ?? []).map((j: Record<string, unknown>) => ({
      source: "greenhouse",
      company: companyName,
      title: String(j.title ?? ""),
      location: String((j.location as Record<string, unknown> | undefined)?.name ?? ""),
      url: String(j.absolute_url ?? ""),
      description: "",
      detailUrl: j.id
        ? `https://boards-api.greenhouse.io/v1/boards/${encodeURIComponent(ats.slug)}/jobs/${encodeURIComponent(String(j.id))}`
        : undefined,
      posted_at: sanitizePostedAt(j.first_published ?? j.updated_at),
    }));
  }

  if (ats.type === "lever") {
    // Cap Lever feed to 40 postings so huge boards don't download 3+ MB or exceed Edge limits.
    const r = await fetch(`https://${ats.host}/v0/postings/${encodeURIComponent(ats.slug)}?mode=json&limit=40`, {
      signal: AbortSignal.timeout(9000),
    });
    if (!r.ok) return [];
    const list = await r.json();
    return (Array.isArray(list) ? list : []).map((j: Record<string, unknown>) => ({
      source: "lever",
      company: companyName,
      title: String(j.text ?? ""),
      location: String((j.categories as Record<string, unknown> | undefined)?.location ?? j.workplaceType ?? ""),
      url: String(j.hostedUrl ?? j.applyUrl ?? ""),
      description: String(j.descriptionPlain ?? "").slice(0, 1800),
      rawHtml: j.descriptionPlain ? undefined : String(j.description ?? "").slice(0, 6000),
      posted_at: typeof j.createdAt === "number" ? new Date(j.createdAt).toISOString() : null,
    }));
  }

  if (ats.type === "ashby") {
    const r = await fetch(`https://api.ashbyhq.com/posting-api/job-board/${encodeURIComponent(ats.slug)}`, {
      signal: AbortSignal.timeout(4500),
    });
    if (!r.ok) return [];
    const data = await r.json();
    return (data.jobs ?? [])
      .filter((j: Record<string, unknown>) => j.isListed !== false)
      .map((j: Record<string, unknown>) => ({
        source: "ashby",
        company: companyName,
        title: String(j.title ?? ""),
        location: String(j.location ?? j.locationName ?? (j.isRemote ? "Remote" : "")),
        url: String(j.jobUrl ?? j.applyUrl ?? ""),
        description: String(j.descriptionPlain ?? "").slice(0, 1800),
        rawHtml: j.descriptionPlain ? undefined : String(j.descriptionHtml ?? "").slice(0, 6000),
        posted_at: sanitizePostedAt(j.publishedAt),
      }));
  }

  if (ats.type === "workable") {
    const r = await fetch(
      `https://apply.workable.com/api/v1/widget/accounts/${encodeURIComponent(ats.slug)}?details=true`,
      { signal: AbortSignal.timeout(4500) }
    );
    if (!r.ok) return [];
    const data = await r.json();
    return (data.jobs ?? []).map((j: Record<string, unknown>) => ({
      source: "workable",
      company: companyName,
      title: String(j.title ?? ""),
      location: [j.city, j.state, j.country].filter(Boolean).join(", ") || (j.telecommuting ? "Remote" : ""),
      url: String(j.url ?? j.shortlink ?? ""),
      description: "",
      rawHtml: String(j.description ?? "").slice(0, 6000),
      posted_at: sanitizePostedAt(j.published_on),
    }));
  }

  return null;
}

function tokenize(text: string): Set<string> {
  const matches = text.toLowerCase().match(/[a-z0-9+#.]{2,}/g) ?? [];
  return new Set(matches);
}

function prefilterJobs(jobs: JobItem[], profile: Record<string, unknown>): Array<{ job: JobItem; hash: string; score: number; level: string }> {
  const skills = ((profile.skills as string[]) ?? []).map((s) => s.toLowerCase().trim()).filter(Boolean);
  const sameTokenSets = ((profile.titles as string[]) ?? []).map((t) => tokenize(t)).filter((s) => s.size > 0);
  const aboveTokenSets = ((profile.target_titles_one_level_above as string[]) ?? [])
    .map((t) => tokenize(t))
    .filter((s) => s.size > 0);
  const userRank = SENIORITY_RANK[String(profile.seniority ?? "").toLowerCase()] ?? 2;

  const sim = (titleTokens: Set<string>, targets: Set<string>[]) => {
    let best = 0;
    for (const tToks of targets) {
      let inter = 0;
      for (const tok of tToks) {
        if (titleTokens.has(tok)) inter++;
      }
      const jacc = inter / Math.max(1, titleTokens.size + tToks.size - inter);
      if (jacc > best) best = jacc;
    }
    return best;
  };

  const scored: Array<{ job: JobItem; hash: string; score: number; level: string; matched: boolean }> = [];
  for (const job of jobs) {
    const title = job.title.toLowerCase();
    const snippet = (job.description || job.rawHtml || "").slice(0, 1000).toLowerCase();
    const hay = `${title}\n${snippet}`;
    let skillHits = 0;
    for (const sk of skills) {
      if (hay.includes(sk)) skillHits++;
    }
    const skillScore = skills.length ? skillHits / skills.length : 0;

    const titleTokens = tokenize(title);
    const sameSim = sim(titleTokens, sameTokenSets);
    const aboveSim = sim(titleTokens, aboveTokenSets);
    const titleSim = Math.max(sameSim, aboveSim);
    let level = aboveSim > sameSim && aboveSim >= 0.35 ? "above" : "same";
    let penalty = 0;
    for (const [re, rank] of SENIORITY_REGEXES) {
      if (re.test(title)) {
        if (rank - userRank === 1) level = "above";
        else if (Math.abs(rank - userRank) >= 2) penalty = 0.2;
        break;
      }
    }

    const remoteBonus = job.location.toLowerCase().includes("remote") ? 0.05 : 0;
    const localScore = 0.55 * skillScore + 0.4 * titleSim + remoteBonus - penalty;
    scored.push({
      job,
      hash: job.hash ?? "",
      score: localScore,
      level,
      matched: titleSim > 0 || skillHits > 0,
    });
  }

  scored.sort((a, b) => b.score - a.score);
  const positive = scored.filter((s) => s.score > 0 && s.matched);
  if (positive.length === 0) return [];
  // Keep up to top 30% capped at 20 per instant click so Edge Function finishes quickly.
  const keepCount = Math.min(20, Math.max(1, Math.ceil(scored.length * 0.3)));
  return positive.slice(0, keepCount);
}

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: CORS_HEADERS });
  }

  try {
    const supabaseUrl = (Deno.env.get("SUPABASE_URL") ?? "").replace(/\/$/, "");
    const anonKey = Deno.env.get("SUPABASE_ANON_KEY") ?? "";
    const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "";
    const authHeader = req.headers.get("Authorization") ?? "";
    if (!authHeader.startsWith("Bearer ")) {
      return jsonResponse({ error: "Missing Authorization header." }, 401);
    }

    // Verify caller identity via Supabase Auth using their JWT.
    const userRes = await fetch(`${supabaseUrl}/auth/v1/user`, {
      headers: { apikey: anonKey, Authorization: authHeader },
    });
    if (!userRes.ok) return jsonResponse({ error: "Unauthorized." }, 401);
    const user = await userRes.json();
    const userId = String(user.id ?? "");
    if (!userId) return jsonResponse({ error: "Invalid user." }, 401);

    const body = await req.json().catch(() => ({}));
    const action = String(body.action ?? "scan_now");

    if (action === "parse_resume") {
      const out = await parseResumeForUser(supabaseUrl, serviceKey, userId);
      return jsonResponse(out);
    }

    if (action !== "scan_now") {
      return jsonResponse({ error: `Unsupported action: ${action}` }, 400);
    }

    const { profile } = await parseResumeForUser(supabaseUrl, serviceKey, userId);

    const [compRes, setRes, chRes] = await Promise.all([
      sbRest(supabaseUrl, serviceKey, `companies?user_id=eq.${userId}&select=name,careers_url`),
      sbRest(supabaseUrl, serviceKey, `settings?user_id=eq.${userId}&select=min_score&limit=1`),
      sbRest(supabaseUrl, serviceKey, `channels?user_id=eq.${userId}&select=id`),
    ]);
    const companies = (await compRes.json()) as Array<{ name: string; careers_url: string }>;
    const settingsRows = (await setRes.json()) as Array<{ min_score: number }>;
    const channels = (await chRes.json()) as Array<{ id: string }>;
    const minScore = Number(settingsRows?.[0]?.min_score ?? 80);

    const fetchedJobs: JobItem[] = [];
    let nonAtsSkipped = 0;

    for (let i = 0; i < companies.length; i += 5) {
      const batch = companies.slice(i, i + 5);
      const results = await Promise.allSettled(batch.map((c) => fetchAtsJobs(c.name, c.careers_url)));
      for (const r of results) {
        if (r.status !== "fulfilled" || r.value === null) {
          nonAtsSkipped++;
        } else {
          fetchedJobs.push(...r.value);
        }
      }
    }

    // Query recent (last 7 days) shared jobs scoped to user's companies/telegram so huge boards don't starve others.
    const orFilters: string[] = [];
    for (const c of companies.slice(0, 20)) {
      const safe = c.name.trim().replace(/[%*()"',]/g, "");
      if (safe) orFilters.push(`company.ilike."${safe}"`);
    }
    if (channels.length > 0) {
      orFilters.push("source.eq.telegram");
    }
    if (orFilters.length > 0) {
      const sevenDaysAgo = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString();
      const sharedRes = await sbRest(
        supabaseUrl,
        serviceKey,
        `jobs?fetched_at=gte.${encodeURIComponent(sevenDaysAgo)}&or=${encodeURIComponent(`(${orFilters.join(",")})`)}&select=id,hash,source,company,title,location,url,description,posted_at&order=fetched_at.desc&limit=120`
      );
      if (sharedRes.ok) {
        const sharedRaw = await sharedRes.json();
        const sharedJobs = Array.isArray(sharedRaw) ? (sharedRaw as JobItem[]) : [];
        fetchedJobs.push(...sharedJobs);
      }
    }

    // Deduplicate synchronously by (company|title|url) so live ATS and shared DB jobs match.
    const deduped: JobItem[] = [];
    const seenKey = new Set<string>();
    for (const job of fetchedJobs) {
      if (!job.title || !job.url) continue;
      const key = `${job.company}|${job.title}|${job.url}`;
      if (seenKey.has(key)) continue;
      seenKey.add(key);
      deduped.push(job);
    }

    const rawSurvivors = prefilterJobs(deduped, profile);
    if (rawSurvivors.length === 0) {
      return jsonResponse({
        jobs_scanned: deduped.length,
        prefiltered_count: 0,
        matches_saved: 0,
        non_ats_skipped: nonAtsSkipped,
      });
    }

    const survivors: typeof rawSurvivors = [];
    const seenHashes = new Set<string>();
    for (const s of rawSurvivors) {
      if (!s.hash) {
        s.hash = await digestHex("SHA-1", `${s.job.company}${s.job.title}${s.job.url}`);
      }
      if (seenHashes.has(s.hash)) continue;
      seenHashes.add(s.hash);
      survivors.push(s);
    }

    // Hydrate full descriptions ONLY for the <= 20 prefiltered finalists to keep CPU/RAM minimal.
    await Promise.allSettled(
      survivors.map(async (s) => {
        if (!s.job.description && s.job.detailUrl) {
          try {
            const dr = await fetch(s.job.detailUrl, { signal: AbortSignal.timeout(3500) });
            if (dr.ok) {
              const d = await dr.json();
              s.job.description = stripHtml(String(d.content ?? ""));
            }
          } catch {
            // Keep title/location fallback if detail fetch times out.
          }
        } else if (!s.job.description && s.job.rawHtml) {
          s.job.description = stripHtml(s.job.rawHtml);
        } else if (s.job.description) {
          s.job.description = normalizeText(s.job.description).slice(0, 1800);
        }
      })
    );

    const hashToId = new Map<string, string>();
    const newJobSurvivors: typeof survivors = [];
    for (const s of survivors) {
      if (s.job.id) {
        hashToId.set(s.hash, s.job.id);
      } else {
        newJobSurvivors.push(s);
      }
    }

    if (newJobSurvivors.length > 0) {
      const jobRows = newJobSurvivors.map((s) => ({
        hash: s.hash,
        source: s.job.source,
        company: s.job.company,
        title: s.job.title,
        location: s.job.location || "",
        url: s.job.url,
        description: s.job.description || "",
        posted_at: sanitizePostedAt(s.job.posted_at),
      }));
      const upsertJobsRes = await sbRest(supabaseUrl, serviceKey, "jobs?on_conflict=hash", {
        method: "POST",
        headers: { Prefer: "resolution=merge-duplicates,return=representation" },
        body: JSON.stringify(jobRows),
      });
      if (!upsertJobsRes.ok) {
        throw new Error(`Supabase jobs upsert failed: ${await upsertJobsRes.text()}`);
      }
      const savedJobs = (await upsertJobsRes.json()) as Array<{ id: string; hash: string }>;
      for (const r of savedJobs) {
        hashToId.set(r.hash, r.id);
      }
    }

    const jobIds = Array.from(hashToId.values());
    let existingRows: Array<{ job_id: string }> = [];
    if (jobIds.length > 0) {
      const existingRes = await sbRest(
        supabaseUrl,
        serviceKey,
        `matches?user_id=eq.${userId}&job_id=in.(${jobIds.join(",")})&select=job_id`
      );
      const existingRaw = await existingRes.json();
      existingRows = Array.isArray(existingRaw) ? (existingRaw as Array<{ job_id: string }>) : [];
    }
    const alreadyScored = new Set(existingRows.map((r) => r.job_id));

    // Score at most 10 unscored finalists per click so Gemini returns reliably in <10s.
    const toScore = survivors
      .filter((s) => {
        const jid = hashToId.get(s.hash);
        return jid && !alreadyScored.has(jid);
      })
      .slice(0, 10);

    const matchesToUpsert: Array<Record<string, unknown>> = [];
    const seenMatchJobIds = new Set<string>();
    for (let i = 0; i < toScore.length; i += 20) {
      const chunk = toScore.slice(i, i + 20);
      const prompt =
        "Score each job 0-100 against the candidate profile. Set level='above' if one seniority level above, else 'same'.\n\n" +
        `Candidate profile:\n${JSON.stringify({
          seniority: profile.seniority,
          years: profile.years,
          skills: profile.skills,
          titles: profile.titles,
          domains: profile.domains,
          education: profile.education,
          target_titles_one_level_above: profile.target_titles_one_level_above,
          work_experience: profile.work_experience,
        })}\n\nJobs:\n` +
        JSON.stringify(
          chunk.map((item, idx) => ({
            job_index: idx,
            company: item.job.company,
            title: item.job.title,
            location: item.job.location,
            tentative_level: item.level,
            description: item.job.description.slice(0, 1800),
          }))
        );

      const scored = await callGemini(prompt, MATCH_BATCH_SCHEMA);
      for (const r of (scored.results as Array<Record<string, unknown>>) ?? []) {
        const idx = Number(r.job_index);
        if (Number.isNaN(idx) || idx < 0 || idx >= chunk.length) continue;
        const score = Math.max(0, Math.min(100, Math.round(Number(r.score ?? 0))));
        if (score < minScore) continue;
        const item = chunk[idx];
        const jobId = hashToId.get(item.hash);
        if (!jobId || seenMatchJobIds.has(jobId)) continue;
        seenMatchJobIds.add(jobId);
        matchesToUpsert.push({
          user_id: userId,
          job_id: jobId,
          score,
          matched_skills: r.matched_skills ?? [],
          missing_skills: r.missing_skills ?? [],
          resume_edits: r.resume_edits_to_reach_90 ?? [],
          level: r.level === "above" || r.level === "same" ? r.level : item.level,
          notified: false,
        });
      }
    }

    if (matchesToUpsert.length > 0) {
      const upsertMatchesRes = await sbRest(supabaseUrl, serviceKey, "matches?on_conflict=user_id,job_id", {
        method: "POST",
        headers: { Prefer: "resolution=merge-duplicates,return=minimal" },
        body: JSON.stringify(matchesToUpsert),
      });
      if (!upsertMatchesRes.ok) {
        throw new Error(`Supabase matches upsert failed: ${await upsertMatchesRes.text()}`);
      }
    }

    return jsonResponse({
      jobs_scanned: deduped.length,
      prefiltered_count: toScore.length,
      matches_saved: matchesToUpsert.length,
      non_ats_skipped: nonAtsSkipped,
    });
  } catch (err) {
    return jsonResponse({ error: err instanceof Error ? err.message : String(err) }, 500);
  }
});

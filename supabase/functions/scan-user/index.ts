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

async function telegramBotApiRaw(
  botToken: string,
  method: string,
  body?: Record<string, unknown>
): Promise<{ ok: boolean; status: number; data: Record<string, unknown> | null; description?: string }> {
  try {
    const res = await fetch(`https://api.telegram.org/bot${botToken}/${method}`, {
      method: body ? "POST" : "GET",
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(5000),
    });
    const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
    if (!res.ok || !data?.ok) {
      return {
        ok: false,
        status: res.status,
        data,
        description: String(data?.description ?? `Telegram HTTP ${res.status}`),
      };
    }
    return { ok: true, status: res.status, data };
  } catch (err) {
    return {
      ok: false,
      status: 0,
      data: null,
      description: err instanceof Error ? err.message : "Telegram request failed",
    };
  }
}

async function telegramBotApi(
  botToken: string,
  method: string,
  body?: Record<string, unknown>
): Promise<Record<string, unknown> | null> {
  const res = await telegramBotApiRaw(botToken, method, body);
  return res.ok ? res.data : null;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

async function syncTelegramBotForUser(
  supabaseUrl: string,
  serviceKey: string,
  userId: string,
  notifyOnLink: boolean,
  includeBotInfo = false
): Promise<{
  configured: boolean;
  linked: boolean;
  chat_id: string | null;
  bot_username: string | null;
  telegram_error: string | null;
}> {
  const botToken = (Deno.env.get("TELEGRAM_BOT_TOKEN") ?? "").trim();
  const userRes = await sbRest(supabaseUrl, serviceKey, `users?id=eq.${userId}&select=telegram_chat_id&limit=1`);
  const userRows = userRes.ok ? ((await userRes.json()) as Array<{ telegram_chat_id: string | null }>) : [];
  const existingChatId = userRows?.[0]?.telegram_chat_id ?? null;
  if (!botToken) {
    return {
      configured: false,
      linked: Boolean(existingChatId),
      chat_id: existingChatId,
      bot_username: null,
      telegram_error: "TELEGRAM_BOT_TOKEN is not set in Supabase Edge Function Secrets.",
    };
  }

  let botUsername: string | null = null;
  if (includeBotInfo) {
    const meRes = await telegramBotApiRaw(botToken, "getMe");
    if (!meRes.ok) {
      return {
        configured: true,
        linked: Boolean(existingChatId),
        chat_id: existingChatId,
        bot_username: null,
        telegram_error: meRes.description ?? "Failed to reach Telegram Bot API (check TELEGRAM_BOT_TOKEN).",
      };
    }
    const meResult = meRes.data?.result as Record<string, unknown> | undefined;
    if (meResult?.username) {
      botUsername = String(meResult.username).replace(/^@/, "");
    }
  }

  let matchedChatId: string | null = null;
  let offset: number | undefined = undefined;
  let telegramError: string | null = null;
  for (let page = 0; page < 5; page++) {
    const path = offset !== undefined ? `getUpdates?limit=100&offset=${offset}` : "getUpdates?limit=100";
    const updRes = await telegramBotApiRaw(botToken, path);
    if (!updRes.ok) {
      telegramError = updRes.description ?? "Failed to read Telegram bot updates.";
      break;
    }
    const list = Array.isArray(updRes.data?.result) ? (updRes.data.result as Array<Record<string, unknown>>) : [];
    const discoveredLinks = new Map<string, string>();
    for (const item of list) {
      const msg = (item.message ?? item.edited_message) as Record<string, unknown> | undefined;
      const text = String(msg?.text ?? "").trim();
      const chatId = (msg?.chat as Record<string, unknown> | undefined)?.id;
      if (chatId === undefined || chatId === null || !text) continue;
      let candidateUid: string | null = null;
      if (/^\/start(?:@\S+)?\s+/i.test(text)) {
        const parts = text.split(/\s+/);
        if (parts.length >= 2 && UUID_RE.test(parts[1])) candidateUid = parts[1];
      } else if (UUID_RE.test(text)) {
        candidateUid = text;
      }
      if (candidateUid) {
        discoveredLinks.set(candidateUid, String(chatId));
      }
    }

    if (discoveredLinks.has(userId)) {
      matchedChatId = discoveredLinks.get(userId) ?? null;
    }

    // Persist any other pending /start <uuid> links if queue is full so advancing offset never drops users.
    if (list.length < 100) break;
    for (const [uid, cid] of discoveredLinks.entries()) {
      if (uid !== userId) {
        await sbRest(supabaseUrl, serviceKey, "users?on_conflict=id", {
          method: "POST",
          headers: { Prefer: "resolution=merge-duplicates" },
          body: JSON.stringify({ id: uid, telegram_chat_id: cid }),
        });
      }
    }
    const lastId = Number(list[list.length - 1]?.update_id ?? 0);
    if (!lastId) break;
    offset = lastId + 1;
  }

  if (matchedChatId && matchedChatId !== existingChatId) {
    const saveRes = await sbRest(supabaseUrl, serviceKey, "users?on_conflict=id", {
      method: "POST",
      headers: { Prefer: "resolution=merge-duplicates" },
      body: JSON.stringify({ id: userId, telegram_chat_id: matchedChatId }),
    });
    if (!saveRes.ok) {
      throw new Error(`Failed to save Telegram chat ID: ${await saveRes.text()}`);
    }
    if (notifyOnLink) {
      await telegramBotApi(botToken, "sendMessage", {
        chat_id: matchedChatId,
        text: "✅ Job Monitor connected! High-scoring matching jobs will appear here too.",
      });
    }
    return {
      configured: true,
      linked: true,
      chat_id: matchedChatId,
      bot_username: botUsername,
      telegram_error: null,
    };
  }

  return {
    configured: true,
    linked: Boolean(matchedChatId || existingChatId),
    chat_id: matchedChatId || existingChatId,
    bot_username: botUsername,
    telegram_error: telegramError,
  };
}

async function callGemini(prompt: string, schema: unknown): Promise<Record<string, unknown>> {
  const apiKey = Deno.env.get("GEMINI_API_KEY") ?? "";
  if (!apiKey) throw new Error("GEMINI_API_KEY secret is not configured in Supabase Edge Functions.");

  const primary = Deno.env.get("GEMINI_MODEL") || "gemini-3.1-flash-lite";
  const fallback = Deno.env.get("GEMINI_FALLBACK_MODEL") || "gemini-3.5-flash-lite";
  const models = Array.from(new Set([primary, fallback, "gemini-flash-lite-latest"].filter(Boolean)));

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
    const timeoutMs = mIdx === 0 ? 15000 : 12000;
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
      lastBody = `${model}: ${err instanceof Error ? err.message : String(err)}`;
      continue;
    }
    if (res.ok) {
      const data = await res.json();
      const rawText = data?.candidates?.[0]?.content?.parts?.[0]?.text;
      if (!rawText) {
        throw new Error(`Gemini (${model}) returned an empty response.`);
      }
      return JSON.parse(rawText);
    }
    lastStatus = res.status;
    lastBody = `${model}: ${(await res.text()).slice(0, 260)}`;
    if (res.status !== 429 && res.status !== 503 && res.status !== 404) {
      throw new Error(`Gemini HTTP ${res.status}: ${lastBody}`);
    }
  }
  throw new Error(`Gemini HTTP ${lastStatus}: ${lastBody}`);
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

  const sr = url.match(/(?:jobs|careers)\.smartrecruiters\.com\/([A-Za-z0-9_.-]+)/i);
  if (sr) return { type: "smartrecruiters", slug: sr[1] };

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

function extractJsonLdJobs(companyName: string, html: string, baseUrl: string): JobItem[] {
  const jobs: JobItem[] = [];
  const scripts = html.matchAll(/<script[^>]*type=["']application\/ld\+json["'][^>]*>([\s\S]*?)<\/script>/gi);
  for (const m of scripts) {
    try {
      const parsed = JSON.parse(m[1].trim());
      const nodes: Array<Record<string, unknown>> = Array.isArray(parsed)
        ? parsed
        : Array.isArray(parsed?.["@graph"])
          ? parsed["@graph"]
          : [parsed];
      for (const n of nodes) {
        const t = n?.["@type"];
        const isJob = t === "JobPosting" || (Array.isArray(t) && t.includes("JobPosting"));
        if (!isJob || !n.title) continue;
        let url = String(n.url ?? n.sameAs ?? baseUrl);
        try {
          url = new URL(url, baseUrl).toString();
        } catch {
          // keep raw
        }
        const locObj = n.jobLocation as Record<string, unknown> | Array<Record<string, unknown>> | undefined;
        const firstLoc = Array.isArray(locObj) ? locObj[0] : locObj;
        const addr = (firstLoc?.address as Record<string, unknown> | undefined) ?? {};
        const location =
          [addr.addressLocality, addr.addressRegion, addr.addressCountry].filter(Boolean).join(", ") ||
          (n.jobLocationType === "TELECOMMUTE" ? "Remote" : "");
        jobs.push({
          source: "custom_html",
          company: companyName,
          title: normalizeText(String(n.title)),
          location,
          url,
          description: stripHtml(String(n.description ?? "")),
          posted_at: sanitizePostedAt(n.datePosted),
        });
      }
    } catch {
      // Ignore malformed JSON-LD script blocks
    }
  }
  return jobs;
}

function extractHtmlAnchorJobs(companyName: string, html: string, baseUrl: string): JobItem[] {
  const jobs: JobItem[] = [];
  const seen = new Set<string>();
  const anchors = html.matchAll(/<a\b[^>]*href=["']([^"'#]+)["'][^>]*>([\s\S]*?)<\/a>/gi);
  for (const m of anchors) {
    const rawHref = m[1].trim();
    if (/^(?:javascript:|mailto:|tel:)/i.test(rawHref)) continue;
    let absUrl: string;
    try {
      absUrl = new URL(rawHref, baseUrl).toString();
    } catch {
      continue;
    }
    const lowerUrl = absUrl.toLowerCase();
    if (
      lowerUrl === baseUrl.toLowerCase() ||
      !/(?:\/job\/|\/jobs\/|\/opening|\/position|\/requisition|\/vacancy|jobid=|gh_jid=|lever-origin)/i.test(lowerUrl)
    ) {
      continue;
    }
    const title = normalizeText(m[2].replace(/<[^>]+>/g, " "));
    if (title.length < 6 || title.length > 140 || /^(?:apply|view|learn more|jobs|careers|see all)$/i.test(title)) {
      continue;
    }
    if (seen.has(absUrl)) continue;
    seen.add(absUrl);
    jobs.push({
      source: "custom_html",
      company: companyName,
      title,
      location: "",
      url: absUrl,
      description: title,
      posted_at: null,
    });
    if (jobs.length >= 250) break;
  }
  return jobs;
}

function parseTelegramPublicHtml(html: string, channelUsername: string): JobItem[] {
  const jobs: JobItem[] = [];
  const postChunks = html.split(`data-post="`).slice(1);
  for (const chunk of postChunks.slice(-20)) {
    const postIdMatch = chunk.match(/^([^"]+)"/);
    const postId = postIdMatch?.[1] ?? channelUsername;
    const textMatch = chunk.match(/tgme_widget_message_text[^>]*>([\s\S]*?)<\/div>/i);
    if (!textMatch) continue;
    const bodyHtml = textMatch[1];
    const bolds = Array.from(bodyHtml.matchAll(/<b[^>]*>([\s\S]*?)<\/b>/gi))
      .map((b) => normalizeText(b[1].replace(/<[^>]+>/g, " ")))
      .filter((t) => /[a-z0-9]/i.test(t) && t.length > 1 && !/^(?:salary|location|mode|level|stipend|apply|link|experience):?$/i.test(t));

    const extLinks = Array.from(bodyHtml.matchAll(/<a\b[^>]*href=["'](https?:\/\/[^"']+)["']/gi))
      .map((a) => a[1].trim())
      .filter((u) => !/^https?:\/\/(?:t\.me|telegram\.me)\//i.test(u));

    const plain = stripHtml(bodyHtml.replace(/<br\s*\/?>/gi, "\n"));
    if (!plain) continue;
    const looksLikeJob =
      extLinks.length > 0 ||
      /\b(?:hiring|engineer|developer|analyst|intern|scientist|manager|architect|consultant|role|job|apply)\b/i.test(plain);
    if (!looksLikeJob) continue;

    const lines = plain.split("\n").map((l) => l.trim()).filter(Boolean);
    const company = bolds[0] || lines[0]?.slice(0, 80) || `@${channelUsername}`;
    const title = bolds[1] || lines[1]?.slice(0, 120) || lines[0]?.slice(0, 120) || "Job Opening";
    const locMatch = plain.match(/Location:\s*([^\n]+)/i);
    const timeMatch = chunk.match(/<time[^>]*datetime=["']([^"']+)["']/i);
    const applyUrl = extLinks[0] || `https://t.me/${postId}`;

    jobs.push({
      source: "telegram",
      company: company.slice(0, 120),
      title: title.slice(0, 160),
      location: locMatch?.[1]?.trim() ?? "",
      url: applyUrl,
      description: plain,
      posted_at: sanitizePostedAt(timeMatch?.[1]),
    });
  }
  return jobs;
}

async function fetchPublicTelegramChannels(handles: string[]): Promise<JobItem[]> {
  const publicUsers = handles
    .map((h) => h.trim().replace(/^https?:\/\/(?:t\.me|telegram\.me)\/(?:s\/)?/i, "").replace(/^@/, "").split("/")[0])
    .filter((u) => u && !/^-?\d+$/.test(u))
    .slice(0, 15);
  if (publicUsers.length === 0) return [];

  const results = await Promise.allSettled(
    publicUsers.map(async (username) => {
      const collected: JobItem[] = [];
      let beforeId: string | null = null;
      for (let page = 0; page < 3; page++) {
        const pageUrl = beforeId
          ? `https://t.me/s/${encodeURIComponent(username)}?before=${encodeURIComponent(beforeId)}`
          : `https://t.me/s/${encodeURIComponent(username)}`;
        const res = await fetch(pageUrl, {
          headers: { "User-Agent": "Mozilla/5.0" },
          signal: AbortSignal.timeout(4000),
        });
        if (!res.ok) break;
        const html = await readLimitedText(res, 160000);
        collected.push(...parseTelegramPublicHtml(html, username));
        const firstIdMatch = html.match(/data-post="[^"/]+\/(\d+)"/);
        if (!firstIdMatch || firstIdMatch[1] === beforeId) break;
        beforeId = firstIdMatch[1];
      }
      return collected;
    })
  );

  const out: JobItem[] = [];
  for (const r of results) {
    if (r.status === "fulfilled") out.push(...r.value);
  }
  return out;
}

async function triggerGitHubScanWorkflow(): Promise<{ configured: boolean; triggered: boolean; error?: string }> {
  const token = (Deno.env.get("GITHUB_ACTIONS_TOKEN") ?? "").trim();
  if (!token) return { configured: false, triggered: false };
  const repo = (Deno.env.get("GITHUB_REPO") ?? "mishraji900/Jobtracker").trim();
  const ref = (Deno.env.get("GITHUB_REF") ?? "main").trim();
  try {
    const res = await fetch(`https://api.github.com/repos/${repo}/actions/workflows/scan.yml/dispatches`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "JobMonitorEdge/1.0",
      },
      body: JSON.stringify({ ref, inputs: { mode: "scan" } }),
      signal: AbortSignal.timeout(3500),
    });
    if (!res.ok) {
      const msg = (await res.text()).slice(0, 140);
      return { configured: true, triggered: false, error: `GitHub dispatch HTTP ${res.status}: ${msg}` };
    }
    return { configured: true, triggered: true };
  } catch (err) {
    return { configured: true, triggered: false, error: err instanceof Error ? err.message : String(err) };
  }
}

async function fetchAtsOrCustomJobs(
  companyName: string,
  careersUrl: string
): Promise<{ jobs: JobItem[]; mode: "ats" | "html" | "needs_browser" }> {
  let ats = detectAts(careersUrl);
  let customHtml = "";

  if (!ats) {
    try {
      const res = await fetch(careersUrl, {
        headers: { "User-Agent": "JobMonitorBot/1.0 (+https://github.com/mishraji900/Jobtracker)" },
        signal: AbortSignal.timeout(4000),
      });
      if (res.ok) {
        customHtml = await readLimitedText(res, 131072);
        const embedMatches = customHtml.match(
          /https?:\/\/(?:(?:boards|job-boards(?:\.eu)?)\.greenhouse\.io|jobs(?:\.eu)?\.lever\.co|jobs\.ashbyhq\.com|apply\.workable\.com|(?:jobs|careers)\.smartrecruiters\.com)[^\s"'<>]+/gi
        );
        for (const candidate of embedMatches ?? []) {
          const detected = detectAts(candidate);
          if (detected) {
            ats = detected;
            break;
          }
        }
      }
    } catch {
      // Blocked or timed out custom page needs Playwright browser runner.
    }
  }

  if (!ats) {
    if (customHtml) {
      const ldJobs = extractJsonLdJobs(companyName, customHtml, careersUrl);
      if (ldJobs.length > 0) return { jobs: ldJobs, mode: "html" };
      const anchorJobs = extractHtmlAnchorJobs(companyName, customHtml, careersUrl);
      if (anchorJobs.length > 0) return { jobs: anchorJobs, mode: "html" };
    }
    return { jobs: [], mode: "needs_browser" };
  }

  if (ats.type === "greenhouse") {
    // Fetch lightweight list (no ?content=true) to stay well within Edge Function CPU/memory limits.
    const r = await fetch(
      `https://boards-api.greenhouse.io/v1/boards/${encodeURIComponent(ats.slug)}/jobs`,
      { signal: AbortSignal.timeout(4500) }
    );
    if (!r.ok) return { jobs: [], mode: "ats" };
    const data = await r.json();
    const jobs = (data.jobs ?? []).map((j: Record<string, unknown>) => ({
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
    return { jobs, mode: "ats" };
  }

  if (ats.type === "lever") {
    // Paginate Lever in light chunks (limit=60) so all postings pull without large single-payload spikes.
    const jobs: JobItem[] = [];
    const pageLimit = 60;
    for (let skip = 0; skip < 300; skip += pageLimit) {
      const r = await fetch(
        `https://${ats.host}/v0/postings/${encodeURIComponent(ats.slug)}?mode=json&skip=${skip}&limit=${pageLimit}`,
        { signal: AbortSignal.timeout(8000) }
      );
      if (!r.ok) break;
      const list = await r.json();
      const items = Array.isArray(list) ? list : [];
      for (const j of items as Array<Record<string, unknown>>) {
        jobs.push({
          source: "lever",
          company: companyName,
          title: String(j.text ?? ""),
          location: String((j.categories as Record<string, unknown> | undefined)?.location ?? j.workplaceType ?? ""),
          url: String(j.hostedUrl ?? j.applyUrl ?? ""),
          description: String(j.descriptionPlain ?? "").slice(0, 1800),
          rawHtml: j.descriptionPlain ? undefined : String(j.description ?? "").slice(0, 6000),
          posted_at: typeof j.createdAt === "number" ? new Date(j.createdAt).toISOString() : null,
        });
      }
      if (items.length < pageLimit) break;
    }
    return { jobs, mode: "ats" };
  }

  if (ats.type === "ashby") {
    const r = await fetch(`https://api.ashbyhq.com/posting-api/job-board/${encodeURIComponent(ats.slug)}`, {
      signal: AbortSignal.timeout(4500),
    });
    if (!r.ok) return { jobs: [], mode: "ats" };
    const data = await r.json();
    const jobs = (data.jobs ?? [])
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
    return { jobs, mode: "ats" };
  }

  if (ats.type === "workable") {
    const r = await fetch(
      `https://apply.workable.com/api/v1/widget/accounts/${encodeURIComponent(ats.slug)}?details=true`,
      { signal: AbortSignal.timeout(4500) }
    );
    if (!r.ok) return { jobs: [], mode: "ats" };
    const data = await r.json();
    const jobs = (data.jobs ?? []).map((j: Record<string, unknown>) => ({
      source: "workable",
      company: companyName,
      title: String(j.title ?? ""),
      location: [j.city, j.state, j.country].filter(Boolean).join(", ") || (j.telecommuting ? "Remote" : ""),
      url: String(j.url ?? j.shortlink ?? ""),
      description: "",
      rawHtml: String(j.description ?? "").slice(0, 6000),
      posted_at: sanitizePostedAt(j.published_on),
    }));
    return { jobs, mode: "ats" };
  }

  if (ats.type === "smartrecruiters") {
    const jobs: JobItem[] = [];
    const pageLimit = 100;
    for (let offset = 0; offset < 500; offset += pageLimit) {
      const r = await fetch(
        `https://api.smartrecruiters.com/v1/companies/${encodeURIComponent(ats.slug)}/postings?limit=${pageLimit}&offset=${offset}`,
        { signal: AbortSignal.timeout(4500) }
      );
      if (!r.ok) break;
      const data = await r.json();
      const items = (data.content ?? []) as Array<Record<string, unknown>>;
      for (const j of items) {
        const loc = (j.location as Record<string, unknown> | undefined) ?? {};
        const id = String(j.id ?? "");
        jobs.push({
          source: "smartrecruiters",
          company: companyName,
          title: String(j.name ?? ""),
          location: String(loc.fullLocation ?? loc.city ?? (loc.remote ? "Remote" : "")),
          url: `https://jobs.smartrecruiters.com/${encodeURIComponent(ats.slug)}/${encodeURIComponent(id)}`,
          description: "",
          detailUrl: id
            ? `https://api.smartrecruiters.com/v1/companies/${encodeURIComponent(ats.slug)}/postings/${encodeURIComponent(id)}`
            : undefined,
          posted_at: sanitizePostedAt(j.releasedDate),
        });
      }
      if (items.length < pageLimit) break;
    }
    return { jobs, mode: "ats" };
  }

  return { jobs: [], mode: "needs_browser" };
}

function tokenize(text: string): Set<string> {
  const matches = text.toLowerCase().match(/[a-z0-9+#.]{2,}/g) ?? [];
  return new Set(matches);
}

function roundRobinPick<T extends { job: JobItem }>(items: T[], limit: number): T[] {
  const buckets = new Map<string, T[]>();
  for (const item of items) {
    const key = item.job.source === "telegram" ? "__telegram__" : item.job.company.toLowerCase().trim();
    const list = buckets.get(key) ?? [];
    list.push(item);
    buckets.set(key, list);
  }
  const queues = Array.from(buckets.values());
  const out: T[] = [];
  let round = 0;
  while (out.length < limit) {
    let added = false;
    for (const q of queues) {
      if (round < q.length) {
        out.push(q[round]);
        added = true;
        if (out.length >= limit) break;
      }
    }
    if (!added) break;
    round++;
  }
  return out;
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
  // Keep up to 120 balanced candidates across companies and Telegram channels.
  const keepCount = Math.min(120, Math.max(20, Math.ceil(scored.length * 0.5)));
  const out = roundRobinPick(positive, keepCount);
  out.sort((a, b) => b.score - a.score);
  return out;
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

    if (action === "sync_telegram") {
      const tgOut = await syncTelegramBotForUser(supabaseUrl, serviceKey, userId, true, true);
      return jsonResponse(tgOut);
    }

    if (action === "status") {
      const runRes = await sbRest(
        supabaseUrl,
        serviceKey,
        "runs?select=started_at,source,status&order=started_at.desc&limit=1"
      );
      const runRows = runRes.ok
        ? ((await runRes.json()) as Array<{ started_at: string; source: string; status: string }>)
        : [];
      const latest = runRows[0] ?? null;
      return jsonResponse({
        last_run_at: latest?.started_at ?? null,
        last_run_source: latest?.source ?? null,
        last_run_status: latest?.status ?? null,
      });
    }

    if (action !== "scan_now") {
      return jsonResponse({ error: `Unsupported action: ${action}` }, 400);
    }

    const skipDispatch = Boolean(body.skip_dispatch);
    const skipLiveFetch = Boolean(body.skip_live_fetch);

    const [{ profile }, tgLink] = await Promise.all([
      parseResumeForUser(supabaseUrl, serviceKey, userId),
      skipLiveFetch
        ? Promise.resolve({ configured: true, linked: true, chat_id: null } as {
            configured: boolean;
            linked: boolean;
            chat_id: string | null;
          })
        : syncTelegramBotForUser(supabaseUrl, serviceKey, userId, true),
    ]);

    const [compRes, setRes, chRes] = await Promise.all([
      sbRest(supabaseUrl, serviceKey, `companies?user_id=eq.${userId}&select=name,careers_url`),
      sbRest(supabaseUrl, serviceKey, `settings?user_id=eq.${userId}&select=min_score,channels_enabled&limit=1`),
      sbRest(supabaseUrl, serviceKey, `channels?user_id=eq.${userId}&select=id,handle`),
    ]);
    const companies = (await compRes.json()) as Array<{ name: string; careers_url: string }>;
    const settingsRows = (await setRes.json()) as Array<{ min_score: number; channels_enabled?: string[] }>;
    const channels = (await chRes.json()) as Array<{ id: string; handle: string }>;
    const minScore = Number(settingsRows?.[0]?.min_score ?? 80);
    const telegramDigestEnabled = (settingsRows?.[0]?.channels_enabled ?? []).includes("telegram");

    // STEP 1: Check complete public.jobs (last 7 days) first to know every job already stored.
    const sevenDaysAgo = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString();
    const allDbJobs: JobItem[] = [];
    {
      const basePath = `jobs?fetched_at=gte.${encodeURIComponent(sevenDaysAgo)}&select=id,hash,source,company,title,location,url,description,posted_at&order=fetched_at.desc`;
      const pageSize = 1000;
      let offset = 0;
      while (true) {
        const res = await sbRest(supabaseUrl, serviceKey, basePath, {
          headers: { Range: `${offset}-${offset + pageSize - 1}` },
        });
        if (!res.ok) break;
        const raw = await res.json();
        const page = Array.isArray(raw) ? (raw as JobItem[]) : [];
        allDbJobs.push(...page);
        if (page.length < pageSize) break;
        offset += pageSize;
      }
    }

    const dbHashToId = new Map<string, string>();
    const dbKeySet = new Set<string>();
    const userCompanyNames = new Set(companies.map((c) => c.name.toLowerCase().trim()).filter(Boolean));
    const hasTgChannels = channels.length > 0;
    const candidatePool: JobItem[] = [];
    for (const dbJob of allDbJobs) {
      if (dbJob.hash && dbJob.id) dbHashToId.set(dbJob.hash, dbJob.id);
      if (dbJob.title && dbJob.url) {
        dbKeySet.add(`${dbJob.company}|${dbJob.title}|${dbJob.url}`);
      }
      if (
        userCompanyNames.has(dbJob.company.toLowerCase().trim()) ||
        (hasTgChannels && dbJob.source === "telegram")
      ) {
        candidatePool.push(dbJob);
      }
    }
    const cachedDbCount = candidatePool.length;

    // STEP 2: Scan company websites + Telegram channels simultaneously, find ONLY what's new, and add to public.jobs.
    const liveScraped: JobItem[] = [];
    let nonAtsSkipped = 0;

    if (!skipLiveFetch) {
      const fetchCompaniesLive = async () => {
        for (let i = 0; i < companies.length; i += 5) {
          const batch = companies.slice(i, i + 5);
          const results = await Promise.allSettled(batch.map((c) => fetchAtsOrCustomJobs(c.name, c.careers_url)));
          for (const r of results) {
            if (r.status !== "fulfilled" || r.value.mode === "needs_browser") {
              nonAtsSkipped++;
            } else {
              liveScraped.push(...r.value.jobs);
            }
          }
        }
      };

      const fetchTelegramLive = async () => {
        if (!hasTgChannels) return [] as JobItem[];
        return await fetchPublicTelegramChannels(channels.map((c) => c.handle));
      };

      const [, tgLiveJobs] = await Promise.all([fetchCompaniesLive(), fetchTelegramLive()]);
      liveScraped.push(...tgLiveJobs);
    }
    const liveJobsCount = liveScraped.length;

    const bgRunnerPromise =
      !skipDispatch && (nonAtsSkipped > 0 || hasTgChannels)
        ? triggerGitHubScanWorkflow()
        : Promise.resolve({ configured: false, triggered: false } as {
            configured: boolean;
            triggered: boolean;
            error?: string;
          });

    // Keep only truly NEW jobs not already present in public.jobs from Step 1, then insert them into DB.
    const newJobs: JobItem[] = [];
    const seenLiveKeys = new Set<string>();
    const seenLiveHashes = new Set<string>();
    for (const job of liveScraped) {
      if (!job.title || !job.url) continue;
      const key = `${job.company}|${job.title}|${job.url}`;
      if (dbKeySet.has(key) || seenLiveKeys.has(key)) continue;
      seenLiveKeys.add(key);
      const h = await digestHex("SHA-1", `${job.company}${job.title}${job.url}`);
      if (dbHashToId.has(h) || seenLiveHashes.has(h)) continue;
      seenLiveHashes.add(h);
      newJobs.push({ ...job, hash: h });
    }

    if (newJobs.length > 0) {
      const insertChunkSize = 100;
      for (let i = 0; i < newJobs.length; i += insertChunkSize) {
        const chunk = newJobs.slice(i, i + insertChunkSize);
        const rows = chunk.map((j) => ({
          hash: j.hash,
          source: j.source,
          company: j.company,
          title: j.title,
          location: j.location || "",
          url: j.url,
          description: j.description ? normalizeText(j.description).slice(0, 1800) : stripHtml(j.rawHtml || ""),
          posted_at: sanitizePostedAt(j.posted_at),
        }));
        const insRes = await sbRest(supabaseUrl, serviceKey, "jobs?on_conflict=hash", {
          method: "POST",
          headers: { Prefer: "resolution=ignore-duplicates,return=representation" },
          body: JSON.stringify(rows),
        });
        if (!insRes.ok) {
          throw new Error(`Supabase new jobs insert failed: ${await insRes.text()}`);
        }
        const saved = (await insRes.json()) as Array<{ id: string; hash: string }>;
        for (const r of saved) {
          dbHashToId.set(r.hash, r.id);
        }
      }
      for (const nj of newJobs) {
        const savedId = nj.hash ? dbHashToId.get(nj.hash) : undefined;
        if (savedId) nj.id = savedId;
        candidatePool.push(nj);
      }
    }

    // STEP 3: Check the complete deduplicated DB pool against the user's resume to find 80+ matches.
    const deduped: JobItem[] = [];
    const seenKey = new Set<string>();
    for (const job of candidatePool) {
      if (!job.title || !job.url) continue;
      const key = `${job.company}|${job.title}|${job.url}`;
      if (seenKey.has(key)) continue;
      seenKey.add(key);
      deduped.push(job);
    }

    const rawSurvivors = prefilterJobs(deduped, profile);
    if (rawSurvivors.length === 0) {
      const bgRunner = await bgRunnerPromise;
      return jsonResponse({
        jobs_scanned: deduped.length,
        live_jobs_count: liveJobsCount,
        cached_db_count: cachedDbCount,
        prefiltered_count: 0,
        matches_saved: 0,
        companies_checked: companies.length,
        ats_live_count: Math.max(0, companies.length - nonAtsSkipped),
        non_ats_skipped: nonAtsSkipped,
        channels_checked: channels.length,
        telegram_linked: tgLink.linked,
        telegram_notified: 0,
        background_runner_configured: bgRunner.configured,
        background_runner_triggered: bgRunner.triggered,
        background_runner_error: bgRunner.error ?? null,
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

    // Hydrate full descriptions ONLY for the <= 20 prefiltered finalists (including stub DB rows < 80 chars).
    await Promise.allSettled(
      survivors.map(async (s) => {
        if (!s.job.description && s.job.detailUrl) {
          try {
            const dr = await fetch(s.job.detailUrl, { signal: AbortSignal.timeout(3500) });
            if (dr.ok) {
              const d = await dr.json();
              const srSecs = d?.jobAd?.sections;
              if (srSecs) {
                const rawSr = [
                  srSecs.jobDescription?.text,
                  srSecs.qualifications?.text,
                  srSecs.additionalInformation?.text,
                ]
                  .filter(Boolean)
                  .join("\n");
                s.job.description = stripHtml(rawSr);
                if (d?.postingUrl) s.job.url = String(d.postingUrl);
              } else {
                s.job.description = stripHtml(String(d.content ?? ""));
              }
            }
          } catch {
            // Keep title/location fallback if detail fetch times out.
          }
        } else if (!s.job.description && s.job.rawHtml) {
          s.job.description = stripHtml(s.job.rawHtml);
        } else if (
          s.job.description.trim().length < 80 &&
          /^https?:\/\//i.test(s.job.url) &&
          !/linkedin\.com|t\.me|telegram\.me/i.test(s.job.url)
        ) {
          try {
            const srMatch = s.job.url.match(/jobs\.smartrecruiters\.com\/([^/]+)\/([^-/?#]+)/i);
            if (srMatch) {
              const srRes = await fetch(
                `https://api.smartrecruiters.com/v1/companies/${encodeURIComponent(srMatch[1])}/postings/${encodeURIComponent(srMatch[2])}`,
                { signal: AbortSignal.timeout(3500) }
              );
              if (srRes.ok) {
                const d = await srRes.json();
                const srSecs = d?.jobAd?.sections;
                const rawSr = [srSecs?.jobDescription?.text, srSecs?.qualifications?.text]
                  .filter(Boolean)
                  .join("\n");
                const cleaned = stripHtml(rawSr);
                if (cleaned.length > 40) s.job.description = cleaned;
              }
            } else {
              const dr = await fetch(s.job.url, {
                headers: { "User-Agent": "JobMonitorBot/1.0 (+https://github.com/mishraji900/Jobtracker)" },
                signal: AbortSignal.timeout(3500),
              });
              if (dr.ok) {
                const body = stripHtml(await readLimitedText(dr, 40960));
                if (body.length > 80) {
                  s.job.description = `${s.job.description}\n\n${body}`.slice(0, 1800);
                }
              }
            }
          } catch {
            s.job.description = normalizeText(s.job.description).slice(0, 1800);
          }
        } else if (s.job.description) {
          s.job.description = normalizeText(s.job.description).slice(0, 1800);
        }
      })
    );

    const hashToId = new Map<string, string>(dbHashToId);
    for (const s of survivors) {
      if (s.job.id && !hashToId.has(s.hash)) {
        hashToId.set(s.hash, s.job.id);
      }
    }

    const existingRows: Array<{ job_id: string }> = [];
    {
      const baseMatchPath = `matches?user_id=eq.${userId}&select=job_id`;
      const pageSize = 1000;
      let offset = 0;
      while (true) {
        const existingRes = await sbRest(supabaseUrl, serviceKey, baseMatchPath, {
          headers: { Range: `${offset}-${offset + pageSize - 1}` },
        });
        if (!existingRes.ok) {
          throw new Error(`Supabase existing matches lookup failed: ${await existingRes.text()}`);
        }
        const existingRaw = await existingRes.json();
        const page = Array.isArray(existingRaw) ? (existingRaw as Array<{ job_id: string }>) : [];
        existingRows.push(...page);
        if (page.length < pageSize) break;
        offset += pageSize;
      }
    }
    const alreadyScored = new Set(existingRows.map((r) => r.job_id));

    // Score up to 15 unscored finalists per click round-robin across companies and Telegram.
    const unscored = survivors.filter((s) => {
      const jid = hashToId.get(s.hash);
      return jid && !alreadyScored.has(jid);
    });
    const toScore = roundRobinPick(unscored, 15);
    const remainingUnscored = Math.max(0, unscored.length - toScore.length);

    const matchesToUpsert: Array<Record<string, unknown>> = [];
    const matchPreviews: Array<{ jobId: string; company: string; title: string; score: number; level: string; url: string }> = [];
    const seenMatchJobIds = new Set<string>();
    const storeFloor = Math.min(minScore, 40);
    let matchesAboveMin = 0;
    let bestScore = 0;
    for (let i = 0; i < toScore.length; i += 15) {
      const chunk = toScore.slice(i, i + 15);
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
            description: item.job.description.slice(0, 600),
          }))
        );

      const scored = await callGemini(prompt, MATCH_BATCH_SCHEMA);
      for (const r of (scored.results as Array<Record<string, unknown>>) ?? []) {
        const idx = Number(r.job_index);
        if (Number.isNaN(idx) || idx < 0 || idx >= chunk.length) continue;
        const score = Math.max(0, Math.min(100, Math.round(Number(r.score ?? 0))));
        if (score > bestScore) bestScore = score;
        if (score < storeFloor) continue;
        const item = chunk[idx];
        const jobId = hashToId.get(item.hash);
        if (!jobId || seenMatchJobIds.has(jobId)) continue;
        seenMatchJobIds.add(jobId);
        const level = r.level === "above" || r.level === "same" ? String(r.level) : item.level;
        matchesToUpsert.push({
          user_id: userId,
          job_id: jobId,
          score,
          matched_skills: r.matched_skills ?? [],
          missing_skills: r.missing_skills ?? [],
          resume_edits: r.resume_edits_to_reach_90 ?? [],
          level,
          notified: false,
        });
        if (score >= minScore) {
          matchesAboveMin++;
          matchPreviews.push({
            jobId,
            company: item.job.company,
            title: item.job.title,
            score,
            level,
            url: item.job.url,
          });
        }
      }
    }

    let telegramNotified = 0;
    const botToken = (Deno.env.get("TELEGRAM_BOT_TOKEN") ?? "").trim();
    if (matchPreviews.length > 0 && telegramDigestEnabled && botToken && tgLink.chat_id) {
      const lines = matchPreviews.map(
        (m, idx) =>
          `${idx + 1}. ${m.title} — ${m.company} (${m.score}/100${m.level === "above" ? ", Level-Up" : ""})\n${m.url}`
      );
      const sent = await telegramBotApi(botToken, "sendMessage", {
        chat_id: tgLink.chat_id,
        text: `Job Monitor (${matchPreviews.length} valid match${matchPreviews.length === 1 ? "" : "es"}):\n\n${lines.join("\n\n")}`,
        disable_web_page_preview: true,
      });
      if (sent) {
        const notifiedIds = new Set(matchPreviews.map((m) => m.jobId));
        telegramNotified = matchPreviews.length;
        for (const row of matchesToUpsert) {
          if (notifiedIds.has(String(row.job_id))) row.notified = true;
        }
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

    const bgRunner = await bgRunnerPromise;

    return jsonResponse({
      jobs_scanned: deduped.length,
      live_jobs_count: liveJobsCount,
      cached_db_count: cachedDbCount,
      prefiltered_count: toScore.length,
      remaining_unscored: remainingUnscored,
      matches_saved: matchesAboveMin,
      matches_stored: matchesToUpsert.length,
      best_score: bestScore,
      companies_checked: companies.length,
      ats_live_count: Math.max(0, companies.length - nonAtsSkipped),
      non_ats_skipped: nonAtsSkipped,
      channels_checked: channels.length,
      telegram_linked: tgLink.linked,
      telegram_notified: telegramNotified,
      background_runner_configured: bgRunner.configured,
      background_runner_triggered: bgRunner.triggered,
      background_runner_error: bgRunner.error ?? null,
    });
  } catch (err) {
    return jsonResponse({ error: err instanceof Error ? err.message : String(err) }, 500);
  }
});

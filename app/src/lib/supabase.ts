import { createClient } from "@supabase/supabase-js";

function cleanEnv(value: unknown): string {
  if (typeof value !== "string") return "";
  return value.trim().replace(/^['"]|['"]$/g, "");
}

function isValidHttpUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

const rawUrl = cleanEnv(import.meta.env.VITE_SUPABASE_URL);
const rawAnonKey = cleanEnv(import.meta.env.VITE_SUPABASE_ANON_KEY);
const validUrl = isValidHttpUrl(rawUrl);

export const isSupabaseConfigured = validUrl && Boolean(rawAnonKey);
export const supabaseConfigError: string | null = !rawUrl || !rawAnonKey
  ? "Set VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY in app/.env."
  : !validUrl
    ? `Invalid VITE_SUPABASE_URL ("${rawUrl}"). Must start with https:// or http://.`
    : null;

export const supabase = createClient(
  validUrl ? rawUrl : "https://placeholder.supabase.co",
  rawAnonKey || "placeholder-anon-key"
);

/** Extract the server JSON error or status message from a Supabase Edge Function error response. */
export async function extractEdgeFunctionError(fnErr: unknown, fallback: string): Promise<string> {
  if (!fnErr || typeof fnErr !== "object") return fallback;
  let detail = "message" in fnErr ? String((fnErr as { message?: unknown }).message ?? "") : "";
  try {
    const ctx = (fnErr as { context?: Response }).context;
    if (ctx) {
      if (ctx.status === 546) {
        return "Supabase Edge Function hit Free Tier CPU/memory limit (546). Ensure the latest lightweight scan-user function is deployed.";
      }
      const rawText = await ctx.text();
      try {
        const errJson = JSON.parse(rawText);
        const msg = errJson?.error ?? errJson?.message ?? errJson?.msg;
        if (msg) return String(msg);
      } catch {
        // Non-JSON error body from gateway or runtime
      }
      if (rawText.trim()) return `HTTP ${ctx.status}: ${rawText.trim().slice(0, 220)}`;
      if (ctx.status) return `Edge Function failed with HTTP ${ctx.status}.`;
    }
  } catch {
    // Ignore body read failure
  }
  return detail || fallback;
}

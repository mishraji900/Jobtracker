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

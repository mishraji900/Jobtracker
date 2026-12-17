import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { extractEdgeFunctionError, supabase } from "@/lib/supabase";
import type { SettingsRow, UserRow } from "@/types";

export function SettingsScreen({ userId }: { userId: string }) {
  const [digestTime, setDigestTime] = useState("09:00");
  const [timezone, setTimezone] = useState(Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC");
  const [minScore, setMinScore] = useState(80);
  const [telegramEnabled, setTelegramEnabled] = useState(false);
  const [telegramChatId, setTelegramChatId] = useState("");
  const [botUsername, setBotUsername] = useState(
    String(import.meta.env.VITE_TELEGRAM_BOT_USERNAME ?? "").replace(/^@/, "").trim()
  );
  const [botConfigured, setBotConfigured] = useState<boolean | null>(null);
  const [copiedStartCmd, setCopiedStartCmd] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [checkingBot, setCheckingBot] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      const [settingsRes, userRes, botRes] = await Promise.all([
        supabase.from("settings").select("*").eq("user_id", userId).maybeSingle(),
        supabase.from("users").select("*").eq("id", userId).maybeSingle(),
        supabase.functions.invoke("scan-user", { body: { action: "sync_telegram" } }).catch(() => ({ data: null })),
      ]);
      if (!active) return;
      if (settingsRes.error) setError(settingsRes.error.message);
      else if (settingsRes.data) {
        const s = settingsRes.data as SettingsRow;
        setDigestTime(s.digest_time.slice(0, 5));
        setTimezone(s.timezone);
        setMinScore(s.min_score);
        setTelegramEnabled(s.channels_enabled.includes("telegram"));
      }
      if (userRes.data) {
        const u = userRes.data as UserRow;
        setTelegramChatId(u.telegram_chat_id ?? "");
      }
      const botData = botRes?.data as Record<string, unknown> | null;
      if (botData) {
        if (typeof botData.configured === "boolean") setBotConfigured(botData.configured);
        if (botData.bot_username) setBotUsername(String(botData.bot_username).replace(/^@/, "").trim());
        if (botData.chat_id) setTelegramChatId(String(botData.chat_id));
      }
      setLoading(false);
    }
    load();
    return () => {
      active = false;
    };
  }, [userId]);

  async function handleSave(e: FormEvent) {
    e.preventDefault();
    setSaving(true);
    setError(null);
    setStatus(null);
    const channels_enabled = [...(telegramEnabled ? ["telegram"] : [])];

    try {
      const [sErr, uErr] = await Promise.all([
        supabase
          .from("settings")
          .upsert({
            user_id: userId,
            digest_time: `${digestTime}:00`,
            timezone: timezone.trim() || "UTC",
            channels_enabled,
            min_score: Math.min(100, Math.max(0, Number(minScore))),
          })
          .then((r) => r.error),
        supabase
          .from("users")
          .upsert(
            { id: userId, telegram_chat_id: telegramChatId.trim() || null },
            { onConflict: "id" }
          )
          .then((r) => r.error),
      ]);
      if (sErr) throw sErr;
      if (uErr) throw uErr;
      setStatus("Settings updated.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save settings.");
    } finally {
      setSaving(false);
    }
  }

  async function handleCheckBotConnection() {
    setCheckingBot(true);
    setError(null);
    setStatus(null);
    try {
      const { data, error: fnErr } = await supabase.functions.invoke("scan-user", {
        body: { action: "sync_telegram" },
      });
      if (fnErr) throw new Error(await extractEdgeFunctionError(fnErr, "Bot check failed."));
      if (data?.error) throw new Error(String(data.error));
      if (typeof data?.configured === "boolean") setBotConfigured(data.configured);
      if (data?.bot_username) setBotUsername(String(data.bot_username).replace(/^@/, "").trim());
      if (!data?.configured) {
        setError("TELEGRAM_BOT_TOKEN is not set in Supabase Edge Function Secrets yet.");
      } else if (data?.telegram_error) {
        setError(String(data.telegram_error));
      } else if (data?.chat_id) {
        setTelegramChatId(String(data.chat_id));
        setStatus(`Telegram bot linked (Chat ID: ${String(data.chat_id)}).`);
      } else {
        setError(
          `No /start link found yet. Open @${botUsername || "your bot"} in Telegram (phone or laptop), send "/start ${userId}", then click Check Bot Connection again.`
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to verify Telegram bot connection.");
    } finally {
      setCheckingBot(false);
    }
  }

  async function handleCopyStartCommand() {
    try {
      await navigator.clipboard.writeText(`/start ${userId}`);
      setCopiedStartCmd(true);
      window.setTimeout(() => setCopiedStartCmd(false), 2000);
    } catch {
      setError("Could not copy automatically — please copy the /start command manually.");
    }
  }

  if (loading) return <p className="text-sm text-muted-foreground">Loading settings...</p>;

  return (
    <Card>
      <CardHeader>
        <CardTitle>Digest & Matching Settings</CardTitle>
        <CardDescription>
          Control when your daily digest runs, minimum match score, and delivery channels.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSave} className="space-y-4 max-w-lg">
          <div className="grid gap-4 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor="digest-time">Digest Time</Label>
              <Input
                id="digest-time"
                type="time"
                required
                value={digestTime}
                onChange={(e) => setDigestTime(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="timezone">Timezone (IANA)</Label>
              <Input
                id="timezone"
                required
                value={timezone}
                onChange={(e) => setTimezone(e.target.value)}
                placeholder="Asia/Kolkata"
              />
            </div>
          </div>

          <div className="space-y-2">
            <Label htmlFor="min-score">Minimum Match Score (0–100)</Label>
            <Input
              id="min-score"
              type="number"
              min={0}
              max={100}
              required
              value={minScore}
              onChange={(e) => setMinScore(Number(e.target.value))}
            />
          </div>

          <div className="space-y-2">
            <Label htmlFor="tg-chat-id">Telegram App Alerts (Optional)</Label>
            <div className="flex flex-wrap items-center gap-2 pb-1">
              {botUsername && (
                <>
                  <a
                    href={`tg://resolve?domain=${botUsername}&start=${userId}`}
                    className="inline-flex h-8 items-center rounded-md border bg-secondary px-3 text-xs font-medium hover:bg-secondary/80"
                  >
                    Connect Telegram App (@{botUsername})
                  </a>
                  <a
                    href={`https://web.telegram.org/k/#@${botUsername}`}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex h-8 items-center rounded-md border px-3 text-xs font-medium hover:bg-secondary/60"
                  >
                    Open Telegram Web
                  </a>
                </>
              )}
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handleCheckBotConnection}
                disabled={checkingBot}
              >
                {checkingBot ? "Checking..." : "Check Bot Connection"}
              </Button>
              <Button type="button" size="sm" variant="ghost" onClick={handleCopyStartCommand}>
                {copiedStartCmd ? "Copied /start command!" : "Copy /start command"}
              </Button>
            </div>
            {botConfigured === false ? (
              <p className="text-xs text-destructive">
                Telegram bot is not configured on the backend (set <code>TELEGRAM_BOT_TOKEN</code> in Supabase Edge Function Secrets).
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                Tap <strong>Connect Telegram App</strong> (launches Telegram directly, bypassing blocked <code>t.me</code> links) and press Start — or click{" "}
                <strong>Copy /start command</strong> and send <code>/start {userId}</code> to{" "}
                <code>{botUsername ? `@${botUsername}` : "the bot"}</code> in Telegram Web/phone — then click{" "}
                <strong>Check Bot Connection</strong>.
              </p>
            )}
            <Input
              id="tg-chat-id"
              value={telegramChatId}
              onChange={(e) => setTelegramChatId(e.target.value)}
              placeholder="Or enter numeric Telegram Chat ID (e.g. 123456789)"
            />
          </div>

          <div className="space-y-2 pt-1 text-sm">
            <p className="text-xs text-muted-foreground">
              Optional notifications (leave unchecked to view all valid jobs only on the Valid Jobs page):
            </p>
            <div className="flex flex-wrap gap-6">
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={telegramEnabled}
                  onChange={(e) => setTelegramEnabled(e.target.checked)}
                />
                Telegram Bot Digest
              </label>
            </div>
          </div>

          {error && <p className="text-sm text-destructive">{error}</p>}
          {status && <p className="text-sm text-emerald-700">{status}</p>}
          <Button type="submit" disabled={saving}>
            {saving ? "Saving..." : "Save Settings"}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}

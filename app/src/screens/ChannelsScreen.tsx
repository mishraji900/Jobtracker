import { useEffect, useState, type FormEvent } from "react";
import { Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { supabase } from "@/lib/supabase";
import type { ChannelRow } from "@/types";

export function ChannelsScreen({ userId }: { userId: string }) {
  const [channels, setChannels] = useState<ChannelRow[]>([]);
  const [handle, setHandle] = useState("");
  const [sessionInput, setSessionInput] = useState("");
  const [hasPersonalSession, setHasPersonalSession] = useState(false);
  const [sessionNotice, setSessionNotice] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      const [chRes, sessRes] = await Promise.all([
        supabase.from("channels").select("*").eq("user_id", userId).order("handle"),
        supabase.from("telegram_sessions").select("user_id,updated_at").eq("user_id", userId).maybeSingle(),
      ]);
      if (!active) return;
      if (chRes.error) setError(chRes.error.message);
      else setChannels((chRes.data ?? []) as ChannelRow[]);
      setHasPersonalSession(Boolean(sessRes.data));
      setLoading(false);
    }
    load();
    return () => {
      active = false;
    };
  }, [userId]);

  async function handleAdd(e: FormEvent) {
    e.preventDefault();
    setError(null);
    const cleaned = handle.trim();
    if (!cleaned) return;
    const { data, error: insertErr } = await supabase
      .from("channels")
      .insert({ user_id: userId, type: "telegram", handle: cleaned })
      .select("*")
      .single();
    if (insertErr) {
      setError(insertErr.message);
      return;
    }
    setChannels((prev) => [...prev, data as ChannelRow]);
    setHandle("");
  }

  async function handleDelete(id: string) {
    const { error: err } = await supabase.from("channels").delete().eq("id", id);
    if (err) {
      setError(err.message);
      return;
    }
    setChannels((prev) => prev.filter((c) => c.id !== id));
  }

  async function handleSaveSession(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setSessionNotice(null);
    const trimmed = sessionInput.trim();
    if (!trimmed) return;
    const { error: saveErr } = await supabase
      .from("telegram_sessions")
      .upsert({ user_id: userId, session_string: trimmed });
    if (saveErr) {
      setError(saveErr.message);
      return;
    }
    setHasPersonalSession(true);
    setSessionInput("");
    setSessionNotice("Personal Telegram session saved.");
  }

  async function handleDisconnectSession() {
    setError(null);
    setSessionNotice(null);
    const { error: delErr } = await supabase.from("telegram_sessions").delete().eq("user_id", userId);
    if (delErr) {
      setError(delErr.message);
      return;
    }
    setHasPersonalSession(false);
    setSessionNotice("Disconnected personal Telegram session (public channels use default scanner).");
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>Telegram Channels</CardTitle>
          <CardDescription>
            Add public handles (<code>@pythonjobs</code>, <code>https://t.me/channel</code>) or
            private channel IDs (<code>-100...</code>) to scan.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleAdd} className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="flex-1 space-y-1">
              <Label htmlFor="channel-handle">Channel Handle or ID</Label>
              <Input
                id="channel-handle"
                required
                value={handle}
                onChange={(e) => setHandle(e.target.value)}
                placeholder="@pythonjobs"
              />
            </div>
            <Button type="submit">Add Channel</Button>
          </form>
          {error && <p className="mt-3 text-sm text-destructive">{error}</p>}

          <div className="mt-6 divide-y">
            {loading ? (
              <p className="text-sm text-muted-foreground">Loading channels...</p>
            ) : channels.length === 0 ? (
              <p className="text-sm text-muted-foreground">No Telegram channels configured.</p>
            ) : (
              channels.map((ch) => (
                <div key={ch.id} className="flex items-center justify-between py-2.5">
                  <div className="flex items-center gap-2">
                    <Badge variant="secondary">{ch.type}</Badge>
                    <span className="font-medium">{ch.handle}</span>
                  </div>
                  <Button variant="ghost" size="sm" onClick={() => handleDelete(ch.id)} aria-label="Remove channel">
                    <Trash2 className="h-4 w-4 text-destructive" />
                  </Button>
                </div>
              ))
            )}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle>Personal Telegram Account (Optional)</CardTitle>
              <CardDescription>
                Public <code>@channels</code> work automatically. Connect your own Telethon{" "}
                <code>StringSession</code> only if you want to scan private channels you joined.
              </CardDescription>
            </div>
            <Badge variant={hasPersonalSession ? "success" : "secondary"}>
              {hasPersonalSession ? "Connected" : "Using Shared Scanner"}
            </Badge>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          <form onSubmit={handleSaveSession} className="flex flex-col gap-3 sm:flex-row sm:items-end">
            <div className="flex-1 space-y-1">
              <Label htmlFor="tg-session">Telethon StringSession</Label>
              <Input
                id="tg-session"
                type="password"
                value={sessionInput}
                onChange={(e) => setSessionInput(e.target.value)}
                placeholder="Paste your Telethon StringSession"
              />
            </div>
            <Button type="submit">Save Session</Button>
            {hasPersonalSession && (
              <Button type="button" variant="outline" onClick={handleDisconnectSession}>
                Disconnect
              </Button>
            )}
          </form>
          {sessionNotice && <p className="text-xs text-emerald-700">{sessionNotice}</p>}
        </CardContent>
      </Card>
    </div>
  );
}

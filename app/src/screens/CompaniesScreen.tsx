import { useEffect, useState, type FormEvent } from "react";
import { Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { supabase } from "@/lib/supabase";
import type { CompanyRow } from "@/types";

const MAX_COMPANIES = 50;

export function CompaniesScreen({ userId }: { userId: string }) {
  const [companies, setCompanies] = useState<CompanyRow[]>([]);
  const [name, setName] = useState("");
  const [careersUrl, setCareersUrl] = useState("");
  const [mode, setMode] = useState<"apply" | "monitor">("apply");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      const { data, error: fetchErr } = await supabase
        .from("companies")
        .select("*")
        .eq("user_id", userId)
        .order("name");
      if (!active) return;
      if (fetchErr) setError(fetchErr.message);
      else setCompanies((data ?? []) as CompanyRow[]);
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
    if (companies.length >= MAX_COMPANIES) {
      setError(`Cap of ${MAX_COMPANIES} companies reached.`);
      return;
    }
    const { data, error: insertErr } = await supabase
      .from("companies")
      .insert({
        user_id: userId,
        name: name.trim(),
        careers_url: careersUrl.trim(),
        mode,
      })
      .select("*")
      .single();
    if (insertErr) {
      setError(insertErr.message);
      return;
    }
    setCompanies((prev) => [...prev, data as CompanyRow]);
    setName("");
    setCareersUrl("");
  }

  async function toggleMode(company: CompanyRow) {
    const nextMode = company.mode === "apply" ? "monitor" : "apply";
    const { data, error: err } = await supabase
      .from("companies")
      .update({ mode: nextMode })
      .eq("id", company.id)
      .select("*")
      .single();
    if (err) {
      setError(err.message);
      return;
    }
    setCompanies((prev) => prev.map((c) => (c.id === company.id ? (data as CompanyRow) : c)));
  }

  async function handleDelete(id: string) {
    const { error: err } = await supabase.from("companies").delete().eq("id", id);
    if (err) {
      setError(err.message);
      return;
    }
    setCompanies((prev) => prev.filter((c) => c.id !== id));
  }

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>
            Companies ({companies.length}/{MAX_COMPANIES})
          </CardTitle>
          <CardDescription>
            Add career site URLs (Greenhouse, Lever, Ashby, Workable, or custom URLs).
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleAdd} className="grid gap-3 sm:grid-cols-4">
            <div className="space-y-1">
              <Label htmlFor="comp-name">Company</Label>
              <Input
                id="comp-name"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Stripe"
              />
            </div>
            <div className="space-y-1 sm:col-span-2">
              <Label htmlFor="comp-url">Careers URL</Label>
              <Input
                id="comp-url"
                type="url"
                required
                value={careersUrl}
                onChange={(e) => setCareersUrl(e.target.value)}
                placeholder="https://boards.greenhouse.io/stripe"
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="comp-mode">Mode</Label>
              <select
                id="comp-mode"
                value={mode}
                onChange={(e) => setMode(e.target.value as "apply" | "monitor")}
                className="flex h-9 w-full rounded-md border border-input bg-background px-3 text-sm"
              >
                <option value="apply">apply</option>
                <option value="monitor">monitor</option>
              </select>
            </div>
            <div className="sm:col-span-4">
              <Button type="submit" disabled={companies.length >= MAX_COMPANIES}>
                Add Company
              </Button>
            </div>
          </form>
          {error && <p className="mt-3 text-sm text-destructive">{error}</p>}
        </CardContent>
      </Card>

      <Card>
        <CardContent className="pt-6">
          {loading ? (
            <p className="text-sm text-muted-foreground">Loading companies...</p>
          ) : companies.length === 0 ? (
            <p className="text-sm text-muted-foreground">No companies added yet.</p>
          ) : (
            <div className="divide-y">
              {companies.map((c) => (
                <div key={c.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
                  <div>
                    <p className="font-medium">{c.name}</p>
                    <a
                      href={c.careers_url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-xs text-muted-foreground underline"
                    >
                      {c.careers_url}
                    </a>
                  </div>
                  <div className="flex items-center gap-2">
                    <Button variant="outline" size="sm" onClick={() => toggleMode(c)}>
                      <Badge variant={c.mode === "apply" ? "success" : "secondary"}>{c.mode}</Badge>
                    </Button>
                    <Button variant="ghost" size="sm" onClick={() => handleDelete(c.id)} aria-label="Remove company">
                      <Trash2 className="h-4 w-4 text-destructive" />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

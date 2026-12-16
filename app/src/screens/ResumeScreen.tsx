import JSZip from "jszip";
import { useEffect, useState, type ChangeEvent, type FormEvent } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { extractEdgeFunctionError, supabase } from "@/lib/supabase";
import type { ResumeRow } from "@/types";

async function extractDocxText(file: File): Promise<string> {
  const zip = await JSZip.loadAsync(await file.arrayBuffer());
  const docFile = zip.file("word/document.xml");
  if (!docFile) throw new Error("Invalid .docx file (missing word/document.xml).");
  const xml = await docFile.async("string");
  const doc = new DOMParser().parseFromString(xml, "application/xml");
  const paragraphs = Array.from(doc.getElementsByTagName("w:p"));
  return paragraphs
    .map((p) =>
      Array.from(p.getElementsByTagName("w:t"))
        .map((t) => t.textContent ?? "")
        .join("")
        .trim()
    )
    .filter(Boolean)
    .join("\n");
}

export function ResumeScreen({ userId }: { userId: string }) {
  const [resume, setResume] = useState<ResumeRow | null>(null);
  const [rawText, setRawText] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    async function load() {
      const { data, error: fetchErr } = await supabase
        .from("resumes")
        .select("*")
        .eq("user_id", userId)
        .order("updated_at", { ascending: false })
        .limit(1)
        .maybeSingle();
      if (!active) return;
      if (fetchErr) {
        setError(fetchErr.message);
      } else if (data) {
        const row = data as ResumeRow;
        setResume(row);
        setRawText(row.raw_text);
      }
      setLoading(false);
    }
    load();
    return () => {
      active = false;
    };
  }, [userId]);

  async function handleFileSelect(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    setError(null);
    setStatus(null);
    const lower = file.name.toLowerCase();
    try {
      if (lower.endsWith(".docx")) {
        setRawText(await extractDocxText(file));
        setStatus(`Extracted text from ${file.name}. Click Save Resume to store.`);
      } else if (lower.endsWith(".txt") || lower.endsWith(".md")) {
        setRawText(await file.text());
        setStatus(`Loaded ${file.name}. Click Save Resume to store.`);
      } else if (lower.endsWith(".pdf")) {
        setError(
          "PDF text extraction runs in the Python worker (`python -m workers.resume --file ...`), or paste your PDF text below."
        );
      } else {
        setError("Unsupported file type. Use .docx, .txt, .md, or paste text.");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to read file.");
    }
  }

  async function handleSave(e: FormEvent) {
    e.preventDefault();
    const trimmed = rawText.trim();
    if (!trimmed) {
      setError("Resume text cannot be empty.");
      return;
    }
    setSaving(true);
    setError(null);
    setStatus(null);

    try {
      let savedRow: ResumeRow;
      if (resume) {
        const changed = trimmed !== resume.raw_text.trim();
        const { data, error: updateErr } = await supabase
          .from("resumes")
          .update({
            raw_text: trimmed,
            profile_json: changed ? null : resume.profile_json,
          })
          .eq("id", resume.id)
          .select("*")
          .single();
        if (updateErr) throw updateErr;
        savedRow = data as ResumeRow;
        setResume(savedRow);
      } else {
        const { data, error: insertErr } = await supabase
          .from("resumes")
          .insert({ user_id: userId, raw_text: trimmed })
          .select("*")
          .single();
        if (insertErr) throw insertErr;
        savedRow = data as ResumeRow;
        setResume(savedRow);
      }

      setStatus("Saved. Parsing profile with Gemini...");
      const { data: fnData, error: fnErr } = await supabase.functions.invoke("scan-user", {
        body: { action: "parse_resume" },
      });
      if (fnErr) {
        const detail = await extractEdgeFunctionError(fnErr, "Resume parsing failed.");
        setStatus("Saved resume text.");
        setError(`Saved, but Gemini resume parsing failed: ${detail}`);
      } else if (fnData?.error) {
        setStatus("Saved resume text.");
        setError(`Saved, but Gemini resume parsing failed: ${String(fnData.error)}`);
      } else if (fnData?.profile) {
        setResume({ ...savedRow, profile_json: fnData.profile });
        setStatus("Saved and parsed your Gemini profile.");
      } else {
        setStatus(
          "Saved. Your profile will parse on the next scheduled scan (deploy Edge Function 'scan-user' for instant parsing)."
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save resume.");
    } finally {
      setSaving(false);
    }
  }

  if (loading) return <p className="text-sm text-muted-foreground">Loading resume...</p>;

  const profile = resume?.profile_json;

  return (
    <div className="space-y-6">
      <Card>
        <CardHeader>
          <CardTitle>Upload Resume</CardTitle>
          <CardDescription>
            Upload a .docx/.txt file or paste your resume text. Stored securely under your user RLS policy.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSave} className="space-y-4">
            <div className="space-y-2">
              <Label htmlFor="resume-file">Import from file (.docx, .txt, .md)</Label>
              <Input id="resume-file" type="file" accept=".docx,.txt,.md,.pdf" onChange={handleFileSelect} />
            </div>
            <div className="space-y-2">
              <Label htmlFor="resume-text">Resume Text</Label>
              <Textarea
                id="resume-text"
                rows={10}
                value={rawText}
                onChange={(e) => setRawText(e.target.value)}
                placeholder="Paste your resume content here..."
              />
            </div>
            {error && <p className="text-sm text-destructive">{error}</p>}
            {status && <p className="text-sm text-emerald-700">{status}</p>}
            <Button type="submit" disabled={saving}>
              {saving ? "Saving..." : "Save Resume"}
            </Button>
          </form>
        </CardContent>
      </Card>

      {profile && (
        <Card>
          <CardHeader>
            <CardTitle>Parsed Profile</CardTitle>
            <CardDescription>
              Seniority: <strong>{profile.seniority}</strong> &middot; Experience:{" "}
              <strong>{profile.years} yrs</strong>
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 text-sm">
            <div>
              <p className="mb-1.5 font-medium">Skills</p>
              <div className="flex flex-wrap gap-1.5">
                {profile.skills.map((skill) => (
                  <Badge key={skill} variant="secondary">
                    {skill}
                  </Badge>
                ))}
              </div>
            </div>
            <div>
              <p className="mb-1.5 font-medium">Target Level-Up Roles</p>
              <div className="flex flex-wrap gap-1.5">
                {profile.target_titles_one_level_above.map((title) => (
                  <Badge key={title} variant="warning">
                    {title}
                  </Badge>
                ))}
              </div>
            </div>
          </CardContent>
        </Card>
      )}
    </div>
  );
}

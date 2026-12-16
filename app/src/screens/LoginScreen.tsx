import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { isSupabaseConfigured, supabase, supabaseConfigError } from "@/lib/supabase";

export function LoginScreen() {
  const allowSignUp = import.meta.env.VITE_ALLOW_SIGNUP !== "false";
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [isSignUp, setIsSignUp] = useState(false);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError(null);
    setMessage(null);

    const normalizedEmail = email.trim().toLowerCase();
    const redirectTo = new URL(import.meta.env.BASE_URL || "/", window.location.origin).toString();

    try {
      if (isSignUp) {
        const { data, error: signUpErr } = await supabase.auth.signUp({
          email: normalizedEmail,
          password,
          options: { emailRedirectTo: redirectTo },
        });
        if (signUpErr) throw signUpErr;
        // Supabase returns empty identities[] when email already exists (with confirmation enabled).
        if (data.user && Array.isArray(data.user.identities) && data.user.identities.length === 0) {
          throw new Error("This email is already registered. Please sign in instead.");
        }
        setMessage("Check your inbox to confirm your account, or sign in if confirmation is disabled.");
      } else {
        const { error: signInErr } = await supabase.auth.signInWithPassword({
          email: normalizedEmail,
          password,
        });
        if (signInErr) throw signInErr;
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setLoading(false);
    }
  }

  async function handleMagicLink() {
    const normalizedEmail = email.trim().toLowerCase();
    if (!normalizedEmail) {
      setError("Enter your email first.");
      return;
    }
    setLoading(true);
    setError(null);
    setMessage(null);
    const redirectTo = new URL(import.meta.env.BASE_URL || "/", window.location.origin).toString();
    try {
      const { error: otpErr } = await supabase.auth.signInWithOtp({
        email: normalizedEmail,
        options: { emailRedirectTo: redirectTo, shouldCreateUser: false },
      });
      if (otpErr) throw otpErr;
      setMessage("Magic link sent. Check your email.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to send magic link.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="mx-auto mt-12 max-w-md px-4">
      <Card>
        <CardHeader>
          <CardTitle>{isSignUp ? "Create Job Monitor account" : "Sign in to Job Monitor"}</CardTitle>
          <CardDescription>
            Zero-cost job matching powered by Supabase RLS and Gemini.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {!isSupabaseConfigured && (
            <div className="mb-4 rounded-md border border-amber-300 bg-amber-50 p-3 text-xs text-amber-900">
              {supabaseConfigError ?? (
                <>
                  Set <code>VITE_SUPABASE_URL</code> and <code>VITE_SUPABASE_ANON_KEY</code> in{" "}
                  <code>app/.env</code> to connect to your Supabase project.
                </>
              )}
            </div>
          )}
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-2">
              <Label htmlFor="email">Email</Label>
              <Input
                id="email"
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="password">Password</Label>
              <Input
                id="password"
                type="password"
                required
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Minimum 6 characters"
              />
            </div>
            {error && <p className="text-sm text-destructive">{error}</p>}
            {message && <p className="text-sm text-emerald-700">{message}</p>}
            <Button type="submit" className="w-full" disabled={loading}>
              {loading ? "Working..." : isSignUp ? "Sign up" : "Sign in"}
            </Button>
          </form>

          <div className="mt-3 flex flex-col gap-2">
            <Button type="button" variant="outline" onClick={handleMagicLink} disabled={loading}>
              Send magic link instead
            </Button>
            {allowSignUp && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={() => {
                  setIsSignUp((prev) => !prev);
                  setError(null);
                  setMessage(null);
                }}
              >
                {isSignUp ? "Already have an account? Sign in" : "Need an account? Sign up"}
              </Button>
            )}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

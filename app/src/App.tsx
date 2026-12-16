import { useEffect, useState } from "react";
import type { Session } from "@supabase/supabase-js";
import { LogOut } from "lucide-react";
import { InstallPwaButton } from "@/components/InstallPwaButton";
import { Button } from "@/components/ui/button";
import { supabase } from "@/lib/supabase";
import { ChannelsScreen } from "@/screens/ChannelsScreen";
import { CompaniesScreen } from "@/screens/CompaniesScreen";
import { LoginScreen } from "@/screens/LoginScreen";
import { MatchesScreen } from "@/screens/MatchesScreen";
import { ResumeScreen } from "@/screens/ResumeScreen";
import { SettingsScreen } from "@/screens/SettingsScreen";

type Screen = "matches" | "resume" | "companies" | "channels" | "settings";

const NAV_ITEMS: { id: Screen; label: string }[] = [
  { id: "matches", label: "Valid Jobs" },
  { id: "resume", label: "Resume" },
  { id: "companies", label: "Companies" },
  { id: "channels", label: "Channels" },
  { id: "settings", label: "Settings" },
];

export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [loading, setLoading] = useState(true);
  const [screen, setScreen] = useState<Screen>("matches");

  useEffect(() => {
    supabase.auth.getSession().then(({ data }) => {
      setSession(data.session);
      setLoading(false);
    });
    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((_event, nextSession) => {
      setSession(nextSession);
    });
    return () => subscription.unsubscribe();
  }, []);

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center text-sm text-muted-foreground">
        Loading Job Monitor...
      </div>
    );
  }

  if (!session) {
    return <LoginScreen />;
  }

  return (
    <div className="min-h-screen bg-slate-50/50">
      <header className="border-b bg-background">
        <div className="mx-auto flex max-w-5xl flex-wrap items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-4">
            <span className="font-semibold tracking-tight">Job Monitor</span>
            <nav className="flex flex-wrap gap-1">
              {NAV_ITEMS.map((item) => (
                <Button
                  key={item.id}
                  size="sm"
                  variant={screen === item.id ? "default" : "ghost"}
                  onClick={() => setScreen(item.id)}
                >
                  {item.label}
                </Button>
              ))}
            </nav>
          </div>
          <div className="flex items-center gap-2">
            <InstallPwaButton />
            <Button variant="outline" size="sm" onClick={() => supabase.auth.signOut()}>
              <LogOut className="h-3.5 w-3.5" /> Sign out
            </Button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-4 py-6">
        {screen === "matches" && <MatchesScreen userId={session.user.id} />}
        {screen === "resume" && <ResumeScreen userId={session.user.id} />}
        {screen === "companies" && <CompaniesScreen userId={session.user.id} />}
        {screen === "channels" && <ChannelsScreen userId={session.user.id} />}
        {screen === "settings" && <SettingsScreen userId={session.user.id} />}
      </main>
    </div>
  );
}

export default App;

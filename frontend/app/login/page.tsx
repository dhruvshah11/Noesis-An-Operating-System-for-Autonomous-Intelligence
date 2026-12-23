"use client";

import { ScrollText } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useState } from "react";

import { Spinner, TextInput } from "@/components/common";
import { errorMessage } from "@/lib/api/http";
import { useAuth } from "@/lib/auth";
import { NOESIS_BRAND } from "@/lib/brand";

function LoginForm(): JSX.Element {
  const { phase, status, login, register } = useAuth();
  const router = useRouter();
  const params = useSearchParams();
  const next = params.get("next") ?? "/";
  const firstRun = Boolean(status && status.registration_open && !status.has_users);
  const [mode, setMode] = useState<"signin" | "register">("signin");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [fullName, setFullName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (firstRun) setMode("register");
  }, [firstRun]);

  useEffect(() => {
    if (phase === "authenticated") router.replace(next.startsWith("/") ? next : "/");
  }, [phase, next, router]);

  const onSubmit = async (e: FormEvent): Promise<void> => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (mode === "register") await register(email.trim(), password, fullName.trim() || undefined);
      else await login(email.trim(), password);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  if (phase === "loading") return <Spinner label="Connecting to Noesis…" />;
  if (phase === "offline")
    return <p className="text-sm text-rose-600 dark:text-rose-300">The Noesis API is not reachable. Start the backend and reload this page.</p>;

  const canRegister = status?.registration_open ?? false;
  return (
    <form onSubmit={(e) => void onSubmit(e)} className="w-full space-y-4" aria-label={mode === "register" ? "Create account" : "Sign in"}>
      <div>
        <h1 className="text-xl font-semibold text-ink-900 dark:text-ink-50">
          {firstRun ? "Set up Noesis" : mode === "register" ? "Create an account" : "Sign in"}
        </h1>
        <p className="mt-1 text-sm text-ink-500 dark:text-ink-400">
          {firstRun
            ? "No accounts exist yet. The account you create now becomes the administrator."
            : mode === "register"
              ? "Registration is open on this instance."
              : "Use the account your administrator gave you."}
        </p>
      </div>
      {mode === "register" ? (
        <label className="block space-y-1 text-sm">
          <span className="font-medium">Name (optional)</span>
          <TextInput value={fullName} onChange={(e) => setFullName(e.target.value)} autoComplete="name" />
        </label>
      ) : null}
      <label className="block space-y-1 text-sm">
        <span className="font-medium">Email</span>
        <TextInput type="email" required value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" />
      </label>
      <label className="block space-y-1 text-sm">
        <span className="font-medium">Password</span>
        <TextInput
          type="password"
          required
          minLength={mode === "register" ? 10 : 8}
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          autoComplete={mode === "register" ? "new-password" : "current-password"}
        />
        {mode === "register" ? (
          <span className="block text-xs text-ink-500 dark:text-ink-400">At least 10 characters with upper- and lower-case letters, a digit and a symbol.</span>
        ) : null}
      </label>
      {error ? (
        <p role="alert" className="rounded-xl bg-rose-50 px-3 py-2 text-sm text-rose-700 dark:bg-rose-950/40 dark:text-rose-200">
          {error}
        </p>
      ) : null}
      <button type="submit" className="btn-primary w-full" disabled={busy}>
        {busy ? "Please wait…" : mode === "register" ? (firstRun ? "Create admin account" : "Create account") : "Sign in"}
      </button>
      {!firstRun && canRegister ? (
        <button type="button" className="btn-ghost w-full text-xs" onClick={() => setMode(mode === "signin" ? "register" : "signin")}>
          {mode === "signin" ? "Need an account? Register" : "Have an account? Sign in"}
        </button>
      ) : null}
    </form>
  );
}

export default function LoginPage(): JSX.Element {
  return (
    <div className="grid min-h-screen place-items-center bg-ink-50 px-4 dark:bg-ink-950">
      <div className="w-full max-w-sm">
        <div className="mb-6 flex items-center gap-3">
          <div className="grid h-10 w-10 place-items-center rounded-xl bg-gradient-to-br from-brand-500 to-brand-700 text-white shadow-card">
            <ScrollText className="h-5 w-5" aria-hidden />
          </div>
          <div>
            <p className="text-sm font-semibold">{NOESIS_BRAND.product}</p>
            <p className="text-xs text-ink-500 dark:text-ink-400">Autonomous agent OS</p>
          </div>
        </div>
        <div className="card p-6">
          <Suspense fallback={<Spinner />}>
            <LoginForm />
          </Suspense>
        </div>
        <p className="mt-4 text-center text-xs text-ink-500 dark:text-ink-400">Created by Dhruv Shah</p>
      </div>
    </div>
  );
}

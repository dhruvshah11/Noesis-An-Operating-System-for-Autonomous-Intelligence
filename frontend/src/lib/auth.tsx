"use client";

import { useRouter } from "next/navigation";
import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useState } from "react";

import { api } from "@/lib/api/client";
import { clearTokens, getAccessToken, setTokens } from "@/lib/api/http";
import type { AuthStatus, Me } from "@/lib/api/types";

type Phase = "loading" | "anonymous" | "authenticated" | "offline";

interface AuthContextValue {
  readonly phase: Phase;
  readonly user: Me | null;
  readonly status: AuthStatus | null;
  readonly login: (email: string, password: string) => Promise<void>;
  readonly register: (email: string, password: string, fullName?: string) => Promise<void>;
  readonly logout: () => void;
  readonly reload: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { readonly children: ReactNode }): JSX.Element {
  const [phase, setPhase] = useState<Phase>("loading");
  const [user, setUser] = useState<Me | null>(null);
  const [status, setStatus] = useState<AuthStatus | null>(null);

  const reload = useCallback(async () => {
    let st: AuthStatus | null = null;
    try {
      st = await api.authStatus();
      setStatus(st);
    } catch {
      setPhase("offline");
      return;
    }
    if (st.auth_mode === "required" && !getAccessToken()) {
      setUser(null);
      setPhase("anonymous");
      return;
    }
    try {
      setUser(await api.me());
      setPhase("authenticated");
    } catch {
      clearTokens();
      setUser(null);
      setPhase("anonymous");
    }
  }, []);

  useEffect(() => {
    void reload();
  }, [reload]);

  const login = useCallback(
    async (email: string, password: string) => {
      const tokens = await api.login(email, password);
      setTokens(tokens.access_token, tokens.refresh_token);
      await reload();
    },
    [reload],
  );

  const register = useCallback(
    async (email: string, password: string, fullName?: string) => {
      const tokens = await api.register(email, password, fullName);
      setTokens(tokens.access_token, tokens.refresh_token);
      await reload();
    },
    [reload],
  );

  const logout = useCallback(() => {
    clearTokens();
    setUser(null);
    setPhase("anonymous");
    if (typeof window !== "undefined") window.location.href = "/login";
  }, []);

  const value = useMemo<AuthContextValue>(() => ({ phase, user, status, login, register, logout, reload }), [phase, user, status, login, register, logout, reload]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    // Components rendered outside the provider (unit tests) see a signed-out session.
    return {
      phase: "anonymous",
      user: null,
      status: null,
      login: () => Promise.resolve(),
      register: () => Promise.resolve(),
      logout: () => undefined,
      reload: () => Promise.resolve(),
    };
  }
  return ctx;
}

/** Redirects to /login when the session is anonymous; renders children once signed in. */
export function useRequireAuth(): AuthContextValue {
  const auth = useAuth();
  const router = useRouter();
  useEffect(() => {
    if (auth.phase === "anonymous") {
      const next = typeof window !== "undefined" ? encodeURIComponent(window.location.pathname + window.location.search) : "";
      router.replace(`/login${next ? `?next=${next}` : ""}`);
    }
  }, [auth.phase, router]);
  return auth;
}

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { api, getToken, setToken, setTokenSource, setUnauthorizedHandler } from "./api/client";
import type { DemoUser, Me } from "./api/types";
import { config } from "./config";
import type { EntraSession } from "./entra";

interface Session {
  mode: "dev" | "entra";
  /** Identifies the signed-in session (a token in dev mode, the account in Entra mode); null when signed out. */
  token: string | null;
  /** False while Entra sign-in is still completing a redirect. */
  ready: boolean;
  me: Me | undefined;
  loading: boolean;
  error: string | null;
  /** Dev mode signs in as the chosen demo identity; Entra mode redirects to Microsoft sign-in. */
  login: (user?: DemoUser) => Promise<void>;
  logout: () => void;
  /** UI gating only: the API enforces every permission and scope itself. */
  can: (permission: string) => boolean;
}

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const entraMode = config.authMode === "entra";
  const [token, setTokenState] = useState<string | null>(() => (entraMode ? null : getToken()));
  const [ready, setReady] = useState(!entraMode);
  const [error, setError] = useState<string | null>(null);
  const entra = useRef<EntraSession | null>(null);
  const queryClient = useQueryClient();

  useEffect(() => {
    if (!config.entra) return;
    let cancelled = false;
    import("./entra")
      .then(({ startEntra }) => startEntra(config.entra!))
      .then((session) => {
        if (cancelled) return;
        entra.current = session;
        setTokenSource(session.accessToken);
        setTokenState(session.account ? session.account.homeAccountId : null);
      })
      .catch((e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => !cancelled && setReady(true));
    return () => {
      cancelled = true;
    };
  }, []);

  const logout = useCallback(() => {
    queryClient.clear();
    setTokenState(null);
    if (entra.current) {
      setTokenSource(null);
      void entra.current.logout();
    } else {
      setToken(null);
    }
  }, [queryClient]);

  useEffect(() => setUnauthorizedHandler(logout), [logout]);

  const meQuery = useQuery({
    queryKey: ["me", token],
    queryFn: () => api<Me>("/me"),
    enabled: !!token,
    staleTime: 5 * 60_000,
  });

  const login = useCallback(
    async (user?: DemoUser) => {
      if (entra.current) return entra.current.login();
      if (!user) throw new Error("Choose a demo identity");
      const res = await api<{ access_token: string }>("/dev-auth/token", {
        method: "POST",
        body: { oid: user.oid, email: user.email, name: user.name },
      });
      queryClient.clear();
      setToken(res.access_token);
      setTokenState(res.access_token);
    },
    [queryClient],
  );

  const value = useMemo<Session>(() => {
    const perms = new Set(meQuery.data?.permissions ?? []);
    return {
      mode: config.authMode,
      token,
      ready,
      me: meQuery.data,
      loading: !!token && meQuery.isLoading,
      error,
      login,
      logout,
      can: (p) => perms.has(p),
    };
  }, [token, ready, meQuery.data, meQuery.isLoading, error, login, logout]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSession outside SessionProvider");
  return ctx;
}

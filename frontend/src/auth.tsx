import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  getBreakGlass,
  getToken,
  setBreakGlass,
  setBreakGlassClosedHandler,
  setToken,
  setTokenSource,
  setUnauthorizedHandler,
} from "./api/client";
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
  /** The break-glass session a platform admin is acting under (read-only, in another organization), or null. */
  breakGlass: string | null;
  enterBreakGlass: (sessionId: string) => void;
  exitBreakGlass: () => void;
}

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const entraMode = config.authMode === "entra";
  const [token, setTokenState] = useState<string | null>(() => (entraMode ? null : getToken()));
  const [ready, setReady] = useState(!entraMode);
  const [error, setError] = useState<string | null>(null);
  const entra = useRef<EntraSession | null>(null);
  const queryClient = useQueryClient();
  const [breakGlass, setGlassState] = useState<string | null>(() => getBreakGlass());

  const switchGlass = useCallback(
    (sessionId: string | null) => {
      setBreakGlass(sessionId);
      queryClient.clear(); // nothing cached in one organization may show in the other
      setGlassState(sessionId);
    },
    [queryClient],
  );
  const enterBreakGlass = useCallback((sessionId: string) => switchGlass(sessionId), [switchGlass]);
  const exitBreakGlass = useCallback(() => switchGlass(null), [switchGlass]);
  useEffect(() => {
    setBreakGlassClosedHandler(exitBreakGlass);
    return () => setBreakGlassClosedHandler(null);
  }, [exitBreakGlass]);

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
    setBreakGlass(null);
    setGlassState(null);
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
    queryKey: ["me", token, breakGlass],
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
      breakGlass,
      enterBreakGlass,
      exitBreakGlass,
    };
  }, [token, ready, meQuery.data, meQuery.isLoading, error, login, logout, breakGlass, enterBreakGlass, exitBreakGlass]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSession outside SessionProvider");
  return ctx;
}

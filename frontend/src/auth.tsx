import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { api, getToken, setToken, setUnauthorizedHandler } from "./api/client";
import type { DemoUser, Me } from "./api/types";

interface Session {
  token: string | null;
  me: Me | undefined;
  loading: boolean;
  login: (user: DemoUser) => Promise<void>;
  logout: () => void;
  /** UI gating only: the API enforces every permission and scope itself. */
  can: (permission: string) => boolean;
}

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [token, setTokenState] = useState<string | null>(() => getToken());
  const queryClient = useQueryClient();

  const logout = useCallback(() => {
    setToken(null);
    setTokenState(null);
    queryClient.clear();
  }, [queryClient]);

  useEffect(() => setUnauthorizedHandler(logout), [logout]);

  const meQuery = useQuery({
    queryKey: ["me", token],
    queryFn: () => api<Me>("/me"),
    enabled: !!token,
    staleTime: 5 * 60_000,
  });

  const login = useCallback(
    async (user: DemoUser) => {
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
      token,
      me: meQuery.data,
      loading: !!token && meQuery.isLoading,
      login,
      logout,
      can: (p) => perms.has(p),
    };
  }, [token, meQuery.data, meQuery.isLoading, login, logout]);

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): Session {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSession outside SessionProvider");
  return ctx;
}

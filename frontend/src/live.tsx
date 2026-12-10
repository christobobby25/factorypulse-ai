import { useQueryClient } from "@tanstack/react-query";
import { createContext, type ReactNode, useContext, useEffect, useRef, useState } from "react";
import { currentToken } from "./api/client";
import type { MachineState } from "./api/types";
import { SseParser } from "./sse";

export type LiveStatus = "connecting" | "live" | "reconnecting" | "offline";

interface Live {
  status: LiveStatus;
  /** Latest machine state pushed over the stream, keyed by machine id. */
  machines: Map<string, MachineState>;
  version: number;
}

const LiveContext = createContext<Live>({ status: "offline", machines: new Map(), version: 0 });

// Topic → the React Query keys it invalidates.
const INVALIDATES: Record<string, string[][]> = {
  incidents: [["incidents"], ["incident"]],
  approvals: [["approvals"], ["approval"], ["approval-count"]],
  agent_runs: [["agent-runs"], ["agent-run"], ["agent-steps"]],
  work_orders: [["work-orders"], ["work-order"]],
};

/** One SSE connection per session (fetch streaming, so the token stays in the Authorization header). */
export function LiveProvider({ token, children }: { token: string | null; children: ReactNode }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<LiveStatus>("offline");
  const [version, setVersion] = useState(0);
  const machines = useRef(new Map<string, MachineState>());

  useEffect(() => {
    if (!token) return;
    const abort = new AbortController();
    let attempt = 0;

    async function connect(): Promise<void> {
      while (!abort.signal.aborted) {
        setStatus(attempt === 0 ? "connecting" : "reconnecting");
        try {
          const resp = await fetch("/api/v1/stream", {
            headers: { Authorization: `Bearer ${(await currentToken()) ?? ""}`, Accept: "text/event-stream" },
            signal: abort.signal,
          });
          if (resp.status === 401 || resp.status === 403) {
            setStatus("offline");
            return;
          }
          if (!resp.ok || !resp.body) throw new Error(`stream ${resp.status}`);
          const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
          const parser = new SseParser();
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            for (const ev of parser.push(value)) {
              if (ev.event === "ready") {
                attempt = 0;
                setStatus("live");
              } else if (ev.event === "reauth") {
                break;
              } else if (ev.event === "machine_state") {
                for (const s of JSON.parse(ev.data) as MachineState[]) machines.current.set(s.machine_id, s);
                setVersion((v) => v + 1);
              } else {
                for (const key of INVALIDATES[ev.event] ?? []) void queryClient.invalidateQueries({ queryKey: key });
              }
            }
          }
        } catch {
          if (abort.signal.aborted) return;
        }
        attempt += 1;
        setStatus("reconnecting");
        await new Promise((r) => setTimeout(r, Math.min(15_000, 1000 * 2 ** Math.min(attempt, 4))));
      }
    }

    void connect();
    return () => {
      abort.abort();
      machines.current = new Map();
      setStatus("offline");
    };
  }, [token, queryClient]);

  return <LiveContext.Provider value={{ status, machines: machines.current, version }}>{children}</LiveContext.Provider>;
}

export function useLive(): Live {
  return useContext(LiveContext);
}

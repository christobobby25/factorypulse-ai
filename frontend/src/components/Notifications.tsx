import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { Notification, NotificationPage } from "../api/types";
import { formatAgo } from "./ui";

const KEY = ["notifications"];
const SEVERITY_TONE: Record<string, string> = { CRITICAL: "critical", HIGH: "danger", MEDIUM: "warn", LOW: "info", INFO: "neutral" };

/** The in-app inbox (doc 04 §4): polled every 30 s; the API decides who is told about what. */
export function NotificationBell() {
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const panel = useRef<HTMLDivElement>(null);
  const inbox = useQuery({
    queryKey: KEY,
    queryFn: () => api<NotificationPage>("/notifications", { params: { limit: 15 } }),
    refetchInterval: 30_000,
  });
  const markRead = useMutation({
    mutationFn: (ids: string[] | null) => api<{ updated: number; unread: number }>("/notifications/read", { method: "POST", body: ids ? { ids } : {} }),
    onSuccess: () => qc.invalidateQueries({ queryKey: KEY }),
  });

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === "Escape" : !panel.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [open]);

  const unread = inbox.data?.unread ?? 0;
  function follow(n: Notification) {
    if (!n.read_at) markRead.mutate([n.id]);
    setOpen(false);
    if (n.link) navigate(n.link);
  }

  return (
    <div className="bell" ref={panel}>
      <button
        type="button"
        className="btn small"
        aria-haspopup="true"
        aria-expanded={open}
        aria-label={unread ? `Notifications, ${unread} unread` : "Notifications"}
        data-testid="notification-bell"
        onClick={() => setOpen((o) => !o)}
      >
        Notifications {unread > 0 && <span className="count" data-testid="notification-count">{unread > 99 ? "99+" : unread}</span>}
      </button>
      {open && (
        <div className="bell-panel card" role="region" aria-label="Notifications">
          <div className="card-head">
            <strong>Notifications</strong>
            <button type="button" className="btn small" disabled={!unread || markRead.isPending} onClick={() => markRead.mutate(null)}>
              Mark all read
            </button>
          </div>
          {inbox.error && <div className="state error" role="alert">{errorMessage(inbox.error)}</div>}
          {inbox.data && inbox.data.items.length === 0 && <p className="muted">Nothing yet. You are told about serious incidents, approvals that need you and the outcome of your requests.</p>}
          <ul className="bell-list">
            {inbox.data?.items.map((n) => (
              <li key={n.id} className={n.read_at ? "read" : "unread"}>
                <button type="button" onClick={() => follow(n)}>
                  <span className={`badge tone-${SEVERITY_TONE[n.severity ?? "INFO"] ?? "neutral"}`}>{(n.severity ?? "info").toLowerCase()}</span>
                  <span className="bell-title">{n.title}</span>
                  {n.body && <span className="muted small">{n.body}</span>}
                  <span className="muted small">{formatAgo(n.created_at)}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

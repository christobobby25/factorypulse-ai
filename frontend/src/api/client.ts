import type { Problem } from "./types";

const TOKEN_KEY = "fp.token";

export function getToken(): string | null {
  return sessionStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null): void {
  if (token) sessionStorage.setItem(TOKEN_KEY, token);
  else sessionStorage.removeItem(TOKEN_KEY);
}

// Break-glass (M9): while a platform admin acts inside another organization, every request carries the session id,
// except the platform's own break-glass endpoints, which run in the admin's home organization.
const GLASS_KEY = "fp.breakGlass";
export const BREAK_GLASS_HEADER = "X-FP-Break-Glass";

export function getBreakGlass(): string | null {
  return sessionStorage.getItem(GLASS_KEY);
}

export function setBreakGlass(sessionId: string | null): void {
  if (sessionId) sessionStorage.setItem(GLASS_KEY, sessionId);
  else sessionStorage.removeItem(GLASS_KEY);
}

let onBreakGlassClosed: (() => void) | null = null;
/** Called when the API refuses the break-glass session (ended by the organization, or expired). */
export function setBreakGlassClosedHandler(fn: (() => void) | null): void {
  onBreakGlassClosed = fn;
}

let tokenSource: (() => Promise<string | null>) | null = null;
/** Entra mode supplies tokens from MSAL (renewed silently); development mode keeps one in session storage. */
export function setTokenSource(fn: (() => Promise<string | null>) | null): void {
  tokenSource = fn;
}

export async function currentToken(): Promise<string | null> {
  return tokenSource ? tokenSource() : getToken();
}

export class ApiError extends Error {
  constructor(readonly problem: Problem) {
    super(problem.detail ?? problem.title);
  }
  get status(): number {
    return this.problem.status;
  }
}

export interface ApiOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  params?: Record<string, string | number | boolean | null | undefined>;
  ifMatch?: string | null;
  idempotencyKey?: string;
  signal?: AbortSignal;
  /** Send without the break-glass header (a platform admin ending their own session acts from home). */
  noBreakGlass?: boolean;
}

export interface ApiResult<T> {
  data: T;
  etag: string | null;
  status: number;
}

let onUnauthorized: (() => void) | null = null;
export function setUnauthorizedHandler(fn: () => void): void {
  onUnauthorized = fn;
}

export async function request<T>(path: string, opts: ApiOptions = {}): Promise<ApiResult<T>> {
  const url = new URL(`/api/v1${path}`, window.location.origin);
  for (const [k, v] of Object.entries(opts.params ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = await currentToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.ifMatch) headers["If-Match"] = opts.ifMatch;
  if (opts.idempotencyKey) headers["Idempotency-Key"] = opts.idempotencyKey;
  const home = opts.noBreakGlass || path.startsWith("/platform/") || path.startsWith("/dev-auth/");
  const glass = home ? null : getBreakGlass();
  if (glass) headers[BREAK_GLASS_HEADER] = glass;
  const resp = await fetch(url, {
    method: opts.method ?? "GET",
    headers,
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    signal: opts.signal,
  });
  const text = await resp.text();
  let json: unknown = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    // A proxy or crashed worker can answer with plain text; report it as a problem, not a parse error.
    if (resp.ok) throw new Error(`Unexpected non-JSON response from ${path}`);
  }
  if (!resp.ok) {
    if (resp.status === 401) onUnauthorized?.();
    const p = json as Partial<Problem> | null;
    if (glass && resp.status === 403 && p?.detail?.includes("break-glass session is not active")) onBreakGlassClosed?.();
    const problem: Problem = p?.status
      ? (p as Problem)
      : { type: "about:blank", title: resp.statusText || `HTTP ${resp.status}`, status: resp.status, detail: text.slice(0, 200) || undefined };
    throw new ApiError(problem);
  }
  return { data: json as T, etag: resp.headers.get("ETag"), status: resp.status };
}

export async function api<T>(path: string, opts: ApiOptions = {}): Promise<T> {
  return (await request<T>(path, opts)).data;
}

/** Fetch every page of a cursor-paginated list (bounded). */
export async function apiAll<T>(path: string, params: ApiOptions["params"] = {}, maxPages = 10): Promise<T[]> {
  const out: T[] = [];
  let cursor: string | null = null;
  for (let i = 0; i < maxPages; i++) {
    const page: { items: T[]; next_cursor: string | null } = await api(path, {
      params: { ...params, limit: 200, cursor },
    });
    out.push(...page.items);
    cursor = page.next_cursor;
    if (!cursor) break;
  }
  return out;
}

export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    const fields = err.problem.errors?.map((e) => `${e.loc.slice(1).join(".")}: ${e.msg}`).join("; ");
    return [err.problem.detail ?? err.problem.title, fields].filter(Boolean).join(" — ");
  }
  return err instanceof Error ? err.message : String(err);
}

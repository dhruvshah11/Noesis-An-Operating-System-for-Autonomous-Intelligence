/**
 * HTTP client for the Noesis backend.
 *
 * - Base URL: NEXT_PUBLIC_API_BASE (default "/api/backend", rewritten by
 *   next.config to BACKEND_BASE_URL).  Callers pass full backend paths such
 *   as "/v1/conversations" or "/api/bench/results".
 * - Every JSON route answers {ok, data, error, request_id, meta}; requestJson
 *   returns `data`.  requestEnvelope returns the whole envelope (for `meta`).
 * - The signed-in user's access token is attached automatically; on a 401 the
 *   refresh token is tried once before the user is sent to /login.
 */
import { toast } from "sonner";

export const API_BASE: string = (() => {
  if (typeof globalThis.process !== "undefined") {
    const val = globalThis.process.env.NEXT_PUBLIC_API_BASE;
    if (val) return val;
  }
  return "/api/backend";
})();

const ACCESS_KEY = "noesis.access";
const REFRESH_KEY = "noesis.refresh";

function storage(): Storage | null {
  try {
    return typeof window !== "undefined" ? window.localStorage : null;
  } catch {
    return null;
  }
}

export function getAccessToken(): string | null {
  return storage()?.getItem(ACCESS_KEY) ?? null;
}

export function setTokens(access: string, refresh?: string | null): void {
  const s = storage();
  if (!s) return;
  s.setItem(ACCESS_KEY, access);
  if (refresh) s.setItem(REFRESH_KEY, refresh);
}

export function clearTokens(): void {
  const s = storage();
  s?.removeItem(ACCESS_KEY);
  s?.removeItem(REFRESH_KEY);
}

export interface ApiError {
  readonly status: number;
  readonly detail?: unknown;
}

export class HttpError extends Error implements ApiError {
  public readonly status: number;
  public readonly detail: unknown;
  constructor(status: number, detail?: unknown, message?: string) {
    super(message ?? `HTTP ${status}`);
    this.name = "HttpError";
    this.status = status;
    this.detail = detail;
  }
}

export interface Envelope<T = unknown> {
  readonly ok: boolean;
  readonly data?: T;
  readonly error?: string | null;
  readonly request_id?: string | null;
  readonly meta?: Record<string, unknown>;
}

export function isEnvelope(body: unknown): body is Envelope {
  return (
    !!body &&
    typeof body === "object" &&
    !Array.isArray(body) &&
    typeof (body as { ok?: unknown }).ok === "boolean" &&
    ("data" in body || "error" in body)
  );
}

export type RequestOptions = RequestInit & { token?: string | null; silent?: boolean; noAuth?: boolean };

export function apiUrl(path: string): string {
  return path.startsWith("http:") || path.startsWith("https:") ? path : `${API_BASE}${path}`;
}

let refreshing: Promise<boolean> | null = null;

async function tryRefresh(): Promise<boolean> {
  const refresh = storage()?.getItem(REFRESH_KEY);
  if (!refresh) return false;
  refreshing ??= (async () => {
    try {
      const res = await fetch(apiUrl("/v1/auth/refresh"), {
        method: "POST",
        headers: { Accept: "application/json", Authorization: `Bearer ${refresh}` },
      });
      if (!res.ok) return false;
      const body = (await res.json()) as { access_token?: string };
      if (!body.access_token) return false;
      setTokens(body.access_token);
      return true;
    } catch {
      return false;
    } finally {
      setTimeout(() => {
        refreshing = null;
      }, 0);
    }
  })();
  return refreshing;
}

function onUnauthorized(): void {
  clearTokens();
  if (typeof window !== "undefined" && !window.location.pathname.startsWith("/login")) {
    const next = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.href = `/login?next=${next}`;
  }
}

async function send(path: string, init: RequestOptions | undefined, retry: boolean): Promise<{ res: Response; body: unknown }> {
  const headers = new Headers(init?.headers ?? {});
  headers.set("Accept", "application/json");
  if (init?.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const token = init?.token !== undefined ? init.token : init?.noAuth ? null : getAccessToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);

  const res = await fetch(apiUrl(path), { ...init, headers });
  const text = await res.text();
  const body: unknown = text.length ? (safeJsonParse(text) ?? text) : undefined;
  if (res.status === 401 && retry && !init?.noAuth && init?.token === undefined && (await tryRefresh())) {
    return send(path, init, false);
  }
  return { res, body };
}

async function doRequest(path: string, init?: RequestOptions): Promise<unknown> {
  const { res, body } = await send(path, init, true);
  if (!res.ok) {
    const detail =
      body && typeof body === "object" && "detail" in body
        ? (body as { detail?: unknown }).detail
        : isEnvelope(body)
          ? (body.error ?? body)
          : body;
    const detailText = typeof detail === "string" ? detail : typeof detail === "number" ? String(detail) : describeDetail(detail);
    if (res.status === 401 && !init?.noAuth && init?.token === undefined) onUnauthorized();
    if (!init?.silent) emitHttpToast(res.status, detailText);
    throw new HttpError(res.status, detail, detailText);
  }
  return body;
}

export async function requestJson<T = unknown>(path: string, init?: RequestOptions): Promise<T> {
  const body = await doRequest(path, init);
  if (isEnvelope(body)) return body.data as T;
  return body as T;
}

export async function requestEnvelope<T = unknown>(path: string, init?: RequestOptions): Promise<Envelope<T>> {
  const body = await doRequest(path, init);
  if (isEnvelope(body)) return body as Envelope<T>;
  return { ok: true, data: body as T, meta: {} };
}

/** Human-readable message for any thrown value (HttpError or otherwise). */
export function errorMessage(err: unknown): string {
  if (err instanceof HttpError) return err.message || `HTTP ${err.status}`;
  if (err instanceof Error) return err.message;
  return String(err);
}

// ---------------------------------------------------------------------------
// Private helpers
// ---------------------------------------------------------------------------

function describeDetail(detail: unknown): string | undefined {
  if (!detail || typeof detail !== "object") return undefined;
  const d = detail as { msg?: unknown; error?: unknown; reasons?: unknown };
  if (typeof d.msg === "string") return Array.isArray(d.reasons) ? `${d.msg}: ${d.reasons.join("; ")}` : d.msg;
  if (typeof d.error === "string") return d.error;
  return undefined;
}

function emitHttpToast(status: number, detail?: string): void {
  switch (true) {
    case status === 401:
      break; // handled by the redirect to /login
    case status === 403:
      toast.error("Permission denied", { description: detail ?? "Your account is not allowed to perform this action." });
      break;
    case status === 429:
      toast.warning("Slow down", { description: detail ?? "Too many requests — retry in a few moments.", duration: 6000 });
      break;
    case status >= 500 && status < 600:
      toast.error("Backend error", { description: detail ?? `The Noesis API returned HTTP ${status}.`, duration: 8000 });
      break;
    default:
      // 400 / 404 / 409 / 422 are shown inline by the page that made the call.
      break;
  }
}

function safeJsonParse(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return undefined;
  }
}

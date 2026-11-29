/**
 * Runtime reverse proxy: /api/backend/* → ${BACKEND_BASE_URL}/*.
 *
 * Next.js `rewrites()` are resolved at build time, so a Docker image built
 * once could never be pointed at a different backend.  This handler reads
 * BACKEND_BASE_URL on every request and streams the upstream body through,
 * which also keeps Server-Sent Events (run progress) live.
 */
import type { NextRequest } from "next/server";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

const HOP_BY_HOP = new Set(["connection", "keep-alive", "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"]);

function backendBase(): string {
  return (process.env.BACKEND_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "");
}

async function proxy(req: NextRequest, ctx: { params: { path?: string[] } }): Promise<Response> {
  const path = (ctx.params.path ?? []).map(encodeURIComponent).join("/");
  const target = `${backendBase()}/${path}${req.nextUrl.search}`;
  const headers = new Headers();
  req.headers.forEach((value, key) => {
    if (!HOP_BY_HOP.has(key.toLowerCase())) headers.set(key, value);
  });
  const forwardedFor = req.headers.get("x-forwarded-for");
  if (forwardedFor) headers.set("x-forwarded-for", forwardedFor);
  const hasBody = !["GET", "HEAD"].includes(req.method);
  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: req.method,
      headers,
      body: hasBody ? req.body : undefined,
      redirect: "manual",
      cache: "no-store",
      // Required by Node's fetch when streaming a request body.
      ...(hasBody ? { duplex: "half" } : {}),
    } as RequestInit);
  } catch (err) {
    return Response.json(
      { ok: false, data: null, error: `Backend unreachable at ${backendBase()}: ${err instanceof Error ? err.message : String(err)}` },
      { status: 502 },
    );
  }
  const outHeaders = new Headers();
  upstream.headers.forEach((value, key) => {
    if (!HOP_BY_HOP.has(key.toLowerCase()) && key.toLowerCase() !== "content-encoding") outHeaders.set(key, value);
  });
  if ((upstream.headers.get("content-type") ?? "").startsWith("text/event-stream")) {
    outHeaders.set("Cache-Control", "no-cache, no-transform");
    outHeaders.set("X-Accel-Buffering", "no");
  }
  return new Response(upstream.body, { status: upstream.status, statusText: upstream.statusText, headers: outHeaders });
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
export const OPTIONS = proxy;

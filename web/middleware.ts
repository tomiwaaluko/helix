import { type NextRequest, NextResponse } from "next/server";

// CSRF guard for the dashboard BFF (app/api/**). Safe methods pass untouched; mutating
// methods must be same-origin and JSON:
//
// - A present Origin header must name the same host and port as the Host header. Browsers
//   always send Origin on cross-site POST/PUT/PATCH/DELETE, so a mismatched or unparseable
//   value (including "null") means the request came from another site — 403. req.nextUrl
//   is the server's bind address and the scheme behind a TLS proxy is unknown, so neither
//   is compared; a proxy in front of the dashboard must preserve Host.
// - Sec-Fetch-Site: cross-site is rejected the same way; it is a forbidden header, so
//   scripts cannot forge it. Requests with no Origin at all pass, which preserves
//   non-browser clients (curl, scripts, tests) that send neither header.
// - A present Content-Type must be application/json. A cross-site form or a "simple"
//   fetch can only send text/plain, urlencoded, or multipart — never JSON — so this
//   fails those requests even if an Origin signal is missing — 415. Bodyless mutating
//   requests (e.g. POST /api/runs/:id/cancel) send no Content-Type and pass.

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function reject(status: number, error: string): NextResponse {
  return NextResponse.json({ error }, { status });
}

export function middleware(req: NextRequest): NextResponse {
  if (!MUTATING_METHODS.has(req.method)) {
    return NextResponse.next();
  }

  const origin = req.headers.get("origin");
  if (origin !== null) {
    let sameOrigin = false;
    try {
      const { protocol, host } = new URL(origin);
      sameOrigin = new URL(`${protocol}//${req.headers.get("host") ?? ""}`).host === host;
    } catch {
      // Unparseable or "null" origin.
    }
    if (!sameOrigin) {
      return reject(403, "forbidden: cross-origin request");
    }
  }

  if (req.headers.get("sec-fetch-site") === "cross-site") {
    return reject(403, "forbidden: cross-site request");
  }

  const contentType = req.headers.get("content-type");
  if (contentType !== null) {
    const mediaType = contentType.split(";", 1)[0].trim().toLowerCase();
    if (mediaType !== "application/json") {
      return reject(415, "unsupported media type: mutating requests must be application/json");
    }
  }

  return NextResponse.next();
}

export const config = { matcher: "/api/:path*" };

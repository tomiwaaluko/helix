import { type NextRequest, NextResponse } from "next/server";

// Host gate for every request, then a CSRF guard for the dashboard BFF (app/api/**).
//
// The Host gate is the DNS-rebinding defense: a page served from evil.example can
// rebind that name to this machine, after which the browser sends same-origin reads
// with `Host: evil.example`. The Host header's hostname must be a loopback name —
// "localhost", "*.localhost" (RFC 6761), 127.0.0.0/8, "[::1]" — or a hostname in the
// comma-separated HELIX_TRUSTED_HOSTS list; anything else gets 403. Ports are not
// checked, so `kubectl port-forward` and SSH tunnels reach a trusted name on whatever
// local port they pick. LAN IPs and custom names (192.168.x.x, helix.internal) are
// untrusted by default, keeping the deployment private-network-only.
//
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

// An `http://` URL's hostname normalized for comparison: lowercased, port stripped,
// trailing dot dropped. WHATWG parsing also collapses non-canonical loopback
// spellings ("127.1", "0x7f000001") into dotted form.
function normalizeHostname(url: string): string {
  return new URL(url).hostname.toLowerCase().replace(/\.$/, "");
}

// The Host header's hostname, or null when absent or unparseable.
function requestHostname(req: NextRequest): string | null {
  const host = req.headers.get("host");
  if (!host) {
    return null;
  }
  try {
    return normalizeHostname(`http://${host}`);
  } catch {
    return null;
  }
}

// True for a canonical dotted-quad in 127.0.0.0/8. The numeric check matters:
// "127.evil.com" is a DNS name that must not match a prefix check on "127.".
function isIpv4Loopback(hostname: string): boolean {
  const parts = hostname.split(".");
  return (
    parts.length === 4 &&
    parts[0] === "127" &&
    parts.every((p) => /^\d{1,3}$/.test(p) && Number(p) <= 255)
  );
}

function isTrustedHost(hostname: string): boolean {
  if (
    hostname === "localhost" ||
    hostname.endsWith(".localhost") ||
    hostname === "[::1]" ||
    isIpv4Loopback(hostname)
  ) {
    return true;
  }
  for (const entry of (process.env.HELIX_TRUSTED_HOSTS ?? "").split(",")) {
    try {
      if (normalizeHostname(`http://${entry.trim()}`) === hostname) {
        return true;
      }
    } catch {
      // Unparseable entries simply never match.
    }
  }
  return false;
}

export function middleware(req: NextRequest): NextResponse {
  const hostname = requestHostname(req);
  if (hostname === null || !isTrustedHost(hostname)) {
    return reject(403, "forbidden: untrusted host (allow the name via HELIX_TRUSTED_HOSTS)");
  }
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

export const config = { matcher: "/:path*" };

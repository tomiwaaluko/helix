import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

import { middleware } from "@/middleware";

const BASE = "http://localhost:3000";

function req(path: string, init?: RequestInit): NextRequest {
  const headers = new Headers(init?.headers);
  if (!headers.has("host")) {
    headers.set("host", new URL(BASE).host);
  }
  return new NextRequest(new Request(`${BASE}${path}`, { ...init, headers }));
}

describe("middleware host gate", () => {
  beforeEach(() => {
    vi.stubEnv("HELIX_TRUSTED_HOSTS", "");
  });
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each([
    "localhost:3000",
    "LOCALHOST:3000",
    "localhost.:3000", // trailing-dot form
    "app.localhost:3000", // *.localhost always resolves to loopback (RFC 6761)
    "127.0.0.1:3000",
    "127.0.0.2:3000", // all of 127.0.0.0/8 is loopback
    "127.1:3000", // non-canonical spelling normalizes to 127.0.0.1
    "[::1]:3000",
  ])("allows the loopback Host %s", (host) => {
    expect(middleware(req("/api/runs", { headers: { host } })).status).toBe(200);
  });

  it("allows any port on a trusted name (kubectl port-forward)", () => {
    expect(middleware(req("/api/runs", { headers: { host: "localhost:8080" } })).status).toBe(200);
  });

  it("allows a page path with a loopback Host", () => {
    expect(middleware(req("/runs")).status).toBe(200);
  });

  it.each([
    "evil.example:3000", // DNS rebinding: attacker name rebound to this machine
    "localhost.evil.example:3000", // suffix lookalike
    "evil-localhost:3000",
    "127.evil.com:3000", // numeric prefix, but a DNS name — not an IP literal
    "192.168.1.20:3000", // LAN names need explicit config
    "0.0.0.0:3000",
    "[::ffff:127.0.0.1]:3000", // v4-mapped loopback is not trusted by default
  ])("rejects the untrusted Host %s", async (host) => {
    const res = middleware(req("/api/runs", { headers: { host } }));
    expect(res.status).toBe(403);
    expect(await res.json()).toMatchObject({ error: expect.stringContaining("untrusted host") });
  });

  it("rejects a rebound Host on a page path too", () => {
    expect(middleware(req("/runs", { headers: { host: "evil.example" } })).status).toBe(403);
  });

  it("rejects a rebound Host on a mutating request", () => {
    const res = middleware(
      req("/api/runs/abc/cancel", { method: "POST", headers: { host: "evil.example" } }),
    );
    expect(res.status).toBe(403);
  });

  it.each(["", "localhost:abc"])("rejects an absent or unparseable Host %s", (host) => {
    expect(middleware(req("/api/runs", { headers: { host } })).status).toBe(403);
  });

  it("allows names listed in HELIX_TRUSTED_HOSTS, on any port", () => {
    vi.stubEnv("HELIX_TRUSTED_HOSTS", "helix.example.com, 192.168.1.20");
    for (const host of ["helix.example.com", "helix.example.com:8443", "192.168.1.20:3000"]) {
      expect(middleware(req("/api/runs", { headers: { host } })).status).toBe(200);
    }
  });

  it("still rejects hosts not listed in HELIX_TRUSTED_HOSTS", () => {
    vi.stubEnv("HELIX_TRUSTED_HOSTS", "helix.example.com");
    expect(middleware(req("/api/runs", { headers: { host: "other.example.com" } })).status).toBe(
      403,
    );
  });
});

describe("middleware CSRF guard", () => {
  beforeEach(() => {
    vi.stubEnv("HELIX_TRUSTED_HOSTS", "helix.example.com, 192.168.1.20");
  });
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("passes a same-origin JSON POST", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { origin: BASE, "content-type": "application/json" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(200);
  });

  it.each([
    ["127.0.0.1:3000", "http://127.0.0.1:3000"],
    ["192.168.1.20:3000", "http://192.168.1.20:3000"],
    ["helix.example.com", "https://helix.example.com"],
    ["helix.example.com:443", "https://helix.example.com"],
  ])("passes when the browser reached the server as %s", (host, origin) => {
    const res = middleware(
      req("/api/runs/abc/cancel", { method: "POST", headers: { host, origin } }),
    );
    expect(res.status).toBe(200);
  });

  it("rejects an Origin naming the bind address when Host differs", () => {
    const res = middleware(
      req("/api/runs/abc/cancel", {
        method: "POST",
        headers: { host: "helix.example.com", origin: BASE },
      }),
    );
    expect(res.status).toBe(403);
  });

  it("passes a mutating request with no Origin (non-browser client)", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(200);
  });

  it("passes a bodyless POST with no Content-Type (cancel shape)", () => {
    const res = middleware(req("/api/runs/abc/cancel", { method: "POST" }));
    expect(res.status).toBe(200);
  });

  it("passes application/json with parameters", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { "content-type": "application/json; charset=utf-8" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(200);
  });

  it("rejects a foreign Origin", async () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { origin: "https://evil.example", "content-type": "application/json" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(403);
    expect(await res.json()).toMatchObject({ error: expect.stringContaining("cross-origin") });
  });

  it("rejects an Origin that only shares a host suffix", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: {
          origin: "http://localhost:3000.evil.example",
          "content-type": "application/json",
        },
        body: "{}",
      }),
    );
    expect(res.status).toBe(403);
  });

  it("rejects a port-mismatched Origin", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { origin: "http://localhost:4000", "content-type": "application/json" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(403);
  });

  it("rejects the literal null Origin", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { origin: "null", "content-type": "application/json" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(403);
  });

  it("rejects Sec-Fetch-Site: cross-site with no Origin", () => {
    const res = middleware(
      req("/api/runs/abc/cancel", {
        method: "POST",
        headers: { "sec-fetch-site": "cross-site" },
      }),
    );
    expect(res.status).toBe(403);
  });

  it("passes Sec-Fetch-Site: same-origin with no Origin", () => {
    const res = middleware(
      req("/api/runs/abc/cancel", {
        method: "POST",
        headers: { "sec-fetch-site": "same-origin" },
      }),
    );
    expect(res.status).toBe(200);
  });

  it("rejects a urlencoded form POST", async () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: "a=b",
      }),
    );
    expect(res.status).toBe(415);
    expect(await res.json()).toMatchObject({ error: expect.stringContaining("media type") });
  });

  it("rejects a text/plain simple-request POST", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { "content-type": "text/plain" },
        body: "{}",
      }),
    );
    expect(res.status).toBe(415);
  });

  it("does not guard GET, even with a foreign Origin", () => {
    const res = middleware(req("/api/runs", { headers: { origin: "https://evil.example" } }));
    expect(res.status).toBe(200);
  });
});

import { describe, expect, it } from "vitest";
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

describe("middleware CSRF guard", () => {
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

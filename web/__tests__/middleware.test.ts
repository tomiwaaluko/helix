import { describe, expect, it } from "vitest";
import { NextRequest } from "next/server";

import { middleware } from "@/middleware";

const BASE = "http://localhost:3000";

function req(path: string, init?: RequestInit): NextRequest {
  return new NextRequest(new Request(`${BASE}${path}`, init));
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

  it("rejects a scheme-mismatched Origin", () => {
    const res = middleware(
      req("/api/finetune-jobs", {
        method: "POST",
        headers: { origin: "https://localhost:3000", "content-type": "application/json" },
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

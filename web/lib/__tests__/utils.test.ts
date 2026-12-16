import { describe, expect, it } from "vitest";

import { cn, decodeJsonBytes, formatTimestamp, safeHref } from "@/lib/utils";

describe("cn", () => {
  it("merges and dedupes tailwind classes", () => {
    expect(cn("p-2", "p-4")).toBe("p-4");
    expect(cn("text-sm", false && "hidden", "font-bold")).toBe("text-sm font-bold");
  });
});

describe("decodeJsonBytes", () => {
  it("returns empty string for undefined", () => {
    expect(decodeJsonBytes(undefined)).toBe("");
  });

  it("decodes base64 JSON and pretty-prints it", () => {
    const b64 = btoa(JSON.stringify({ question: "who?" }));
    expect(decodeJsonBytes(b64)).toBe('{\n  "question": "who?"\n}');
  });

  it("falls back to the raw value when not decodable JSON", () => {
    expect(decodeJsonBytes("not-base64-json!!")).toBe("not-base64-json!!");
  });
});

describe("formatTimestamp", () => {
  it("returns the raw string for an invalid date", () => {
    expect(formatTimestamp("not-a-date")).toBe("not-a-date");
  });

  it("formats a valid ISO timestamp", () => {
    expect(formatTimestamp("2026-06-14T12:00:00Z")).not.toBe("2026-06-14T12:00:00Z");
  });
});

describe("safeHref", () => {
  it("returns http and https URLs unchanged", () => {
    expect(safeHref("https://minio.example.com/a?X-Amz-Signature=1")).toBe(
      "https://minio.example.com/a?X-Amz-Signature=1",
    );
    expect(safeHref("http://localhost:9100/helix-blobs/a.bin")).toBe(
      "http://localhost:9100/helix-blobs/a.bin",
    );
  });

  it.each([
    "javascript:alert(1)",
    "JavaScript:alert(1)",
    " javascript:alert(1)",
    "java\tscript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "s3://helix-blobs/artifacts/job.tar",
    "//evil.example.com/x",
    "/relative/path",
    "not a url",
    "",
    null,
    undefined,
  ])("rejects %j", (u) => {
    expect(safeHref(u)).toBeNull();
  });
});

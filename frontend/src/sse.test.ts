import { describe, expect, it } from "vitest";
import { SseParser } from "./sse";

describe("SseParser", () => {
  it("parses events split across chunks and skips comments", () => {
    const p = new SseParser();
    expect(p.push('event: ready\ndata: {"a":')).toEqual([]);
    expect(p.push('1}\n\n: keep-alive\n\nevent: incidents\ndata: [1]\n\n')).toEqual([
      { event: "ready", data: '{"a":1}' },
      { event: "incidents", data: "[1]" },
    ]);
  });

  it("handles CRLF and multi-line data", () => {
    const p = new SseParser();
    expect(p.push("data: a\r\ndata: b\r\n\r\n")).toEqual([{ event: "message", data: "a\nb" }]);
  });
});

import { describe, it, expect } from "vitest";
import { forwardedClientIpHeadersFrom, trustedClientIpFrom } from "./client-ip";

const h = (init: Record<string, string>) => new Headers(init);

describe("trustedClientIpFrom", () => {
  it("prefers CF-Connecting-IP over everything else", () => {
    expect(
      trustedClientIpFrom(
        h({
          "cf-connecting-ip": "203.0.113.7",
          "x-real-ip": "198.51.100.1",
          "x-forwarded-for": "1.2.3.4, 198.51.100.1",
        }),
      ),
    ).toBe("203.0.113.7");
  });

  it("falls back to X-Real-IP", () => {
    expect(
      trustedClientIpFrom(
        h({
          "x-real-ip": "198.51.100.1",
          "x-forwarded-for": "1.2.3.4, 9.9.9.9",
        }),
      ),
    ).toBe("198.51.100.1");
  });

  it("uses the LAST X-Forwarded-For hop, never the spoofable leftmost", () => {
    expect(
      trustedClientIpFrom(
        h({ "x-forwarded-for": "1.2.3.4, 5.6.7.8, 203.0.113.7" }),
      ),
    ).toBe("203.0.113.7");
  });

  it("supports IPv6", () => {
    expect(trustedClientIpFrom(h({ "cf-connecting-ip": "2001:db8::1" }))).toBe(
      "2001:db8::1",
    );
  });

  it("skips invalid values and never forwards garbage", () => {
    expect(
      trustedClientIpFrom(
        h({ "cf-connecting-ip": "evil", "x-real-ip": "203.0.113.9" }),
      ),
    ).toBe("203.0.113.9");
    expect(
      trustedClientIpFrom(h({ "x-forwarded-for": "203.0.113.7, junk" })),
    ).toBeNull();
    expect(trustedClientIpFrom(h({}))).toBeNull();
  });
});

describe("forwardedClientIpHeadersFrom", () => {
  it("forwards exactly one address as X-Forwarded-For", () => {
    expect(
      forwardedClientIpHeadersFrom(
        h({
          "x-forwarded-for": "1.2.3.4, 203.0.113.7",
          "cf-connecting-ip": "203.0.113.8",
        }),
      ),
    ).toEqual({ "X-Forwarded-For": "203.0.113.8" });
  });

  it("sends nothing when no trusted address is available", () => {
    expect(forwardedClientIpHeadersFrom(h({}))).toEqual({});
  });
});

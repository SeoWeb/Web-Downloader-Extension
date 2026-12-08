import { describe, it, expect } from "vitest";
import { forwardedClientIpHeadersFrom, trustedClientIpFrom } from "./client-ip";

const h = (init: Record<string, string>) => new Headers(init);

/**
 * The trust flag is read from process.env on every derivation, so tests set
 * and restore it explicitly instead of depending on ambient environment.
 */
const FLAG = "TRUST_CF_CONNECTING_IP";

function withFlag(value: string | undefined, run: () => void) {
  const previous = process.env[FLAG];
  try {
    if (value === undefined) {
      delete process.env[FLAG];
    } else {
      process.env[FLAG] = value;
    }
    run();
  } finally {
    if (previous === undefined) {
      delete process.env[FLAG];
    } else {
      process.env[FLAG] = previous;
    }
  }
}

describe("trustedClientIpFrom", () => {
  describe("X-Real-IP is authoritative (nginx-set, real-IP-restored)", () => {
    it("ignores a spoofed CF-Connecting-IP when nginx set X-Real-IP (flag unset)", () => {
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(
            h({
              "cf-connecting-ip": "6.6.6.6",
              "x-real-ip": "203.0.113.7",
              "x-forwarded-for": "1.2.3.4, 6.6.6.6",
            }),
          ),
        ).toBe("203.0.113.7");
      });
    });

    it("X-Real-IP wins even with the CF trust flag on", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(
            h({
              "cf-connecting-ip": "6.6.6.6",
              "x-real-ip": "203.0.113.7",
            }),
          ),
        ).toBe("203.0.113.7");
      });
    });

    it("CF-Connecting-IP equal to X-Real-IP is fine either way (same value)", () => {
      const headers = h({
        "cf-connecting-ip": "203.0.113.7",
        "x-real-ip": "203.0.113.7",
      });
      withFlag(undefined, () => {
        expect(trustedClientIpFrom(headers)).toBe("203.0.113.7");
      });
      withFlag("true", () => {
        expect(trustedClientIpFrom(headers)).toBe("203.0.113.7");
      });
    });
  });

  describe("CF-Connecting-IP only under the explicit flag", () => {
    it("is used when the flag is on and X-Real-IP is absent (beats XFF)", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(
            h({
              "cf-connecting-ip": "198.51.100.9",
              "x-forwarded-for": "1.2.3.4, 203.0.113.7",
            }),
          ),
        ).toBe("198.51.100.9");
      });
    });

    it("is ignored when the flag is unset and X-Real-IP is absent — falls through to the last XFF hop", () => {
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(
            h({
              "cf-connecting-ip": "6.6.6.6",
              "x-forwarded-for": "1.2.3.4, 203.0.113.7",
            }),
          ),
        ).toBe("203.0.113.7");
      });
    });

    it("a spoofed CF header alone yields nothing without the flag", () => {
      withFlag(undefined, () => {
        expect(trustedClientIpFrom(h({ "cf-connecting-ip": "6.6.6.6" }))).toBe(
          null,
        );
      });
    });

    it("the flag parse is strict: only the literal true (case-insensitive, whitespace tolerated) enables it", () => {
      const headers = h({ "cf-connecting-ip": "198.51.100.9" });
      for (const accepted of ["true", "TRUE", "True", "  true  "]) {
        withFlag(accepted, () => {
          expect(trustedClientIpFrom(headers)).toBe("198.51.100.9");
        });
      }
      for (const rejected of [
        "false",
        "1",
        "yes",
        "on",
        "tru",
        "",
        "   ",
        undefined,
      ]) {
        withFlag(rejected, () => {
          expect(trustedClientIpFrom(headers)).toBe(null);
        });
      }
    });

    it("supports IPv6 via the flag-gated CF header", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(h({ "cf-connecting-ip": "2001:db8::1" })),
        ).toBe("2001:db8::1");
      });
    });
  });

  describe("X-Forwarded-For last hop fallback", () => {
    it("uses the LAST X-Forwarded-For hop, never the spoofable leftmost", () => {
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(
            h({ "x-forwarded-for": "1.2.3.4, 5.6.7.8, 203.0.113.7" }),
          ),
        ).toBe("203.0.113.7");
      });
    });

    it("supports IPv6 via X-Real-IP without any flag", () => {
      withFlag(undefined, () => {
        expect(trustedClientIpFrom(h({ "x-real-ip": "2001:db8::1" }))).toBe(
          "2001:db8::1",
        );
      });
    });
  });

  describe("invalid values are never forwarded", () => {
    it("an invalid X-Real-IP falls through to the last XFF hop", () => {
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(
            h({
              "x-real-ip": "not-an-ip",
              "x-forwarded-for": "1.2.3.4, 203.0.113.7",
            }),
          ),
        ).toBe("203.0.113.7");
      });
    });

    it("an invalid X-Real-IP counts as absent for the CF flag (but a spoofed CF header with the flag off still yields nothing)", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(
            h({ "x-real-ip": "junk", "cf-connecting-ip": "198.51.100.9" }),
          ),
        ).toBe("198.51.100.9");
      });
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(
            h({ "x-real-ip": "junk", "cf-connecting-ip": "6.6.6.6" }),
          ),
        ).toBe(null);
      });
    });

    it("an invalid CF-Connecting-IP is skipped even with the flag on", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(
            h({ "cf-connecting-ip": "evil", "x-forwarded-for": "203.0.113.9" }),
          ),
        ).toBe("203.0.113.9");
        expect(trustedClientIpFrom(h({ "cf-connecting-ip": "evil" }))).toBe(
          null,
        );
      });
    });

    it("an invalid LAST XFF hop means nothing is forwarded (earlier hops are client-supplied)", () => {
      withFlag(undefined, () => {
        expect(
          trustedClientIpFrom(h({ "x-forwarded-for": "203.0.113.7, junk" })),
        ).toBe(null);
      });
    });

    it("empty and whitespace-only headers are skipped", () => {
      withFlag("true", () => {
        expect(
          trustedClientIpFrom(
            h({
              "x-real-ip": "  ",
              "cf-connecting-ip": "",
              "x-forwarded-for": ", ,",
            }),
          ),
        ).toBe(null);
      });
    });

    it("no relevant headers → null", () => {
      withFlag(undefined, () => {
        expect(trustedClientIpFrom(h({}))).toBe(null);
      });
    });
  });
});

describe("forwardedClientIpHeadersFrom", () => {
  it("forwards exactly one address as X-Forwarded-For", () => {
    withFlag(undefined, () => {
      expect(
        forwardedClientIpHeadersFrom(
          h({
            "x-real-ip": "203.0.113.8",
            "x-forwarded-for": "1.2.3.4, 203.0.113.7",
          }),
        ),
      ).toEqual({ "X-Forwarded-For": "203.0.113.8" });
    });
  });

  it("sends nothing when no trusted address is available", () => {
    withFlag(undefined, () => {
      expect(forwardedClientIpHeadersFrom(h({}))).toEqual({});
    });
  });

  it("NEVER includes CF-Connecting-IP — the gateway must not be fed a client-controllable CF value", () => {
    // Even when the DERIVED address came from CF-Connecting-IP (flag on),
    // the helper may only ever emit X-Forwarded-For.
    withFlag("true", () => {
      const inboundCases = [
        { "cf-connecting-ip": "203.0.113.7" },
        { "cf-connecting-ip": "6.6.6.6", "x-real-ip": "203.0.113.7" },
        { "cf-connecting-ip": "203.0.113.7", "x-real-ip": "203.0.113.7" },
        {
          "cf-connecting-ip": "6.6.6.6",
          "x-forwarded-for": "1.2.3.4, 203.0.113.7",
        },
        {},
      ];
      for (const inbound of inboundCases) {
        const forwarded = forwardedClientIpHeadersFrom(h(inbound));
        for (const name of Object.keys(forwarded)) {
          expect(name.toLowerCase()).toBe("x-forwarded-for");
        }
        expect(forwarded).not.toHaveProperty("CF-Connecting-IP");
        expect(forwarded).not.toHaveProperty("cf-connecting-ip");
      }
    });
  });
});

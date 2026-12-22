/**
 * Tests for the Google sign-in flow helpers (easier-auth D4, task 3.3).
 *
 * Covers the pure logic: PKCE S256 derivation (RFC 7636), redirect
 * validation against the pinned chromiumapp.org origin, constant-time-ish
 * state matching, and the TTL guard for the pending flow persisted in
 * chrome.storage.session (a killed service worker mid-flow must not
 * strand a stale verifier).
 */

import * as nodeCrypto from "node:crypto";
import { vi } from "vitest";
import {
  GOOGLE_AUTH_FLOW_KEY,
  GOOGLE_AUTH_FLOW_TTL_MS,
  GoogleSignInError,
  clearPendingFlow,
  deriveCodeChallenge,
  extractCodeFromRedirect,
  generateCodeVerifier,
  generateState,
  loadPendingFlow,
  savePendingFlow,
  statesMatch,
} from "../../src/background/google-auth";

// ---------------------------------------------------------------------------
// chrome mocks (setup.cjs provides storage.local; tests need .session +
// chrome.runtime.id, which the redirect URI derives from the pinned key)
// ---------------------------------------------------------------------------

const sessionStore: Record<string, unknown> = {};

if (typeof globalThis.chrome?.storage === "object") {
  (globalThis.chrome.storage as Record<string, unknown>).session = {
    _store: sessionStore,
    get: async (keys: string | string[] | null) => {
      // get(null) returns EVERY entry — the D8 sweep relies on it.
      if (keys === null) {
        return { ...sessionStore };
      }
      const keyArr = Array.isArray(keys) ? keys : [keys];
      const result: Record<string, unknown> = {};
      for (const k of keyArr) {
        if (sessionStore[k] !== undefined) {
          result[k] = sessionStore[k];
        }
      }
      return result;
    },
    set: async (items: Record<string, unknown>) => {
      Object.assign(sessionStore, items);
    },
    remove: async (keys: string | string[]) => {
      const keyArr = Array.isArray(keys) ? keys : [keys];
      for (const k of keyArr) {
        delete sessionStore[k];
      }
    },
  };
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const EXTENSION_ID = "aeojmgngnebhbjpncamiplkimkbnmpmk";
const REDIRECT_ORIGIN = `https://${EXTENSION_ID}.chromiumapp.org`;

/** Independent base64url(sha256) implementation for cross-checking. */
function referenceS256Challenge(verifier: string): string {
  return nodeCrypto
    .createHash("sha256")
    .update(verifier, "ascii")
    .digest("base64")
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function redirectWith(params: Record<string, string>): string {
  const url = new URL(REDIRECT_ORIGIN + "/");
  for (const [k, v] of Object.entries(params)) {
    url.searchParams.set(k, v);
  }
  return url.toString();
}

function errorCodeOf(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    if (err instanceof GoogleSignInError) return err.code;
    throw err;
  }
  throw new Error("expected the call to throw a GoogleSignInError");
}

// ---------------------------------------------------------------------------
// PKCE derivation
// ---------------------------------------------------------------------------

describe("PKCE derivation (RFC 7636)", () => {
  it("generates URL-safe code verifiers in the 43–128 char range", () => {
    for (let i = 0; i < 20; i++) {
      const verifier = generateCodeVerifier();
      expect(verifier.length).toBeGreaterThanOrEqual(43);
      expect(verifier.length).toBeLessThanOrEqual(128);
      expect(verifier).toMatch(/^[A-Za-z0-9_-]+$/);
    }
  });

  it("generates 86-char verifiers from 64 random octets", () => {
    expect(generateCodeVerifier()).toHaveLength(86);
  });

  it("derives the S256 challenge as base64url(sha256(verifier))", async () => {
    const verifier = generateCodeVerifier();
    const challenge = await deriveCodeChallenge(verifier);
    expect(challenge).toBe(referenceS256Challenge(verifier));
    expect(challenge).toMatch(/^[A-Za-z0-9_-]+$/); // URL-safe, unpadded
    expect(challenge).not.toContain("=");
  });

  it("derives a stable challenge for the RFC 7636 appendix-B vector", async () => {
    // RFC 7636 Appendix B: verifier "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    // → code_challenge "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    const challenge = await deriveCodeChallenge(
      "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
    );
    expect(challenge).toBe("E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
  });

  it("generates random, unguessable state tokens", () => {
    const a = generateState();
    const b = generateState();
    expect(a).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(a).not.toBe(b);
  });
});

// ---------------------------------------------------------------------------
// Redirect validation
// ---------------------------------------------------------------------------

describe("redirect validation", () => {
  const state = generateState();

  it("extracts the code from a valid redirect", () => {
    const code = extractCodeFromRedirect(
      redirectWith({ code: "abc123", state, scope: "openid email profile" }),
      REDIRECT_ORIGIN,
      state,
    );
    expect(code).toBe("abc123");
  });

  it("maps a missing redirect URL (popup closed) to cancelled", () => {
    expect(
      errorCodeOf(() =>
        extractCodeFromRedirect(undefined, REDIRECT_ORIGIN, state),
      ),
    ).toBe("cancelled");
    expect(
      errorCodeOf(() => extractCodeFromRedirect("", REDIRECT_ORIGIN, state)),
    ).toBe("cancelled");
  });

  it("maps error=access_denied to cancelled", () => {
    expect(
      errorCodeOf(() =>
        extractCodeFromRedirect(
          redirectWith({ error: "access_denied", state }),
          REDIRECT_ORIGIN,
          state,
        ),
      ),
    ).toBe("cancelled");
  });

  it("maps other provider errors to a generic failure", () => {
    expect(
      errorCodeOf(() =>
        extractCodeFromRedirect(
          redirectWith({ error: "server_error", state }),
          REDIRECT_ORIGIN,
          state,
        ),
      ),
    ).toBe("failed");
  });

  it("rejects redirects from a foreign origin", () => {
    const evil = "https://evil.example.com/?code=abc&state=" + state;
    expect(
      errorCodeOf(() => extractCodeFromRedirect(evil, REDIRECT_ORIGIN, state)),
    ).toBe("failed");
    // Right host, wrong scheme
    const http = redirectWith({ code: "abc", state }).replace(
      "https://",
      "http://",
    );
    expect(
      errorCodeOf(() => extractCodeFromRedirect(http, REDIRECT_ORIGIN, state)),
    ).toBe("failed");
  });

  it("rejects a redirect without any code", () => {
    expect(
      errorCodeOf(() =>
        extractCodeFromRedirect(
          redirectWith({ state }),
          REDIRECT_ORIGIN,
          state,
        ),
      ),
    ).toBe("no_code");
  });

  it("rejects unparseable redirect URLs", () => {
    expect(
      errorCodeOf(() =>
        extractCodeFromRedirect("::::", REDIRECT_ORIGIN, state),
      ),
    ).toBe("failed");
  });
});

// ---------------------------------------------------------------------------
// State comparison
// ---------------------------------------------------------------------------

describe("state comparison", () => {
  it("accepts identical states", () => {
    const state = generateState();
    expect(statesMatch(state, state)).toBe(true);
  });

  it("rejects mismatched states (wrong value)", () => {
    expect(statesMatch(generateState(), generateState())).toBe(false);
  });

  it("rejects mismatched states (different lengths)", () => {
    expect(statesMatch("short", "a-much-longer-state-value")).toBe(false);
    expect(statesMatch("abc", "abd")).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// Pending-flow persistence (per-state keys, D8 / tasks 9.1–9.3)
// ---------------------------------------------------------------------------

const flowKeyOf = (state: string) => `${GOOGLE_AUTH_FLOW_KEY}:${state}`;

function makeFlow(state: string, createdAt: number = Date.now()) {
  return {
    verifier: `verifier-for-${state}`,
    state,
    redirectUri: `https://${EXTENSION_ID}.chromiumapp.org/`,
    createdAt,
  };
}

describe("pending flow persistence (per-state keys)", () => {
  beforeEach(() => {
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
  });

  it("returns a fresh pending flow intact under its own state key", async () => {
    const state = "s".repeat(43);
    await savePendingFlow(makeFlow(state));

    const flow = await loadPendingFlow(state);
    expect(flow).not.toBeNull();
    expect(flow?.state).toBe(state);
    expect(flow?.verifier).toBe(`verifier-for-${state}`);
    expect(sessionStore[flowKeyOf(state)]).toBeDefined();
    // The old shared base key must stay unused — per-state keys only (D8).
    expect(sessionStore[GOOGLE_AUTH_FLOW_KEY]).toBeUndefined();
  });

  it("a new flow sweeps the legacy unsuffixed flow key", async () => {
    sessionStore[GOOGLE_AUTH_FLOW_KEY] = makeFlow("legacy");
    await savePendingFlow(makeFlow("fresh-state"));
    expect(sessionStore[GOOGLE_AUTH_FLOW_KEY]).toBeUndefined();
    expect(sessionStore[flowKeyOf("fresh-state")]).toBeDefined();
  });

  it("rejects and clears a flow past the TTL", async () => {
    const state = "stale-state";
    await savePendingFlow(
      makeFlow(state, Date.now() - GOOGLE_AUTH_FLOW_TTL_MS - 1_000),
    );

    const flow = await loadPendingFlow(state);
    expect(flow).toBeNull();
    expect(sessionStore[flowKeyOf(state)]).toBeUndefined();
  });

  it("rejects a flow with a malformed createdAt", async () => {
    const state = "malformed";
    sessionStore[flowKeyOf(state)] = {
      verifier: "v",
      state,
      redirectUri: `https://${EXTENSION_ID}.chromiumapp.org/`,
    };
    expect(await loadPendingFlow(state)).toBeNull();
    expect(sessionStore[flowKeyOf(state)]).toBeUndefined();
  });

  it("returns null when no flow is stored for the state", async () => {
    expect(await loadPendingFlow("missing-state")).toBeNull();
  });
});

describe("concurrent pending flows (D8 / tasks 9.1–9.3)", () => {
  beforeEach(() => {
    Object.keys(sessionStore).forEach((k) => delete sessionStore[k]);
  });

  it("two overlapping flows both validate against their own state", async () => {
    const stateA = "a".repeat(43);
    const stateB = "b".repeat(43);
    await savePendingFlow(makeFlow(stateA));
    await savePendingFlow(makeFlow(stateB));

    // Neither save overwrote the other — each state resolves to its own
    // verifier, and both records survive.
    const flowA = await loadPendingFlow(stateA);
    const flowB = await loadPendingFlow(stateB);
    expect(flowA?.verifier).toBe(`verifier-for-${stateA}`);
    expect(flowB?.verifier).toBe(`verifier-for-${stateB}`);
    expect(sessionStore[flowKeyOf(stateA)]).toBeDefined();
    expect(sessionStore[flowKeyOf(stateB)]).toBeDefined();
  });

  it("clearing flow A leaves flow B intact", async () => {
    const stateA = "a".repeat(43);
    const stateB = "b".repeat(43);
    await savePendingFlow(makeFlow(stateA));
    await savePendingFlow(makeFlow(stateB));

    await clearPendingFlow(stateA);

    expect(await loadPendingFlow(stateA)).toBeNull();
    const flowB = await loadPendingFlow(stateB);
    expect(flowB?.state).toBe(stateB);
    expect(flowB?.verifier).toBe(`verifier-for-${stateB}`);
  });

  it("a flow started after another sweeps the TTL-expired entry", async () => {
    const staleState = "stale".repeat(11); // 55 chars
    sessionStore[flowKeyOf(staleState)] = makeFlow(
      staleState,
      Date.now() - GOOGLE_AUTH_FLOW_TTL_MS - 1_000,
    );

    const freshState = "f".repeat(43);
    await savePendingFlow(makeFlow(freshState));

    // The expired record is gone, the fresh one is present.
    expect(sessionStore[flowKeyOf(staleState)]).toBeUndefined();
    expect(sessionStore[flowKeyOf(freshState)]).toBeDefined();

    // A FRESH concurrent flow is not swept — only TTL-expired entries go.
    const youngState = "y".repeat(43);
    await savePendingFlow(makeFlow(youngState));
    expect(sessionStore[flowKeyOf(youngState)]).toBeDefined();
    expect(await loadPendingFlow(freshState)).not.toBeNull();
  });

  it("the sweep removes malformed flow entries but never foreign keys", async () => {
    sessionStore[flowKeyOf("broken")] = { verifier: "no-created-at" };
    sessionStore["pagepocket_token_vault"] = { secret: "keep-me" };

    await savePendingFlow(makeFlow("f".repeat(43)));

    expect(sessionStore[flowKeyOf("broken")]).toBeUndefined();
    expect(sessionStore["pagepocket_token_vault"]).toEqual({
      secret: "keep-me",
    });
  });
});

// ---------------------------------------------------------------------------
// Availability guard
// ---------------------------------------------------------------------------

describe("availability guard", () => {
  it("launchGoogleSignIn is unavailable without a build-time client ID", async () => {
    const { launchGoogleSignIn } =
      await import("../../src/background/google-auth");
    // tests run without VITE_GOOGLE_CLIENT_ID (vitest.config only defines
    // VITE_SERVER_URL), so the guard must fire before any chrome call.
    await expect(launchGoogleSignIn()).rejects.toMatchObject({
      name: "GoogleSignInError",
      code: "unavailable",
    });
  });
});

// ---------------------------------------------------------------------------
// Optional `identity` permission (store-update safety)
// ---------------------------------------------------------------------------

describe("optional identity permission guard", () => {
  it("reports permission_required (not a crash) when identity is not granted", async () => {
    const chromeRef = globalThis.chrome as unknown as Record<string, unknown>;
    const prevPermissions = chromeRef.permissions;
    const contains = vi.fn(async () => false);
    chromeRef.permissions = { contains };
    try {
      const { launchGoogleSignIn } =
        await import("../../src/background/google-auth");
      await expect(launchGoogleSignIn()).rejects.toMatchObject({
        name: "GoogleSignInError",
        code: "permission_required",
      });
      expect(contains).toHaveBeenCalledWith({ permissions: ["identity"] });
    } finally {
      chromeRef.permissions = prevPermissions;
    }
  });
});

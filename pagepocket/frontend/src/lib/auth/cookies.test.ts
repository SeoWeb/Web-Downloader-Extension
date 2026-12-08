import { describe, it, expect, afterEach, vi } from "vitest";

const {
  setAuthCookies,
  clearAuthCookies,
  PP_ACCESS_COOKIE,
  PP_REFRESH_COOKIE,
} = await import("@/lib/auth/cookies");

type CookieCall = {
  name: string;
  value: string;
  opts: {
    expires?: Date;
    maxAge?: number;
    secure?: boolean;
    httpOnly?: boolean;
    sameSite?: string;
    path?: string;
    domain?: string;
  };
};

function collector() {
  const calls: CookieCall[] = [];
  return {
    calls,
    set(name: string, value: string, opts: CookieCall["opts"]) {
      calls.push({ name, value, opts });
    },
  };
}

function cookie(calls: CookieCall[], name: string): CookieCall | undefined {
  return calls.find((c) => c.name === name);
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

describe("cookie names", () => {
  it("use the __Host- prefix so the browser enforces host-only delivery", () => {
    expect(PP_ACCESS_COOKIE).toBe("__Host-pp_access");
    expect(PP_REFRESH_COOKIE).toBe("__Host-pp_refresh");
  });
});

describe("setAuthCookies — session cookie lifetime (D10)", () => {
  it("issues the access cookie with a 30-day lifetime, not the 1h access-token TTL", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));

    const store = collector();
    setAuthCookies(store, { access: "a.token.value", refresh: "r" });

    const access = cookie(store.calls, PP_ACCESS_COOKIE)!;
    const expected = new Date(Date.now() + 30 * 24 * 60 * 60 * 1000);
    expect(access.opts.expires?.getTime()).toBe(expected.getTime());
  });

  it("issues the refresh cookie with the same 30-day lifetime", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));

    const store = collector();
    setAuthCookies(store, { access: "a", refresh: "r" });

    const refresh = cookie(store.calls, PP_REFRESH_COOKIE)!;
    const expected = new Date(Date.now() + 30 * 24 * 60 * 60 * 1000);
    expect(refresh.opts.expires?.getTime()).toBe(expected.getTime());
    expect(refresh.value).toBe("r");
  });

  it("never writes an empty refresh cookie", () => {
    for (const refresh of ["", undefined]) {
      const store = collector();
      setAuthCookies(store, { access: "a", ...(refresh ? { refresh } : {}) });

      expect(cookie(store.calls, PP_ACCESS_COOKIE)).toBeDefined();
      expect(cookie(store.calls, PP_REFRESH_COOKIE)).toBeUndefined();
    }
  });
});

describe("setAuthCookies — __Host- requirements", () => {
  it("is Secure, Path=/, HttpOnly, SameSite=Lax and has NO Domain — even in development", () => {
    vi.stubEnv("NODE_ENV", "development");
    const store = collector();
    setAuthCookies(store, { access: "a", refresh: "r" });

    for (const name of [PP_ACCESS_COOKIE, PP_REFRESH_COOKIE]) {
      const { opts } = cookie(store.calls, name)!;
      expect(opts.secure).toBe(true);
      expect(opts.path).toBe("/");
      expect(opts.httpOnly).toBe(true);
      expect(opts.sameSite).toBe("lax");
      expect(opts).not.toHaveProperty("domain");
    }
  });
});

describe("clearAuthCookies", () => {
  it("expires both host-only cookies immediately (Secure, no Domain)", () => {
    const store = collector();
    clearAuthCookies(store);

    for (const name of [PP_ACCESS_COOKIE, PP_REFRESH_COOKIE]) {
      const { opts } = cookie(store.calls, name)!;
      expect(opts.maxAge).toBe(0);
      expect(opts.secure).toBe(true);
      expect(opts).not.toHaveProperty("domain");
    }
  });

  it("also clears the legacy Domain-scoped cookies with the old attributes", () => {
    const store = collector();
    clearAuthCookies(store);

    for (const name of ["pp_access", "pp_refresh"]) {
      const legacy = cookie(store.calls, name)!;
      expect(legacy.value).toBe("");
      expect(legacy.opts).toEqual({
        path: "/",
        domain: "pagepocket.app",
        maxAge: 0,
      });
    }
  });
});

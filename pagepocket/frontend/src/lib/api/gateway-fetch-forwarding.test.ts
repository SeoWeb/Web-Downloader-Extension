import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

/**
 * Scan test — client-identity-propagation "All fetch sites forward the
 * header": every server-side fetch to the API gateway must send the
 * forwarding headers from `forwardedClientIpHeadersFrom(request.headers)`
 * so the gateway's per-IP limiter keys on the real client instead of
 * collapsing all web traffic into one identity.
 *
 * AST-free source scan over `src/app/api/**` and `src/lib/api/**`:
 *  - `fetch(` / `nativeFetch(` call sites are located textually (tight
 *    paren — the codebase is Prettier-formatted, and comments never contain
 *    call syntax) and their argument span is found by paren balancing.
 *  - A site counts as forwarding when its arguments call
 *    `forwardedClientIpHeadersFrom(...)` directly, OR pass a variable whose
 *    object literal in the same file is built from the helper (the shared
 *    `headers` object in `pp/[...path]/route.ts` and the `init` in
 *    `lib/api/http.ts` are built once and reused by two / one call(s)).
 *
 * Wrapper functions such as `serverFetch(...)` are NOT scan targets: they
 * funnel through `lib/api/http.ts`, which is scanned directly. A new
 * low-level wrapper would have to be added to the scan explicitly.
 */

const SCAN_ROOTS = ["src/app/api", "src/lib/api", "src/lib/auth"];

const HELPER_CALL = /forwardedClientIpHeadersFrom\s*\(/;
const FETCH_CALL = /\b(?:fetch|nativeFetch)\(/g;

/**
 * Tripwire inventory: expected number of gateway fetch call sites per file.
 * When this test fails after adding/removing a gateway fetch, forward the
 * client IP with `forwardedClientIpHeadersFrom(request.headers)` and update
 * this map — deliberately manual so the change cannot happen unnoticed.
 */
const EXPECTED_SITES: Record<string, number> = {
  "src/app/api/auth/google/callback/route.ts": 1,
  "src/app/api/pp/[...path]/route.ts": 2,
  "src/app/api/sc/[token]/[...path]/route.ts": 2,
  "src/app/api/session/forgot/route.ts": 1,
  "src/app/api/session/password/route.ts": 1,
  "src/app/api/session/reset/route.ts": 1,
  // google-only-auth: the password-login POST (and the whole register BFF
  // route) are gone — session keeps the GET probe + DELETE logout fetches.
  "src/app/api/session/route.ts": 2,
  "src/app/api/v1/account/pro/redeem/route.ts": 1,
  "src/app/api/v1/auth/[...path]/route.ts": 1,
  "src/lib/api/http.ts": 1,
  "src/lib/auth/refresh.ts": 1,
};

function listSourceFiles(root: string): string[] {
  const files: string[] = [];
  for (const entry of readdirSync(root, { withFileTypes: true }).sort((a, b) =>
    a.name.localeCompare(b.name),
  )) {
    const full = join(root, entry.name);
    if (entry.isDirectory()) {
      files.push(...listSourceFiles(full));
    } else if (
      /\.(ts|tsx)$/.test(entry.name) &&
      !entry.name.includes(".test.")
    ) {
      files.push(full);
    }
  }
  return files;
}

/** End index of the call whose opening paren sits at `openParen`. */
function callSpanEnd(source: string, openParen: number): number {
  let depth = 0;
  for (let i = openParen; i < source.length; i++) {
    if (source[i] === "(") {
      depth += 1;
    } else if (source[i] === ")") {
      depth -= 1;
      if (depth === 0) return i + 1;
    }
  }
  return source.length;
}

type FetchSite = { line: number; covered: boolean };

/**
 * Names of `const`/`let` variables whose declaration statement (up to the
 * next `;`) builds its object from the forwarding helper — e.g. the shared
 * `headers` object in `pp/[...path]/route.ts` and the `init` in
 * `lib/api/http.ts`. A fetch site passing such a variable is forwarding.
 */
function helperBuiltVarNames(source: string): Set<string> {
  const names = new Set<string>();
  for (const match of source.matchAll(/(?:const|let)\s+([A-Za-z_$][\w$]*)/g)) {
    const name = match[1]!;
    const start = match.index!;
    const end = source.indexOf(";", start);
    const statement =
      end === -1 ? source.slice(start) : source.slice(start, end);
    if (HELPER_CALL.test(statement)) names.add(name);
  }
  return names;
}

function passesHelperBuiltHeaders(
  span: string,
  helperVars: Set<string>,
): boolean {
  for (const name of helperVars) {
    const escaped = name.replace(/\$/g, "\\$");
    if (name === "headers") {
      // `headers,` shorthand into the fetch init (pp/[...path]/route.ts).
      // `headers: { ... }` (an inline literal) must NOT count — an inline
      // object without the helper is exactly the bypass this test exists
      // to catch.
      if (/\bheaders\s*[,}]/.test(span)) return true;
      continue;
    }
    // Any other helper-built variable passed by name (`init as …`).
    if (new RegExp(`\\b${escaped}\\b`).test(span)) return true;
  }
  return false;
}

function scanFile(source: string): FetchSite[] {
  const helperVars = helperBuiltVarNames(source);
  const sites: FetchSite[] = [];
  for (const match of source.matchAll(FETCH_CALL)) {
    const start = match.index!; // matchAll always sets index
    const openParen = start + match[0].length - 1;
    const span = source.slice(start, callSpanEnd(source, openParen));
    const covered =
      HELPER_CALL.test(span) || passesHelperBuiltHeaders(span, helperVars);
    sites.push({
      line: source.slice(0, start).split("\n").length,
      covered,
    });
  }
  return sites;
}

const sitesByFile = new Map<string, FetchSite[]>();
for (const root of SCAN_ROOTS) {
  for (const file of listSourceFiles(root)) {
    const source = readFileSync(file, "utf8");
    const sites = scanFile(source);
    if (sites.length > 0) sitesByFile.set(file, sites);
  }
}

describe("gateway fetch sites forward the client IP", () => {
  it("scans exactly the known gateway fetch sites (tripwire inventory)", () => {
    const found: Record<string, number> = {};
    for (const [file, sites] of sitesByFile) {
      found[file] = sites.length;
    }
    expect(found).toEqual(EXPECTED_SITES);
  });

  it("every gateway fetch site passes forwardedClientIpHeadersFrom-derived headers", () => {
    const uncovered = [...sitesByFile.entries()].flatMap(([file, sites]) =>
      sites
        .filter((site) => !site.covered)
        .map((site) => `${file}:${site.line}`),
    );
    expect(
      uncovered,
      "Gateway fetch site(s) without IP forwarding. Add `headers: forwardedClientIpHeadersFrom(request.headers)` (from @/lib/api/client-ip) to the call, or pass a headers object built from it.",
    ).toEqual([]);
  });
});

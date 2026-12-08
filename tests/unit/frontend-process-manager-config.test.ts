/**
 * Frontend process-manager config checks (task 5.2 / design D5, spec
 * pagepocket-frontend-auth "Refresh Single-Flight Holds Across Server
 * Processes").
 *
 * The BFF's refresh single-flight is a per-process Map: a second Next server
 * process presenting the same refresh token would trip the gateway's
 * refresh-token reuse detection and revoke every token the user owns.
 * Fails when any process-manager config in the repo specifies cluster mode
 * or more than one frontend instance.
 */

import { readFileSync, readdirSync, statSync } from "fs";
import { basename, join, relative } from "path";

// ---------------------------------------------------------------------------
// Paths
// ---------------------------------------------------------------------------

const ROOT = join(__dirname, "..", "..");

/** Never descend into these (build output, dependencies, VCS metadata). */
const SKIP_DIRS = new Set([
  "node_modules",
  ".git",
  "dist",
  "build",
  ".next",
  "out",
  "coverage",
  "logs",
]);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * pm2 file conventions: ecosystem.config.<ext> / ecosystem.<name>.config.<ext>
 * and pm2.json / pm2.<name>.json / pm2.config.<ext>.
 */
function isProcessManagerConfig(name: string): boolean {
  return (
    /^ecosystem(\.[\w-]+)*\.config\.(cjs|mjs|js|ts|json)$/.test(name) ||
    /^pm2(\.[\w-]+)*(\.config)?\.(cjs|mjs|js|ts|json)$/.test(name)
  );
}

function* walk(dir: string): Generator<string> {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const stat = statSync(full);
    if (stat.isDirectory()) {
      if (SKIP_DIRS.has(entry)) continue;
      yield* walk(full);
    } else if (isProcessManagerConfig(basename(full))) {
      yield full;
    }
  }
}

/** Drop comments so prose like "cluster mode is banned" cannot match. */
function stripComments(source: string): string {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^[ \t]*\/\/[^\n]*$/gm, "");
}

type Finding = {
  file: string;
  field: "exec_mode" | "instances";
  value: string;
};

/** Scan a JS/CJS/TS pm2 config for exec_mode / instances assignments. */
function scanJsConfig(source: string, file: string): Finding[] {
  const code = stripComments(source);
  const findings: Finding[] = [];
  const execMode = code.match(/exec_mode\s*:\s*([^,\n}]+)/);
  if (execMode) {
    findings.push({ file, field: "exec_mode", value: execMode[1]!.trim() });
  }
  const instances = code.match(/\binstances\s*:\s*([^,\n}]+)/);
  if (instances) {
    findings.push({ file, field: "instances", value: instances[1]!.trim() });
  }
  return findings;
}

/** Extract app entries from a pm2 JSON config (apps array or single object). */
function jsonApps(source: string): Record<string, unknown>[] {
  let data: unknown;
  try {
    data = JSON.parse(source);
  } catch {
    return [];
  }
  if (Array.isArray(data))
    return data.filter((e) => !!e && typeof e === "object");
  if (data && typeof data === "object" && Array.isArray((data as any).apps)) {
    return (data as { apps: Record<string, unknown>[] }).apps;
  }
  if (data && typeof data === "object")
    return [data as Record<string, unknown>];
  return [];
}

function scanJsonConfig(source: string, file: string): Finding[] {
  return jsonApps(source).flatMap((app) => {
    const findings: Finding[] = [];
    if (typeof app.exec_mode === "string") {
      findings.push({ file, field: "exec_mode", value: app.exec_mode });
    }
    if (app.instances !== undefined) {
      findings.push({ file, field: "instances", value: String(app.instances) });
    }
    return findings;
  });
}

function unquote(value: string): string {
  return value.replace(/^["'`]|["'`]$/g, "").trim();
}

function isForbiddenExecMode(value: string): boolean {
  return unquote(value).toLowerCase() === "cluster";
}

function isForbiddenInstances(value: string): boolean {
  const v = unquote(value);
  if (/^(max|infinity|-1)$/i.test(v)) return true;
  const n = Number(v);
  return Number.isFinite(n) && n > 1;
}

// ---------------------------------------------------------------------------
// Collected data (once per test run)
// ---------------------------------------------------------------------------

const configFiles = [...walk(ROOT)];

const findings = configFiles.flatMap((file) => {
  const source = readFileSync(file, "utf-8");
  return /\.json$/.test(file)
    ? scanJsonConfig(source, file)
    : scanJsConfig(source, file);
});

function violationsFor(
  field: "exec_mode" | "instances",
  forbidden: (value: string) => boolean,
): Finding[] {
  return findings.filter((f) => f.field === field && forbidden(f.value));
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("frontend process-manager config (refresh single-flight, D5)", () => {
  it("actually finds process-manager configs (guard against vacuous pass)", () => {
    const found = configFiles.map((file) => relative(ROOT, file));
    expect(found).toContain("ecosystem.config.cjs");
  });

  it("no config sets pm2 cluster mode", () => {
    const bad = violationsFor("exec_mode", isForbiddenExecMode);
    if (bad.length > 0) {
      const details = bad
        .map((f) => `  - ${relative(ROOT, f.file)}: exec_mode ${f.value}`)
        .join("\n");
      throw new Error(
        "Cluster mode forks multiple Next processes; the refresh " +
          "single-flight is process-local (see ecosystem.config.cjs / D5):\n" +
          details,
      );
    }
  });

  it("no config sets more than one instance", () => {
    const bad = violationsFor("instances", isForbiddenInstances);
    if (bad.length > 0) {
      const details = bad
        .map((f) => `  - ${relative(ROOT, f.file)}: instances ${f.value}`)
        .join("\n");
      throw new Error(
        "More than one Next process would trip refresh-token reuse " +
          "detection and revoke user tokens (see ecosystem.config.cjs / D5):\n" +
          details,
      );
    }
  });
});

/**
 * Leveled logger (D9 / task 10.4).
 *
 * `debug` and `info` are no-ops in production builds: Vite statically
 * replaces `import.meta.env.PROD` with `true`, so the console calls never
 * run. `warn` and `error` always pass through. As a bundle-size backstop,
 * vite.config.ts marks `console.log`/`console.debug` as pure so the
 * production minifier drops any remaining calls whose result is unused.
 *
 * Background modules route diagnostics here instead of calling
 * `console.log` directly.
 */

const isProd = import.meta.env.PROD;

/** Matching signature for the silenced levels (union-compat with the live ones). */
function noop(..._args: unknown[]): void {}

export const logger = {
  /** Verbose diagnostics — silenced in production. */
  debug: isProd ? noop : (...args: unknown[]) => console.debug(...args),
  /** Informational messages — silenced in production. */
  info: isProd ? noop : (...args: unknown[]) => console.info(...args),
  /** Warnings — always emitted. */
  warn: (...args: unknown[]) => console.warn(...args),
  /** Errors — always emitted. */
  error: (...args: unknown[]) => console.error(...args),
};

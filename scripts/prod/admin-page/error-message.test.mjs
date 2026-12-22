// Focused Node test of errorMessageFromBody (harden-admin-grants D5, task 5.4).
// Same pattern as the admin-page harness's test.mjs (node:assert, app.js
// imported as an ES module); zero dependencies, not part of the deployed page.
//
//   node scripts/prod/admin-page/error-message.test.mjs
//
// app.js is copied to a temporary .mjs so Node loads it as an ES module
// regardless of package.json / module-detection settings.
import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = fileURLToPath(new URL(".", import.meta.url));
const dir = mkdtempSync(join(tmpdir(), "admin-page-test-"));
const mod = join(dir, "app.mjs");
copyFileSync(join(here, "app.js"), mod);
const { errorMessageFromBody, ADMIN_GRANT_MISSING_HINT } = await import(
  pathToFileURL(mod).href
);
rmSync(dir, { recursive: true, force: true });

const HINT =
  "admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host";
let n = 0;
const t = (name, fn) => {
  fn();
  n++;
  console.log(`ok  ${name}`);
};

t("hint present: hint + table replace the bare 500 text", () => {
  const body = {
    error: "admin_grant_missing",
    table: "mail_db.email_templates",
    privilege: "SELECT",
    hint: HINT,
  };
  const msg = errorMessageFromBody(JSON.stringify(body), body);
  assert.equal(msg, `${HINT} (table: mail_db.email_templates)`);
  assert.match(msg, /create-admin-db-user\.sh --yes/);
  assert.notEqual(msg, "Internal Server Error");
});

t("marker without hint: constant fallback naming the fix", () => {
  const body = { error: "admin_grant_missing" };
  const msg = errorMessageFromBody(JSON.stringify(body), body);
  assert.equal(ADMIN_GRANT_MISSING_HINT, HINT);
  assert.equal(msg, HINT);
});

t("marker without hint but with table: fallback + table", () => {
  const body = { error: "admin_grant_missing", table: "auth_db.users" };
  assert.equal(errorMessageFromBody("{}", body), `${HINT} (table: auth_db.users)`);
});

t("plain-text 503 unchanged (raw text)", () => {
  assert.equal(
    errorMessageFromBody("mail sending not configured\n", null),
    "mail sending not configured",
  );
});

t("detail string unchanged", () => {
  const body = { detail: "not found" };
  assert.equal(errorMessageFromBody(JSON.stringify(body), body), "not found");
});

t("bare Internal Server Error stays as before", () => {
  assert.equal(errorMessageFromBody("Internal Server Error", null), "Internal Server Error");
});

t("empty body -> null (caller shows the HTTP status)", () => {
  assert.equal(errorMessageFromBody("", null), null);
  assert.equal(errorMessageFromBody(null, null), null);
});

t("raw text truncated at 300 chars as before", () => {
  assert.equal(errorMessageFromBody("x".repeat(400), null).length, 300);
});

console.log(`\n${n} tests passed`);

import { defineConfig } from "vitest/config";

// The browser extension lives at the repo root; the Next.js frontend under
// pagepocket/frontend has its own vitest setup and its own CI job.
export default defineConfig({
  test: {
    globals: true,
    environment: "node",
    setupFiles: ["tests/setup.cjs"],
    include: ["tests/**/*.test.{ts,tsx}", "src/**/*.test.{ts,tsx}"],
    exclude: ["**/node_modules/**", "pagepocket/**", "dist/**"],
  },
  define: {
    // Mirrors tests/vite-env-transform.cjs from the legacy jest setup.
    "import.meta.env.VITE_SERVER_URL": JSON.stringify(
      "https://test-server.example.com",
    ),
    // Pin the cloud-mode build flags so the suite is independent of the
    // developer's gitignored `.env` (CI checkouts don't have one). Without
    // this, IS_PAGEPOCKET_AVAILABLE / IS_GOOGLE_SIGN_IN_AVAILABLE resolve
    // to `true` locally and `false` on CI, silently hiding the
    // PagePocket-gated UI (announcement, toggle, auth banner, Google
    // button) the jsdom suites pin — the tests pass locally but fail
    // deterministically on CI.
    "import.meta.env.VITE_PAGEPOCKET_URL": JSON.stringify(
      "https://test-pagepocket.example.com",
    ),
    "import.meta.env.VITE_GOOGLE_CLIENT_ID": JSON.stringify(
      "test-google-client-id",
    ),
  },
});

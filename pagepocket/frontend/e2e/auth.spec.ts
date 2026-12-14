import { test, expect } from "@playwright/test";

/**
 * Google-only auth (google-only-auth): the password login/registration and
 * forgot/reset flows are gone from the UI, and /migrate redeems one-time
 * migration links. Password-driven e2e scenarios (logout, cookie replay,
 * change password) were removed with it — they cannot authenticate without
 * a real Google round-trip; coverage for those paths now lives in the
 * vitest route units.
 */

test.describe("Login — Google-only", () => {
  test("login page shows the Google CTA and no password form", async ({
    page,
  }) => {
    await page.goto("/login");
    const cta = page.getByRole("link", { name: /continue with google/i });
    await expect(cta).toBeVisible();
    await expect(cta).toHaveAttribute(
      "href",
      /\/api\/auth\/google\/start(\?|$)/,
    );
    await expect(page.locator('input[id="email"]')).toHaveCount(0);
    await expect(page.locator('input[id="password"]')).toHaveCount(0);
    await expect(page.locator('button[type="submit"]')).toHaveCount(0);
    // No register/forgot links, no "or" divider.
    await expect(page.getByRole("link", { name: /sign up/i })).toHaveCount(0);
    await expect(page.getByRole("link", { name: /forgot/i })).toHaveCount(0);
    await expect(page.getByRole("separator")).toHaveCount(0);
  });

  test("the discontinuation + migration note is shown", async ({ page }) => {
    await page.goto("/login");
    await expect(
      page.getByText(/Password sign-in has been discontinued\./),
    ).toBeVisible();
    await expect(
      page.getByText(/Open the migration link you were sent\./),
    ).toBeVisible();
  });

  test("a callback-reported Google error renders the banner", async ({
    page,
  }) => {
    await page.goto("/login?error=google_cancelled");
    await expect(page.getByText("Google sign-in was cancelled.")).toBeVisible();
  });
});

test.describe("Removed password pages redirect", () => {
  test("/register redirects to /login", async ({ page }) => {
    await page.goto("/register");
    await page.waitForURL("**/login**");
    await expect(page).toHaveURL(/\/login/);
    await expect(
      page.getByRole("link", { name: /continue with google/i }),
    ).toBeVisible();
  });

  test("/forgot-password redirects to /login", async ({ page }) => {
    await page.goto("/forgot-password");
    await page.waitForURL("**/login**");
    await expect(page).toHaveURL(/\/login/);
  });

  test("/reset-password redirects to /login (in-flight emails land sanely)", async ({
    page,
  }) => {
    await page.goto("/reset-password");
    await page.waitForURL("**/login**");
    await expect(page).toHaveURL(/\/login/);
  });
});

test.describe("Migrate — one-time migration link redemption", () => {
  test("no token renders the error card", async ({ page }) => {
    await page.goto("/migrate");
    await expect(
      page.getByRole("heading", { name: "Link not valid" }),
    ).toBeVisible();
    await expect(
      page.getByText(/This link is invalid or has expired/),
    ).toBeVisible();
    // No conversion CTA — a broken link must not start an OAuth dance.
    await expect(
      page.getByRole("link", { name: /continue with google/i }),
    ).toHaveCount(0);
  });

  test("a known gateway error detail renders its friendly copy", async ({
    page,
  }) => {
    await page.goto(
      `/migrate?error=${encodeURIComponent("migration link is invalid or expired")}`,
    );
    await expect(
      page.getByRole("heading", { name: "Link not valid" }),
    ).toBeVisible();
    await expect(
      page.getByText(/ask PagePocket support for a new one\./),
    ).toBeVisible();
  });

  test("an unknown gateway detail renders only the generic message", async ({
    page,
  }) => {
    await page.goto(`/migrate?error=${encodeURIComponent("raw technical")}`);
    await expect(
      page.getByText("Something went wrong. Please contact support."),
    ).toBeVisible();
    await expect(page.getByText(/raw technical/)).toHaveCount(0);
  });

  test("a valid token renders the conversion CTA pointing at /start with the token", async ({
    page,
  }) => {
    await page.goto("/migrate?token=mig_e2e-1");
    await expect(
      page.getByRole("heading", { name: "Switch to Google sign-in" }),
    ).toBeVisible();
    await expect(
      page.getByText(/Your account keeps all its data\./),
    ).toBeVisible();
    const cta = page.getByRole("link", { name: /continue with google/i });
    await expect(cta).toBeVisible();
    await expect(cta).toHaveAttribute(
      "href",
      "/api/auth/google/start?token=mig_e2e-1&redirect=%2Fapp",
    );
  });
});

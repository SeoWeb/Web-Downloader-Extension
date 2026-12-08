import { test, expect } from "@playwright/test";

test.describe("Login", () => {
  test("successful login redirects to /app", async ({ page }) => {
    await page.goto("/login");
    await page.fill('input[id="email"]', "e2e@test.pagepocket.app");
    await page.fill('input[id="password"]', "TestPass123!");
    await page.click('button[type="submit"]');

    await page.waitForURL("**/app", { timeout: 10_000 });
    await expect(page).toHaveURL(/\/app$/);
  });

  test("invalid credentials shows error", async ({ page }) => {
    await page.goto("/login");
    await page.fill('input[id="email"]', "e2e@test.pagepocket.app");
    await page.fill('input[id="password"]', "WrongPassword!");
    await page.click('button[type="submit"]');

    await expect(page.getByText(/invalid/i)).toBeVisible({ timeout: 5_000 });
  });
});

test.describe("Register", () => {
  test("register shows a uniform confirmation, then sign-in works", async ({
    page,
  }) => {
    const email = `e2e-${Date.now()}@test.pagepocket.app`;
    await page.goto("/register");
    await page.fill('input[id="name"]', "E2E User");
    await page.fill('input[id="email"]', email);
    await page.fill('input[id="password"]', "NewPass123!");
    await page.fill('input[id="confirmPassword"]', "NewPass123!");
    await page.click('button[type="submit"]');

    await expect(page.getByTestId("register-confirmation")).toBeVisible({
      timeout: 10_000,
    });
    // Register never logs in: continue through the prefilled sign-in link.
    await page.getByRole("link", { name: "Sign in" }).click();
    await page.waitForURL("**/login?email=*");
    await page.fill('input[id="password"]', "NewPass123!");
    await page.click('button[type="submit"]');
    await page.waitForURL("**/app**", { timeout: 10_000 });
  });

  test("an already-registered email shows the identical confirmation", async ({
    page,
  }) => {
    await page.goto("/register");
    await page.fill('input[id="name"]', "Someone Else");
    await page.fill('input[id="email"]', "e2e@test.pagepocket.app");
    await page.fill('input[id="password"]', "NewPass123!");
    await page.fill('input[id="confirmPassword"]', "NewPass123!");
    await page.click('button[type="submit"]');
    await expect(page.getByTestId("register-confirmation")).toBeVisible({
      timeout: 10_000,
    });
    await expect(page.getByText(/already/i)).toHaveCount(0);
  });
});

test.describe("Logout", () => {
  test("logout redirects to /login", async ({ page }) => {
    // Login first
    await page.goto("/login");
    await page.fill('input[id="email"]', "e2e@test.pagepocket.app");
    await page.fill('input[id="password"]', "TestPass123!");
    await page.click('button[type="submit"]');
    await page.waitForURL("**/app", { timeout: 10_000 });

    // Logout via session API
    const res = await page.request.delete("/api/session");
    expect(res.status()).toBe(200);

    // Should redirect to login on next navigation
    await page.goto("/app");
    await page.waitForURL("**/login**", { timeout: 10_000 });
  });

  test("replaying captured cookies after logout fails", async ({
    page,
    context,
    browser,
    baseURL,
  }) => {
    await page.goto("/login");
    await page.fill('input[id="email"]', "e2e@test.pagepocket.app");
    await page.fill('input[id="password"]', "TestPass123!");
    await page.click('button[type="submit"]');
    await page.waitForURL("**/app", { timeout: 10_000 });
    const captured = await context.cookies();

    expect((await page.request.delete("/api/session")).status()).toBe(200);

    const replay = await browser.newContext(baseURL ? { baseURL } : {});
    await replay.addCookies(captured);
    const session = await replay.request.get("/api/session");
    expect(await session.json()).toEqual({ authenticated: false });
    const proxied = await replay.request.get("/api/pp/search?q=x");
    expect(proxied.status()).toBe(401);
    await replay.close();
  });
});

test.describe("Change password", () => {
  async function freshUser(page: import("@playwright/test").Page) {
    const email = `pw-${Date.now()}@test.pagepocket.app`;
    await page.request.post("/api/session/register", {
      data: { name: "PW User", email, password: "OldPass123!" },
    });
    await page.goto("/login");
    await page.fill('input[id="email"]', email);
    await page.fill('input[id="password"]', "OldPass123!");
    await page.click('button[type="submit"]');
    await page.waitForURL("**/app", { timeout: 10_000 });
    return email;
  }

  test("keeps the current device signed in", async ({ page }) => {
    await freshUser(page);
    await page.goto("/app/settings/security");
    await page.fill('input[id="currentPassword"]', "OldPass123!");
    await page.fill('input[id="newPassword"]', "NewPass456!");
    await page.fill('input[id="confirmPassword"]', "NewPass456!");
    await page.click('button[type="submit"]');
    await expect(page.getByText(/password updated/i)).toBeVisible({
      timeout: 10_000,
    });
    const session = await page.request.get("/api/session");
    expect(await session.json()).toEqual({ authenticated: true });
  });

  test("wrong current password shows an inline error without signing out", async ({
    page,
  }) => {
    await freshUser(page);
    await page.goto("/app/settings/security");
    await page.fill('input[id="currentPassword"]', "Wrong-pass-1");
    await page.fill('input[id="newPassword"]', "NewPass456!");
    await page.fill('input[id="confirmPassword"]', "NewPass456!");
    await page.click('button[type="submit"]');
    await expect(page.getByRole("alert")).toBeVisible({ timeout: 10_000 });
    const session = await page.request.get("/api/session");
    expect(await session.json()).toEqual({ authenticated: true });
  });
});

import { test as setup } from "@playwright/test";

const API_BASE = process.env.E2E_API_BASE ?? "http://localhost:8080/api/v1";

setup("seed test user", async ({ request }) => {
  const res = await request.post(`${API_BASE}/auth/register`, {
    data: {
      email: "e2e@test.pagepocket.app",
      password: "TestPass123!",
      name: "E2E User",
    },
    failOnStatusCode: false,
  });

  // Register is non-enumerable: a uniform 202 for new AND existing emails.
  if (res.status() !== 202) {
    throw new Error(
      `Failed to seed test user: ${res.status()} ${await res.text()}`,
    );
  }
});

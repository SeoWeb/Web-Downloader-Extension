import { describe, it, expect } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";

const { default: MigratePage } = await import("./page");

function params(p: Record<string, string> = {}) {
  return Promise.resolve(p);
}

async function renderPage(p: Record<string, string> = {}) {
  return render(await MigratePage({ searchParams: params(p) }));
}

describe("MigratePage — error card", () => {
  it("no token at all: 'Link not valid' + the invalid-or-expired guidance", async () => {
    await renderPage();
    expect(
      screen.getByRole("heading", { name: "Link not valid" }),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "This link is invalid or has expired — ask PagePocket support for a new one.",
      ),
    ).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
    cleanup();
  });

  it.each([
    [
      "migration link is invalid or expired",
      "This link is invalid or has expired — ask PagePocket support for a new one.",
    ],
    [
      "google account is already linked to another account",
      "This Google account is already used by another PagePocket account.",
    ],
    [
      "that email is already in use",
      "Your Google email is already on another PagePocket account — contact support.",
    ],
    [
      "account is already linked to a different Google account",
      "This account is already linked to a different Google account.",
    ],
  ])("maps gateway detail %s to friendly copy", async (detail, friendly) => {
    await renderPage({ error: detail });
    expect(
      screen.getByRole("heading", { name: "Link not valid" }),
    ).toBeTruthy();
    expect(screen.getByText(friendly)).toBeTruthy();
    cleanup();
  });

  it("unknown gateway details render the generic message — raw text is never shown", async () => {
    await renderPage({ error: "psql: relation does not exist" });
    expect(
      screen.getByText("Something went wrong. Please contact support."),
    ).toBeTruthy();
    expect(screen.queryByText(/psql/)).toBeNull();
    cleanup();
  });

  it("an empty ?token= is treated as missing", async () => {
    await renderPage({ token: "   " });
    expect(
      screen.getByRole("heading", { name: "Link not valid" }),
    ).toBeTruthy();
    cleanup();
  });

  it("an error param wins over a token present in the URL", async () => {
    await renderPage({ token: "tok", error: "that email is already in use" });
    expect(
      screen.getByRole("heading", { name: "Link not valid" }),
    ).toBeTruthy();
    expect(screen.queryByRole("link", { name: /google/i })).toBeNull();
    cleanup();
  });
});

describe("MigratePage — valid token: conversion card", () => {
  it("renders the explanation copy and the Google CTA with token + redirect encoded into /start", async () => {
    await renderPage({ token: "mig_abc-123" });
    expect(
      screen.getByRole("heading", { name: "Switch to Google sign-in" }),
    ).toBeTruthy();
    expect(screen.getByText(/Your account keeps all its data\./)).toBeTruthy();
    expect(
      screen.getByText(/it will be updated to your Google email\./),
    ).toBeTruthy();

    const cta = screen.getByRole("link", { name: /continue with google/i });
    expect(cta.getAttribute("href")).toBe(
      `/api/auth/google/start?token=${encodeURIComponent("mig_abc-123")}&redirect=%2Fapp`,
    );
    cleanup();
  });

  it("URL-encodes unusual-but-valid token characters into the /start href", async () => {
    await renderPage({ token: "a.b_c-d" });
    const cta = screen.getByRole("link", { name: /continue with google/i });
    expect(cta.getAttribute("href")).toBe(
      "/api/auth/google/start?token=a.b_c-d&redirect=%2Fapp",
    );
    cleanup();
  });
});

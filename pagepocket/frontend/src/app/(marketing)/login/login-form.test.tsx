import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";

const searchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useSearchParams: () => searchParams,
}));

const { default: LoginForm } = await import("./login-form");

function renderForm(googleEnabled = true) {
  return render(<LoginForm googleEnabled={googleEnabled} />);
}

beforeEach(() => {
  // Shared instance across tests — drop keys set by earlier cases.
  for (const key of [...searchParams.keys()]) searchParams.delete(key);
});

afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe("LoginForm — Google-only (google-only-auth)", () => {
  it("renders the Google button as the primary action, no password form", () => {
    renderForm();
    const cta = screen.getByRole("link", { name: /continue with google/i });
    expect(cta.getAttribute("href")).toBe("/api/auth/google/start");
    // The password form is gone — no email/password inputs, no submit.
    expect(screen.queryByLabelText(/email/i)).toBeNull();
    expect(screen.queryByLabelText(/password/i)).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    // No second method, no divider, no register/forgot links.
    expect(screen.queryByRole("separator")).toBeNull();
    expect(screen.queryByRole("link", { name: /sign up/i })).toBeNull();
    expect(screen.queryByRole("link", { name: /forgot/i })).toBeNull();
  });

  it("threads a sanitized ?redirect= into the /start href", () => {
    window.history.replaceState(null, "", "/login?redirect=%2Fapp%2Fsettings");
    searchParams.set("redirect", "/app/settings");
    renderForm();
    expect(
      screen
        .getByRole("link", { name: /continue with google/i })
        .getAttribute("href"),
    ).toBe(
      `/api/auth/google/start?redirect=${encodeURIComponent("/app/settings")}`,
    );
  });

  it("shows the muted discontinuation + migration note", () => {
    renderForm();
    expect(
      screen.getByText(/Password sign-in has been discontinued\./),
    ).toBeTruthy();
    expect(
      screen.getByText(/Open the migration link you were sent\./),
    ).toBeTruthy();
  });

  it("surfaces callback-reported Google errors", () => {
    window.history.replaceState(null, "", "/login?error=google_cancelled");
    searchParams.set("error", "google_cancelled");
    renderForm();
    expect(screen.getByText("Google sign-in was cancelled.")).toBeTruthy();
  });

  it("feature off: no Google button, note still explains the state", () => {
    renderForm(false);
    expect(screen.queryByRole("link")).toBeNull();
    expect(
      screen.getByText(/Password sign-in has been discontinued\./),
    ).toBeTruthy();
  });
});

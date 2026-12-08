import { describe, it, expect, vi, afterEach } from "vitest";
import {
  render,
  screen,
  cleanup,
  waitFor,
  fireEvent,
} from "@testing-library/react";

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ push: vi.fn() }),
}));
vi.mock("@/components/marketing/google-button", () => ({
  GoogleButton: () => null,
  OAuthDivider: () => null,
}));

const { default: RegisterForm } = await import("./register-form");

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function submit(status: number) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(new Response(JSON.stringify({}), { status })),
  );
  const { container } = render(<RegisterForm googleEnabled={false} />);
  fireEvent.change(container.querySelector("#name")!, {
    target: { value: "Jane" },
  });
  fireEvent.change(container.querySelector("#email")!, {
    target: { value: "jane@example.com" },
  });
  fireEvent.change(container.querySelector("#password")!, {
    target: { value: "secret-1234" },
  });
  fireEvent.change(container.querySelector("#confirmPassword")!, {
    target: { value: "secret-1234" },
  });
  fireEvent.click(screen.getByRole("button", { name: /create account/i }));
}

describe("RegisterForm uniform outcome", () => {
  it("any 202 shows the same confirmation with a prefilled sign-in link", async () => {
    await submit(202);
    const panel = await screen.findByTestId("register-confirmation");
    expect(panel.textContent).toMatch(/if this email is new/i);
    expect(
      screen.getByRole("link", { name: "Sign in" }).getAttribute("href"),
    ).toBe("/login?email=jane%40example.com");
    expect(screen.queryByText(/already/i)).toBeNull();
  });

  it("a 409 is no longer special-cased: it is a plain error, never 'already exists'", async () => {
    await submit(409);
    await waitFor(() =>
      expect(screen.getByText("Something went wrong")).toBeTruthy(),
    );
    expect(screen.queryByText(/already exists/i)).toBeNull();
  });
});

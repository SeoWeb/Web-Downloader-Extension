import { StrictMode } from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

// The expiry renders through date-fns — pin the timezone so the assertion
// ("January 13th, 2027") holds wherever CI runs.
process.env.TZ = "UTC";

// RedeemForm reads ?token= through useSearchParams; a module-level holder
// lets each test pick the query without remounting the router provider.
const searchParams: { value: URLSearchParams } = {
  value: new URLSearchParams(),
};
vi.mock("next/navigation", () => ({
  useSearchParams: () => searchParams.value,
}));

const fetchMock = vi.fn();

beforeEach(() => {
  searchParams.value = new URLSearchParams({ token: "tok_valid" });
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

// The gateway's exact contracts (api-gateway/routers/account.py).
const SUCCESS_BODY = {
  plan: "pro",
  plan_expires_at: "2027-01-13T12:34:56+00:00",
  user_email: "someone@example.com",
};

function jsonError(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** Deferred fetch resolution so the loading state is observable. */
function pendingResponse(): {
  promise: Promise<Response>;
  resolve: (response: Response) => void;
} {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function renderForm() {
  const { default: RedeemForm } = await import("./redeem-form");
  // StrictMode on purpose: its double-invoked effects are exactly what the
  // firedRef guard must survive (dev builds, Next 13.5+ default).
  return render(
    <StrictMode>
      <RedeemForm />
    </StrictMode>,
  );
}

describe("RedeemForm (pro-gift-links)", () => {
  it("auto-POSTs the token exactly once (StrictMode-safe) and renders the success card", async () => {
    const { promise, resolve } = pendingResponse();
    fetchMock.mockReturnValueOnce(promise);

    await renderForm();

    // Loading copy is visible while the one POST is in flight.
    expect(screen.getByText("Activating your free month…")).toBeInTheDocument();

    resolve(new Response(JSON.stringify(SUCCESS_BODY), { status: 200 }));

    expect(
      await screen.findByText("Your free month of PagePocket Pro is active"),
    ).toBeInTheDocument();

    // Exactly one POST despite StrictMode's double-invoked effect.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe("/api/v1/account/pro/redeem");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(init?.body as string)).toEqual({ token: "tok_valid" });

    // Success details: formatted expiry, gift email, post-activation nudge.
    expect(
      screen.getByText("Pro until January 13th, 2027"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Activated for someone@example.com"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Sign in with Google to start using/),
    ).toBeInTheDocument();

    const googleLink = screen.getByRole("link", {
      name: /Continue with Google/,
    });
    // The component builds the href with encodeURIComponent (mirrors the
    // migrate page), so the redirect value appears URL-encoded.
    expect(googleLink).toHaveAttribute(
      "href",
      `/api/auth/google/start?redirect=${encodeURIComponent("/app")}`,
    );
  });

  it("maps the gateway's constant 400 to the friendly invalid-link copy", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonError(400, {
        detail: {
          detail: "pro grant link is invalid or expired",
          api_version: "v1",
        },
      }),
    );

    await renderForm();

    expect(
      await screen.findByText(
        "This link is invalid, has already been used, or has expired.",
      ),
    ).toBeInTheDocument();
    // Raw error JSON never reaches the screen.
    expect(screen.queryByText(/pro grant link/)).not.toBeInTheDocument();

    const backLink = screen.getByRole("link", { name: "Back to PagePocket" });
    expect(backLink).toHaveAttribute("href", "/");

    // A dead token never offers a retry — the link is spent.
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
  });

  it("shows the network-failure copy and retries only on the explicit button", async () => {
    const user = userEvent.setup();
    fetchMock
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(
        new Response(JSON.stringify(SUCCESS_BODY), { status: 200 }),
      );

    await renderForm();

    expect(
      await screen.findByText(
        "Something went wrong — try reloading this page.",
      ),
    ).toBeInTheDocument();
    // No automatic re-fire while the error card sits there.
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Try again" }));

    // Explicit retry succeeds → success card replaces the error.
    expect(
      await screen.findByText("Your free month of PagePocket Pro is active"),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(JSON.parse(fetchMock.mock.calls[1]?.[1]?.body as string)).toEqual({
      token: "tok_valid",
    });
  });

  it("renders the invalid-link copy without firing any request when ?token= is missing", async () => {
    searchParams.value = new URLSearchParams();

    await renderForm();

    expect(
      await screen.findByText(
        "This link is invalid, has already been used, or has expired.",
      ),
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

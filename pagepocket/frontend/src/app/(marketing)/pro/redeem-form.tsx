"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { format } from "date-fns";
import { Check, Loader2 } from "lucide-react";
import { GoogleButton } from "@/components/marketing/google-button";
import { Button } from "@/components/ui/button";
import { ProRedemptionSchema, type ProRedemption } from "@/lib/api/schemas";

/**
 * Gift-link redemption (pro-gift-links): reads ?token=, auto-POSTs it to
 * the /api/v1/account/pro/redeem proxy EXACTLY ONCE on mount and renders
 * the outcome. The POST (not a GET) is what consumes the single-use link —
 * email scanners that prefetch URLs never run JS, so they can't burn it.
 * The firedRef guard keeps StrictMode's double-invoked effects (and any
 * re-render of the effect) from firing a second redemption; a genuinely
 * re-opened link after success is answered by the gateway's one constant
 * 400 and reads as the invalid-link card below.
 *
 * Mirrors the migrate page's error mapping discipline: the gateway's 400
 * `detail` is a fixed contract with exactly one meaning, so it is mapped to
 * friendly copy — raw error JSON never reaches the screen.
 */

/** The gateway's ONE constant dead-token detail → its friendly copy. */
const INVALID_LINK_COPY =
  "This link is invalid, has already been used, or has expired.";

/** Transport/upstream failure — distinct copy, retry on user action only. */
const NETWORK_ERROR_COPY = "Something went wrong — try reloading this page.";

/** Post-sign-in nudge (activates instantly; a live session needs a refresh). */
const SIGN_IN_HINT =
  "Sign in with Google to start using your extra storage — if you were already signed in, sign out and back in so it takes effect immediately.";

const GOOGLE_START_HREF = `/api/auth/google/start?redirect=${encodeURIComponent("/app")}`;

type RedeemState =
  | { kind: "loading" }
  | { kind: "success"; redemption: ProRedemption }
  | { kind: "invalid" }
  | { kind: "error" };

/** RFC3339 (+00:00) expiry → "January 13th, 2027"; falls back to the raw string. */
function formatExpiry(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : format(date, "PPP");
}

export default function RedeemForm() {
  const searchParams = useSearchParams();
  const token = searchParams.get("token")?.trim() || null;

  const [state, setState] = useState<RedeemState>({ kind: "loading" });

  const redeem = useCallback(async (value: string) => {
    setState({ kind: "loading" });
    try {
      const response = await fetch("/api/v1/account/pro/redeem", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: value }),
      });
      // One constant 400 for every dead-token mode (unknown / expired /
      // already used) — never rendered raw, always the friendly copy.
      if (response.status === 400) {
        setState({ kind: "invalid" });
        return;
      }
      // 5xx and friends are transient — the link may be untouched, so an
      // explicit retry is allowed (never automatic).
      if (!response.ok) {
        setState({ kind: "error" });
        return;
      }
      const redemption = ProRedemptionSchema.parse(await response.json());
      setState({ kind: "success", redemption });
    } catch {
      // fetch rejection (offline) or a contract-breaking body.
      setState({ kind: "error" });
    }
  }, []);

  // Auto-redeem exactly once per mount: the ref guard survives StrictMode's
  // mount → unmount → remount simulation (the instance keeps its refs), so
  // the effect body runs but redemption fires a single POST.
  const firedRef = useRef(false);
  useEffect(() => {
    if (firedRef.current) return;
    firedRef.current = true;
    // A missing/mangled token can't be redeemed — same guidance as a dead
    // link, and no request is fired at all.
    if (!token) {
      setState({ kind: "invalid" });
      return;
    }
    void redeem(token);
  }, [token, redeem]);

  if (state.kind === "success") {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div className="w-full max-w-sm space-y-6">
          <div className="space-y-4 text-center">
            <div className="mx-auto flex size-12 items-center justify-center rounded-full bg-emerald-500/10">
              <Check className="size-6 text-emerald-500" />
            </div>
            <h1 className="text-2xl font-semibold">
              Your free month of PagePocket Pro is active
            </h1>
          </div>

          <div className="space-y-1 text-center">
            <p className="text-sm font-medium">
              Pro until {formatExpiry(state.redemption.plan_expires_at)}
            </p>
            <p className="text-muted-foreground text-sm">
              Activated for {state.redemption.user_email}
            </p>
          </div>

          <div className="space-y-4">
            <p className="text-muted-foreground text-center text-sm">
              {SIGN_IN_HINT}
            </p>
            <GoogleButton href={GOOGLE_START_HREF} />
          </div>
        </div>
      </div>
    );
  }

  if (state.kind === "invalid") {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div className="w-full max-w-sm space-y-4 text-center">
          <h1 className="text-xl font-semibold">Link not valid</h1>
          <p className="text-muted-foreground text-sm">{INVALID_LINK_COPY}</p>
          <Button
            variant="outline"
            size="lg"
            className="w-full"
            render={<Link href="/" />}
          >
            Back to PagePocket
          </Button>
        </div>
      </div>
    );
  }

  if (state.kind === "error") {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div className="w-full max-w-sm space-y-4 text-center">
          <h1 className="text-xl font-semibold">Something went wrong</h1>
          <p className="text-muted-foreground text-sm">{NETWORK_ERROR_COPY}</p>
          {/* Retry is EXPLICIT only: a single-use link must never be
              re-posted by an effect re-run. (Retrying a consumed link is
              safe — it answers the constant 400 and lands on the invalid
              card.) */}
          {token && (
            <Button
              size="lg"
              className="w-full"
              onClick={() => void redeem(token)}
            >
              Try again
            </Button>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
      <div className="text-muted-foreground flex items-center gap-2">
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        <p className="text-sm">Activating your free month…</p>
      </div>
    </div>
  );
}

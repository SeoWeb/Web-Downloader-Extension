import { Suspense } from "react";
import type { Metadata } from "next";
import RedeemForm from "./redeem-form";

/**
 * Gift-link redemption page (pro-gift-links). The admin service mints
 * links of the shape https://app.pagepocket.app/pro?token=…; opening one
 * POSTs the token to the gateway (exactly once, client-side) which
 * atomically activates 30 days of Pro — no sign-in required to redeem.
 * Mirrors the migrate page: a minimal, centered marketing card, never any
 * app chrome.
 */

// og:image / twitter:image inherit from the root layout (og:title /
// og:description resolve from these); the marketing analytics/beacon and
// footer chrome come from the (marketing) layout. /pro is deliberately NOT
// in MARKETING_ROUTES: like /migrate, it is a personal transactional URL
// (its interesting state only exists with a token in the query).
export const metadata: Metadata = {
  metadataBase: new URL("https://pagepocket.app"),
  // absolute: the root layout template ("%s · PagePocket") would otherwise
  // double the brand ("… — PagePocket · PagePocket").
  title: { absolute: "Your free month of PagePocket Pro — PagePocket" },
  description:
    "You've been gifted a free month of PagePocket Pro. Open your gift link to activate it instantly — no sign-in needed.",
  alternates: {
    canonical: "/pro",
  },
};

export default function ProPage() {
  return (
    <Suspense>
      <RedeemForm />
    </Suspense>
  );
}

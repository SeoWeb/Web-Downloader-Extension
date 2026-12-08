"use client";

import { useEffect, useState } from "react";
import {
  NOTICE_PASSWORD_LOGIN_REMOVED,
  consumeNoticeCookie,
} from "@/lib/auth/notice";

/**
 * One-time notice shown after a Google sign-in that removed an unverified
 * password login (pre-account-takeover guard). Read-once: the cookie is
 * deleted the moment it is shown.
 */
export function SecurityNotice() {
  const [visible, setVisible] = useState(false);

  useEffect(() => {
    if (consumeNoticeCookie(document) === NOTICE_PASSWORD_LOGIN_REMOVED) {
      setVisible(true);
    }
  }, []);

  if (!visible) return null;
  return (
    <div
      role="status"
      className="border-b border-yellow-300 bg-yellow-50 px-4 py-2 text-sm text-yellow-900"
    >
      <div className="flex items-start justify-between gap-4">
        <p>
          You signed in with Google. This account&apos;s earlier password
          sign-in was removed and other sessions were signed out because the
          email had never been verified. Use &ldquo;Forgot password&rdquo; if
          you want a new password, and check your inbox for a security notice.
        </p>
        <button
          type="button"
          className="shrink-0 underline"
          onClick={() => setVisible(false)}
        >
          Dismiss
        </button>
      </div>
    </div>
  );
}

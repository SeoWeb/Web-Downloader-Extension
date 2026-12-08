import { create } from "zustand";
import { subscribeWithSelector } from "zustand/middleware";
import type { PagePocketUser } from "../types/authTypes";
import {
  PAGEPOCKET_AUTH_PERSISTED_KEY,
  PAGEPOCKET_AUTH_STORAGE_KEY,
  PAGEPOCKET_CLOUD_ENABLED_KEY,
} from "../types/authTypes";
import { pagepocketClient } from "../background/pagepocket-client";
import {
  GoogleSignInError,
  type GoogleSignInErrorCode,
} from "../background/google-auth";
import { sendMessageToBackground } from "../client/message";
import { messageActions } from "../common/message";
import {
  linkCloudAccount,
  clearCloudBinding,
  clearServerBinding,
  restoreCloudBindingFromLocal,
} from "../background/cloud-binding";

interface PagePocketState {
  // State
  cloudStorageEnabled: boolean;
  isAuthenticated: boolean | undefined;
  authUser: PagePocketUser | null;
  isAuthLoading: boolean;
  /**
   * (extension-upgrade-cloud-mode-ux D1 / task 1.2) True when auth
   * initialization failed with a TRANSIENT error (network, timeout, 429,
   * 5xx) — PagePocket could not be reached, so the sign-in state is
   * unknown but the download form must stay usable (ZIP-only downloads).
   * A 400/401 (definitive) does NOT set it.
   */
  authUnreachable: boolean;
  /**
   * The in-flight initializeFromStorage promise (null when idle). Exposed
   * so callers — e.g. onClickStartDownload's 5 s deadline — can await the
   * pending resolution instead of duplicating the single-flight guard.
   */
  authInitPromise: Promise<void> | null;

  // Actions
  setCloudStorageEnabled: (enabled: boolean) => void;
  login: (
    email: string,
    password: string,
    keepSignedIn: boolean,
  ) => Promise<void>;
  register: (
    email: string,
    password: string,
    name: string,
    keepSignedIn: boolean,
  ) => Promise<void>;
  /** easier-auth D4: passwordless Google sign-in (task 3.5). */
  googleLogin: (keepSignedIn: boolean) => Promise<void>;
  logout: () => Promise<void>;
  initializeFromStorage: () => Promise<void>;
  /**
   * (task 1.2) Clear the `authUnreachable` banner state and re-run auth
   * initialization (used by the Filter's amber Retry button).
   */
  retryAuthInit: () => Promise<void>;
}

// (extension-upgrade-cloud-mode-ux D8 / task 9.2) Single-flight guard for
// googleLogin, per panel. The store module is instantiated per extension
// context (each side panel has its own), so a module-level guard is exactly
// "per panel": while one Google flow is in flight, later googleLogin calls
// join it instead of launching a second one that would overwrite the first
// flow's pending-auth record. Concurrency across panels is handled by the
// background's per-state flow keys (task 9.1).
let googleLoginPromise: Promise<void> | null = null;

export const usePagePocketStore = create<PagePocketState>()(
  subscribeWithSelector((set, get) => ({
    cloudStorageEnabled: false,
    isAuthenticated: undefined,
    authUser: null,
    isAuthLoading: false,
    authUnreachable: false,
    authInitPromise: null,

    setCloudStorageEnabled: (enabled) => {
      set({ cloudStorageEnabled: enabled });
      // (extension-upgrade-cloud-mode-ux D5 / task 6.1) The toggle is a
      // user PREFERENCE, not auth state — it belongs on disk so it
      // survives browser restarts and keeps cloud saving enabled for
      // keep-signed-in users. This supersedes the D11 session-only move
      // for this key; auth stays in chrome.storage.session.
      chrome.storage.local
        .set({ [PAGEPOCKET_CLOUD_ENABLED_KEY]: enabled })
        .catch((err) => {
          console.warn("Failed to persist cloud storage toggle:", err);
        });
    },

    login: async (email, password, keepSignedIn) => {
      set({ isAuthLoading: true });
      try {
        // easier-auth D2: the checkbox choice decides whether this session
        // is persisted to chrome.storage.local (client storage layer).
        const authState = await pagepocketClient.login(
          email,
          password,
          keepSignedIn,
        );
        // Task 6.5 / D4: bind the PagePocket identity to the download server
        // (POST /api/v1/cloud/link). Best-effort and non-blocking — a slow or
        // unreachable monolith must never fail the login itself; the lazy
        // ensureCloudBinding() on the next cloud download covers transient
        // failures. ensureApiKey runs inside the link call, so "login without
        // a server API key yet" registers first, then binds.
        linkCloudAccount(authState.accessToken).catch((err) => {
          console.warn("[CloudBinding] link after login failed:", err);
        });
        set({
          isAuthenticated: true,
          authUser: authState.user,
          isAuthLoading: false,
        });
      } catch (err) {
        set({ isAuthLoading: false });
        throw err;
      }
    },

    register: async (email, password, name, keepSignedIn) => {
      set({ isAuthLoading: true });
      try {
        // easier-auth D2: same keep-signed-in semantics as login.
        const authState = await pagepocketClient.register(
          email,
          password,
          name,
          keepSignedIn,
        );
        // Task 6.5 / D4: same binding flow as login (registration on the
        // PagePocket side returns a fresh auth state).
        linkCloudAccount(authState.accessToken).catch((err) => {
          console.warn("[CloudBinding] link after register failed:", err);
        });
        set({
          isAuthenticated: true,
          authUser: authState.user,
          isAuthLoading: false,
        });
      } catch (err) {
        set({ isAuthLoading: false });
        throw err;
      }
    },

    /**
     * easier-auth D4/D7 (task 3.5): passwordless sign-in. The PKCE
     * launchWebAuthFlow is owned by the BACKGROUND service worker
     * (google-sign-in-via-background): chrome.identity is unreliable from
     * a side panel across Chrome builds, so the panel sends the
     * GOOGLE_SIGN_IN message instead of calling chrome.identity directly.
     * The flow's result (or the structured {googleSignInError: code}
     * failure reply) is exchanged via POST /api/v1/auth/google, and the
     * action finishes through the exact same post-auth path as password
     * login — saveAuth (session storage + opt-in keep-signed-in mirror)
     * and the fire-and-forget cloud binding.
     */
    googleLogin: (keepSignedIn) => {
      // (D8 / task 9.2) Single-flight per panel: while a flow is in flight,
      // later callers receive the SAME promise instead of launching a
      // second flow (which would overwrite the first's pending record).
      if (googleLoginPromise) return googleLoginPromise;
      const promise = (async () => {
        set({ isAuthLoading: true });
        try {
          const reply = await sendMessageToBackground(
            messageActions.GOOGLE_SIGN_IN,
            {},
          );
          if (reply?.googleSignInError) {
            // Re-raise the structured reply as the typed error so the
            // instanceof mapping in PagePocketAuth keeps working — a thrown
            // Error would have been flattened to a string by the channel.
            throw new GoogleSignInError(
              reply.googleSignInError as GoogleSignInErrorCode,
            );
          }
          const { code, codeVerifier, redirectUri } = reply;
          const authState = await pagepocketClient.googleLogin(
            { code, code_verifier: codeVerifier, redirect_uri: redirectUri },
            keepSignedIn,
          );
          // Task 6.5 / D4: same binding flow as login.
          linkCloudAccount(authState.accessToken).catch((err) => {
            console.warn("[CloudBinding] link after Google login failed:", err);
          });
          set({
            isAuthenticated: true,
            authUser: authState.user,
            isAuthLoading: false,
          });
        } catch (err) {
          set({ isAuthLoading: false });
          throw err;
        }
      })();
      googleLoginPromise = promise;
      // The guard is only for the IN-FLIGHT window — a settled flow
      // (success or failure) must never swallow the next deliberate
      // attempt. The extra catch marks the cleanup chain handled; the
      // original callers still see the rejection through `promise`.
      void promise
        .finally(() => {
          if (googleLoginPromise === promise) googleLoginPromise = null;
        })
        .catch(() => {
          // Rejection is handled by the original awaiting callers.
        });
      return promise;
    },

    logout: async () => {
      try {
        await pagepocketClient.logout();
      } catch {
        // Clear local state even if server logout fails
      }
      // Task 6.5: the binding belongs to the logged-in identity — drop it so
      // a re-login with a different account re-binds instead of sending a
      // stale bound id.
      await clearCloudBinding();
      // close-cloud-lifecycle-gaps D1: also unbind the identity on the
      // server's client row (DELETE /api/v1/cloud/link) so a logout ends the
      // binding, not just the local session state. Fire-and-forget — logout
      // must never block or fail on the monolith being unreachable;
      // clearServerBinding already logs and swallows its own errors.
      void clearServerBinding().catch((err) => {
        console.warn("[CloudBinding] server unbind after logout failed:", err);
      });
      set({ isAuthenticated: false, authUser: null });
    },

    initializeFromStorage: () => {
      // Single-flight: SidePanel and PagePocketAnnouncement each mount
      // usePagePocket(), and every mount called this action. Two concurrent
      // runs used to refresh with the SAME refresh token twice (backend
      // reuse detection revoked the token family → logged out after every
      // restart); the panel-side single-flight guard AND the worker-side
      // refresh mutex now both prevent that. Share one in-flight promise,
      // cleared in finally so a later mount re-initializes. The promise is
      // exposed on the store (authInitPromise) so callers such as
      // onClickStartDownload's 5 s deadline can await it.
      const inFlight = get().authInitPromise;
      if (inFlight) return inFlight;
      const promise = (async () => {
        let enabled = false;
        let authenticated = false;
        let user: PagePocketUser | null = null;
        // (D1 / task 1.2) Set when the worker reports a TRANSIENT error
        // (network, timeout, 429, 5xx) — the sign-in state stays unknown
        // instead of resolving to `false`, and `authUnreachable` keeps the
        // download form in front.
        let transientFailure = false;
        try {
          // (§6.1) The toggle lives in chrome.storage.local; auth stays
          // session-only. Chrome clears chrome.storage.session on every
          // extension update/reload, so a pre-§6 session-only toggle can
          // never survive into this build — there is nothing to migrate.
          // Instead, the first run with no stored preference defaults by
          // sign-in history: a user who kept themselves signed in (a
          // persisted keep-signed-in record exists) gets cloud saving ON,
          // everyone else OFF. The default is persisted so it is decided
          // once and the user's later choice always wins.
          const [localResult, sessionResult] = await Promise.all([
            chrome.storage.local.get([
              PAGEPOCKET_CLOUD_ENABLED_KEY,
              PAGEPOCKET_AUTH_PERSISTED_KEY,
            ]),
            chrome.storage.session.get(PAGEPOCKET_AUTH_STORAGE_KEY),
          ]);

          const localToggle = localResult[PAGEPOCKET_CLOUD_ENABLED_KEY] as
            | boolean
            | undefined;
          if (localToggle === undefined) {
            enabled = !!localResult[PAGEPOCKET_AUTH_PERSISTED_KEY];
            if (enabled) {
              await chrome.storage.local.set({
                [PAGEPOCKET_CLOUD_ENABLED_KEY]: true,
              });
            }
          } else {
            enabled = localToggle;
          }

          const auth = sessionResult[PAGEPOCKET_AUTH_STORAGE_KEY] as {
            user?: PagePocketUser;
            expiresAt?: number;
          } | null;

          if (auth?.user) {
            // Check if access token is still valid (with small buffer)
            const tokenValid =
              auth.expiresAt && Date.now() < auth.expiresAt * 1000 - 60_000;
            if (tokenValid) {
              authenticated = true;
              user = auth.user;
            } else {
              // (extension-auth-and-queue-reliability D1 / task 1.2) The
              // access token expired — ask the SERVICE WORKER (the single
              // refresh owner) for a fresh token. The panel never calls
              // /api/v1/auth/refresh itself; the structured reply is
              // {accessToken, expiresAt, user} | {error: "auth"|"transient"}.
              const reply = await sendMessageToBackground(
                messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
                { forceRefresh: true },
              );
              if (typeof reply?.accessToken === "string") {
                authenticated = true;
                user = reply.user ?? auth.user;
              } else if (
                reply?.error === "transient" ||
                reply?.error === "forbidden"
              ) {
                // ("forbidden" = the sender guard refused this context; the
                // session state is unknown, NOT signed out.)
                // (D3 / task 2.4) Network/429/5xx — the worker kept every
                // stored token; do NOT show the login form.
                transientFailure = true;
              }
              // reply.error === "auth" → definitive (HTTP 400/401 from
              // /auth/refresh): the worker already cleared session +
              // persisted storage, so this stays a plain sign-out below.
            }
          } else {
            // (extension-auth-and-queue-reliability D1 / task 1.3) Session
            // store empty — a keep-signed-in session may be persisted on
            // disk. The RESTORE also runs in the service worker (it
            // hydrates chrome.storage.local and refreshes inside the
            // single-flight mutex), so the panel never presents a refresh
            // token. On a definitive failure the worker cleared BOTH
            // storage areas (D3: only HTTP 400/401 clear — a transient
            // failure keeps every token for the banner's Retry).
            const reply = await sendMessageToBackground(
              messageActions.PAGEPOCKET_GET_ACCESS_TOKEN,
              {},
            );
            if (typeof reply?.accessToken === "string") {
              authenticated = true;
              user = reply.user ?? null;
              // D8: bring the mirrored cloud binding back into session
              // storage alongside the restored refresh token.
              await restoreCloudBindingFromLocal();
            } else if (
              reply?.error === "transient" ||
              reply?.error === "forbidden"
            ) {
              // "forbidden" = the sender guard refused this context. That is
              // NOT a sign-out: keep the cloud binding and the unknown state.
              transientFailure = true;
            } else if (reply?.error === "auth") {
              // Definitive "nothing to restore" / refresh rejected — drop
              // the stale binding. Never on a network blip or a refusal.
              await clearCloudBinding();
            }
          }

          if (transientFailure) {
            set({
              cloudStorageEnabled: enabled,
              authUnreachable: true,
              isAuthenticated: undefined,
              authUser: null,
            });
          } else {
            set({
              cloudStorageEnabled: enabled,
              isAuthenticated: authenticated,
              authUser: user,
            });
          }
        } catch (err) {
          // (D3 / task 2.4) A rejection here is a message-channel /
          // infrastructure failure — the worker itself classifies auth vs
          // transient in its structured reply and never throws. Treat it
          // as transient so a hiccup never destroys the session or shows
          // the login form.
          console.warn("[PagePocketStore] auth init failed:", err);
          set({
            cloudStorageEnabled: enabled,
            authUnreachable: true,
            isAuthenticated: undefined,
            authUser: null,
          });
        } finally {
          set({ authInitPromise: null });
        }
      })();
      set({ authInitPromise: promise });
      return promise;
    },

    retryAuthInit: async () => {
      // (D1 / task 1.2) The banner's Retry: clear the unreachable flag and
      // re-run initialization. If an init is somehow still in flight, the
      // single-flight guard joins it (its outcome re-decides the flag).
      set({ authUnreachable: false });
      await get().initializeFromStorage();
    },
  })),
);

// Cross-tab sync via chrome.storage.onChanged
if (typeof chrome !== "undefined" && chrome.storage) {
  chrome.storage.onChanged.addListener((changes, areaName) => {
    // (§6.1) The toggle lives in chrome.storage.local; auth stays
    // session-scoped. Each key is synced from its own area.
    if (areaName === "local" && changes[PAGEPOCKET_CLOUD_ENABLED_KEY]) {
      const enabled = changes[PAGEPOCKET_CLOUD_ENABLED_KEY].newValue as boolean;
      usePagePocketStore.setState({ cloudStorageEnabled: enabled });
    }

    if (areaName === "session" && changes[PAGEPOCKET_AUTH_STORAGE_KEY]) {
      const auth = changes[PAGEPOCKET_AUTH_STORAGE_KEY].newValue as {
        user?: PagePocketUser;
      } | null;
      usePagePocketStore.setState({
        isAuthenticated: !!auth?.user,
        authUser: auth?.user ?? null,
      });
    }
  });
}

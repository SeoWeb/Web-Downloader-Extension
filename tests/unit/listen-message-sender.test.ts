/**
 * Tests for the central runtime-message sender guard in listenMessage
 * (extension-upgrade-cloud-mode-ux D7 / tasks 8.1–8.4).
 *
 * listenMessage is THE choke point for chrome.runtime.onMessage in this
 * extension: background.js ("background" target) and the side panel
 * ("side-panel" target) both register through it. The guard must, deny by
 * default:
 * - reject senders from another extension (sender.id !== chrome.runtime.id),
 * - reject tab contexts (content scripts) unless the action is in the
 *   (empty) TAB_SENDER_ALLOWED_ACTIONS allowlist,
 * - reject privileged actions (PRIVILEGED_ACTIONS) that don't come from an
 *   extension page (sender.url under chrome.runtime.getURL("")) — the
 *   optional chaining means service-worker senders (sender.url undefined)
 *   may only ever carry non-privileged status pushes,
 * - answer every rejection with {success:false, error:"forbidden"} WITHOUT
 *   invoking the callback.
 *
 * A legitimate internal sender is always allowed: extension pages for
 * privileged actions, and any same-extension context (including the
 * service worker, whose messages carry no url) for non-privileged ones.
 */

import {
  listenMessage,
  TAB_SENDER_ALLOWED_ACTIONS,
} from "../../src/common/chrome";
import {
  MessageAction,
  messageActions,
  PRIVILEGED_ACTIONS,
} from "../../src/common/message";

// common/chrome imports sendMessageToPanel from ../background/message, which
// pulls in the whole background graph. Mock it away — these tests only
// exercise listenMessage.
vi.mock("../../src/background/message", () => ({
  sendMessageToPanel: vi.fn().mockResolvedValue(undefined),
}));

// Mirrors the manifest-pinned extension id used by google-auth.test.ts.
const EXTENSION_ID = "aeojmgngnebhbjpncamiplkimkbnmpmk";
const EXTENSION_ORIGIN = `chrome-extension://${EXTENSION_ID}`;

type ListenerFn = (
  message: {
    target: string;
    message: { action: MessageAction; data: unknown };
  },
  sender: chrome.runtime.MessageSender,
  sendResponse: (response?: unknown) => void,
) => unknown;

const TARGET = "background";

let listener: ListenerFn | null = null;
let callback: ReturnType<typeof vi.fn>;

/** Register listenMessage under the test chrome mock. */
function install(): void {
  listener = null;
  Object.defineProperty(globalThis, "chrome", {
    value: {
      runtime: {
        id: EXTENSION_ID,
        getURL: (path: string) =>
          `${EXTENSION_ORIGIN}/${path.replace(/^\//, "")}`,
        onMessage: {
          addListener: (fn: ListenerFn) => {
            listener = fn;
          },
          removeListener: (fn: ListenerFn) => {
            if (listener === fn) listener = null;
          },
        },
      },
    },
    configurable: true,
  });
  listenMessage(
    callback as unknown as (
      message: { action: MessageAction; data: unknown },
      addMessage: (message: never) => void,
    ) => Promise<void>,
    TARGET,
  );
}

/** Side-panel-style sender: this extension, an extension page, no tab. */
const panelSender = (): chrome.runtime.MessageSender => ({
  id: EXTENSION_ID,
  url: `${EXTENSION_ORIGIN}/sidePanel.html`,
  origin: EXTENSION_ORIGIN,
});

/** Sender from another extension (e.g. a hostile sibling extension). */
const foreignSender = (): chrome.runtime.MessageSender => ({
  id: "definitely-not-our-extension-id",
  url: "chrome-extension://definitely-not-our-extension-id/hack.html",
});

/** Content-script sender — sender.tab set. */
const tabSender = (): chrome.runtime.MessageSender => ({
  id: EXTENSION_ID,
  url: "https://example.com/",
  tab: { id: 7 } as chrome.tabs.Tab,
});

/** Same-id sender with a NON-extension url (the 8.4d case). */
const evilUrlSender = (): chrome.runtime.MessageSender => ({
  id: EXTENSION_ID,
  url: "https://evil.example/sidePanel.html",
});

/** Service-worker-style sender: no url (MV3 workers carry none), no tab. */
const serviceWorkerSender = (): chrome.runtime.MessageSender => ({
  id: EXTENSION_ID,
});

interface DispatchResult {
  response: unknown;
  /** The listener's return value — true only when a reply is pending. */
  keepChannelOpen: unknown;
  callbackInvoked: boolean;
  lastAction: MessageAction | undefined;
}

/** Deliver a message through the registered listener, sender included. */
async function dispatch(
  action: MessageAction,
  sender: chrome.runtime.MessageSender,
  target: string = TARGET,
): Promise<DispatchResult> {
  const responses: unknown[] = [];
  const callsBefore = callback.mock.calls.length;
  const keepChannelOpen = listener!(
    { target, message: { action, data: { tabId: 1 } } },
    sender,
    (response: unknown) => responses.push(response),
  );
  // Let the async callback → sendResponse chain settle.
  await new Promise((resolve) => setImmediate(resolve));
  const invoked = callback.mock.calls.length > callsBefore;
  return {
    response: responses[0],
    keepChannelOpen,
    callbackInvoked: invoked,
    lastAction: invoked
      ? callback.mock.calls[callback.mock.calls.length - 1][0]?.action
      : undefined,
  };
}

const ALL_ACTIONS = Object.values(messageActions);
const PRIVILEGED_LIST = [...PRIVILEGED_ACTIONS];

beforeEach(() => {
  callback = vi.fn(async () => ({ success: true }));
  install();
});

// ---------------------------------------------------------------------------
// (a) A side-panel sender reaches the callback for EVERY action
// ---------------------------------------------------------------------------

describe("side-panel senders (task 8.4a)", () => {
  it("every privileged action is a known message action", () => {
    // Pins PRIVILEGED_ACTIONS against typos — a privileged action that is
    // not in messageActions could never be dispatched at all.
    for (const action of PRIVILEGED_LIST) {
      expect(messageActions[action]).toBe(action);
    }
  });

  it("a panel sender reaches the callback for every action", async () => {
    expect(ALL_ACTIONS.length).toBeGreaterThan(0);
    for (const action of ALL_ACTIONS) {
      const result = await dispatch(action, panelSender());
      expect(result.callbackInvoked, `action ${action}`).toBe(true);
      expect(result.lastAction, `action ${action}`).toBe(action);
      expect(result.response, `action ${action}`).toEqual({ success: true });
      // The callback's payload is the inner message, untouched.
      const [innerMessage] =
        callback.mock.calls[callback.mock.calls.length - 1];
      expect(innerMessage.action).toBe(action);
    }
  });
});

// ---------------------------------------------------------------------------
// (b) A foreign sender.id is rejected for all actions
// ---------------------------------------------------------------------------

describe("foreign extension senders (task 8.4b)", () => {
  it("every action from a foreign sender.id is answered forbidden", async () => {
    for (const action of ALL_ACTIONS) {
      const result = await dispatch(action, foreignSender());
      expect(result.callbackInvoked, `action ${action}`).toBe(false);
      expect(result.response, `action ${action}`).toEqual({
        success: false,
        error: "forbidden",
      });
      // We answered synchronously — don't hold the channel open.
      expect(result.keepChannelOpen, `action ${action}`).toBe(false);
    }
    expect(callback).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// (c) Tab senders (content scripts) are denied — allowlist is empty
// ---------------------------------------------------------------------------

describe("tab senders (task 8.4c)", () => {
  it("the allowlist is empty, as design D7 pins it", () => {
    expect([...TAB_SENDER_ALLOWED_ACTIONS]).toEqual([]);
  });

  it("privileged and arbitrary actions from a tab sender are forbidden", async () => {
    const sampled = [
      "SERVER_DELETE_SESSION",
      "GOOGLE_SIGN_IN",
      "RESUME_SERVER_DOWNLOAD",
      "PANEL_MESSAGE", // arbitrary non-allowlisted action
    ] as MessageAction[];
    for (const action of sampled) {
      const result = await dispatch(action, tabSender());
      expect(result.callbackInvoked, `action ${action}`).toBe(false);
      expect(result.response, `action ${action}`).toEqual({
        success: false,
        error: "forbidden",
      });
    }
    expect(callback).not.toHaveBeenCalled();
  });

  it("this extension's own page opened in a tab is allowed (sender.tab + extension url)", async () => {
    // e2e harness / welcome page / options-in-a-tab: sender.tab is set but
    // sender.url is the extension's own origin (browser-set, unspoofable by a
    // content script, whose sender.url is the web page).
    const ownPageInTab = {
      ...tabSender(),
      url: `${EXTENSION_ORIGIN}/sidePanel.html`,
    };
    for (const action of [
      "START_DOWNLOAD",
      ...PRIVILEGED_LIST,
    ] as MessageAction[]) {
      const result = await dispatch(action, ownPageInTab);
      expect(result.callbackInvoked, `action ${action}`).toBe(true);
    }
  });

  it("a foreign-id sender claiming an extension url in a tab is still denied", async () => {
    const result = await dispatch("START_DOWNLOAD", {
      ...foreignSender(),
      tab: { id: 7 } as chrome.tabs.Tab,
      url: `${EXTENSION_ORIGIN}/sidePanel.html`,
    });
    expect(result.callbackInvoked).toBe(false);
    expect(result.response).toEqual({ success: false, error: "forbidden" });
  });
});

// ---------------------------------------------------------------------------
// (d) Privileged actions require an extension-page sender.url
// ---------------------------------------------------------------------------

describe("privileged actions require an extension page (task 8.4d)", () => {
  it("a same-id sender with a non-extension url is forbidden for every privileged action", async () => {
    for (const action of PRIVILEGED_LIST) {
      const result = await dispatch(action, evilUrlSender());
      expect(result.callbackInvoked, `action ${action}`).toBe(false);
      expect(result.response, `action ${action}`).toEqual({
        success: false,
        error: "forbidden",
      });
    }
    expect(callback).not.toHaveBeenCalled();
  });

  it("a sender with NO url (service worker) is forbidden for privileged actions", async () => {
    for (const action of PRIVILEGED_LIST) {
      const result = await dispatch(action, serviceWorkerSender());
      expect(result.callbackInvoked, `action ${action}`).toBe(false);
      expect(result.response, `action ${action}`).toEqual({
        success: false,
        error: "forbidden",
      });
    }
  });

  it("the same sender still reaches the callback for non-privileged actions", async () => {
    // Background→panel status pushes (PANEL_MESSAGE, DOWNLOAD_*) come from
    // the service worker, whose messages carry no sender.url — they must
    // keep flowing to non-privileged listeners.
    const result = await dispatch("PANEL_MESSAGE", serviceWorkerSender());
    expect(result.callbackInvoked).toBe(true);
    expect(result.response).toEqual({ success: true });
  });
});

// ---------------------------------------------------------------------------
// Envelope behavior (unchanged contract)
// ---------------------------------------------------------------------------

describe("envelope behavior", () => {
  it("a message for another target is ignored silently", async () => {
    const result = await dispatch("PANEL_MESSAGE", panelSender(), "side-panel");
    expect(result.callbackInvoked).toBe(false);
    expect(result.response).toBeUndefined();
    expect(result.keepChannelOpen).toBe(false);
    expect(callback).not.toHaveBeenCalled();
  });

  it("stop() removes the listener", () => {
    expect(listener).not.toBeNull();
    const stop = listenMessage(
      callback as unknown as (
        message: never,
        addMessage: never,
      ) => Promise<void>,
      TARGET,
    );
    // install() replaced the listener; stop() must clear it again.
    stop();
    expect(listener).toBeNull();
  });
});

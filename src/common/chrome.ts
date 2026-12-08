import { sendMessageToPanel } from "../background/message";
import { MessageAction, PRIVILEGED_ACTIONS } from "./message";

/**
 * Execute a script in a tab and return the first truthy frame result.
 *
 * Failure modes (D8 / task 1.4):
 * - When `chrome.scripting.executeScript` rejects (restricted pages like
 *   chrome://, the PDF viewer, the Web Store, or crashed tabs), the returned
 *   promise REJECTS — callers treat this as a bounded stop condition instead
 *   of hanging forever.
 * - When injection succeeds but every frame result is falsy, the promise
 *   resolves with `{ success: false, error }` so the scraping loop stops with
 *   a clear outcome.
 */
export async function executeScript(
  activeTabId: number,
  func: (...args: any) => any,
  args: [] = [],
): Promise<any> {
  const injectionResults = await chrome.scripting.executeScript({
    target: { tabId: activeTabId },
    func,
    args,
  });

  for (const frameResult of injectionResults ?? []) {
    if (frameResult && frameResult.result) {
      return frameResult.result;
    }
  }

  // Injection ran but produced no usable result — resolve with a bounded
  // failure instead of leaving the caller waiting.
  return {
    success: false,
    error: "Script injection returned no usable result",
  };
}

export async function getActiveTab(): Promise<{
  id: number;
  url: string;
} | null> {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  if (tabs.length > 0) {
    const activeTab = tabs[0];
    if (
      activeTab?.id &&
      activeTab.url &&
      activeTab.url !== "about:blank" &&
      !activeTab.url.startsWith("chrome://")
    ) {
      return { id: activeTab.id, url: activeTab.url };
    }
  }
  return null;
}

type Message = {
  action: MessageAction;
  data: any;
};

export async function sendMessage(
  target: string,
  message: Message,
  force: boolean = true,
) {
  const fn = async () => {
    return await chrome.runtime.sendMessage({
      target,
      message,
    });
  };

  if (force) {
    return await fn();
  }

  // Per-call debounce (D4 / task 5.1): each non-force call owns its timer in
  // this closure, so one caller's pending send can never cancel another's and
  // every returned promise settles. The old shared module-level timer made a
  // second non-force call within the window silently drop the first caller's
  // pending send (its promise never settled) — fatal for terminal pushes
  // (COMPLETE/CANCELLED/FAILED), which are distinct messages that must all be
  // delivered.
  return new Promise<any>((resolve, reject) => {
    setTimeout(() => {
      fn().then(resolve).catch(reject);
    }, 1000);
  });
}

interface ListenerMessage {
  target: string;
  message: Message;
}

/**
 * (extension-upgrade-cloud-mode-ux D7 / task 8.1) Actions a tab context —
 * a content script, whose `sender.tab` is set — may send. Empty today:
 * no in-repo tab context calls `chrome.runtime.sendMessage`. Add an action
 * here ONLY if a content script ever legitimately needs one.
 */
export const TAB_SENDER_ALLOWED_ACTIONS: ReadonlySet<MessageAction> =
  new Set<MessageAction>([]);

/**
 * Sender validation for runtime messages (D7 / tasks 8.1–8.2), deny by
 * default:
 *
 * 1. Only this extension's own contexts — a foreign `sender.id` (another
 *    extension) is rejected outright.
 * 2. Tab contexts (content scripts) are rejected for every action except the
 *    explicit `TAB_SENDER_ALLOWED_ACTIONS` allowlist (empty today). A sender
 *    that has `sender.tab` but whose `sender.url` is under this extension's
 *    own origin (an extension page opened in a tab) is an extension page,
 *    not a tab context, and is allowed.
 * 3. Privileged actions (see `PRIVILEGED_ACTIONS`) must come from an
 *    extension page: `sender.url` under `chrome.runtime.getURL("")`. The
 *    optional chaining is deliberate — messages sent by the service worker
 *    itself carry no `sender.url`, which is safe because background→panel
 *    pushes are status actions only and never privileged.
 */
function isSenderAllowed(
  sender: chrome.runtime.MessageSender,
  action: MessageAction | undefined,
): boolean {
  if (sender.id !== chrome.runtime.id) {
    return false;
  }
  const fromExtensionPage =
    typeof sender.url === "string" &&
    sender.url.startsWith(chrome.runtime.getURL(""));
  // `sender.tab` is also set for this extension's OWN pages opened in a tab
  // (e2e harness, welcome page, options in a tab) — those are extension
  // pages, not content scripts, and are allowed. A content script / web page
  // tab (sender.url is the web page) stays restricted.
  if (
    sender.tab &&
    !fromExtensionPage &&
    (action === undefined || !TAB_SENDER_ALLOWED_ACTIONS.has(action))
  ) {
    return false;
  }
  if (
    action !== undefined &&
    PRIVILEGED_ACTIONS.has(action) &&
    !fromExtensionPage
  ) {
    return false;
  }
  return true;
}

type ListenerFn = (
  message: ListenerMessage,
  sender: chrome.runtime.MessageSender,
  sendResponse: (response?: any) => void,
) => void;

export function listenMessage(
  callback: (
    message: Message,
    addMessage: (message: Message) => void,
  ) => Promise<void>,
  target: string,
): () => void {
  const listener: ListenerFn = (message, sender, sendResponse) => {
    if (message.target === target) {
      const action = (message.message as Message | undefined)?.action;
      // D7 / task 8.1: deny BEFORE the callback runs — answer the sender so
      // its promise settles, but never let the payload reach the handler.
      if (!isSenderAllowed(sender, action)) {
        try {
          sendResponse({ success: false, error: "forbidden" });
        } catch {
          // Channel already closed — nothing to do
        }
        return false;
      }
      const tabId = (message.message as Message)?.data?.tabId;
      callback(message.message as Message, (message: Message) => {
        return sendMessageToPanel(message.action, message.data, true, tabId);
      })
        .then(sendResponse)
        .catch((err) => {
          // A closed panel makes every sendMessage reject — log and swallow
          // so fire-and-forget progress pushes never become unhandled
          // rejections (D9 / task 4.4). Also answer the caller so a
          // rejecting action (e.g. executeScript on a restricted page)
          // surfaces as a bounded error instead of hanging the channel.
          console.debug(
            "[listenMessage] message handling failed:",
            err instanceof Error ? err.message : err,
          );
          try {
            sendResponse({
              success: false,
              error: err instanceof Error ? err.message : String(err),
            });
          } catch {
            // Channel already closed — nothing to do
          }
        });
      return true; // Only return true if we're handling this message
    }
    // Don't return true if the message isn't for us
    return false;
  };

  chrome.runtime.onMessage.addListener(listener);

  return () => {
    chrome.runtime.onMessage.removeListener(listener);
  };
}

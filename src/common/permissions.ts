/**
 * Checks if storage permission is granted
 */
export async function hasStoragePermission(): Promise<boolean> {
  try {
    return await chrome.permissions.contains({ permissions: ["storage"] });
  } catch {
    return false;
  }
}

/**
 * Requests storage permission from user
 */
export async function requestStoragePermission(): Promise<boolean> {
  try {
    return await chrome.permissions.request({ permissions: ["storage"] });
  } catch {
    return false;
  }
}

/**
 * `identity` is an OPTIONAL permission (store-update safety): adding it as a
 * required permission would make Chrome disable the extension on update and
 * ask the user to re-approve. It is requested at runtime, only when the user
 * chooses "Continue with Google". `chrome.identity` is undefined until it is
 * granted, so every caller must check this first.
 */
export const IDENTITY_PERMISSION: chrome.permissions.Permissions = {
  permissions: ["identity"],
};

/** Whether the optional `identity` permission is currently granted. */
export async function hasIdentityPermission(): Promise<boolean> {
  try {
    return await chrome.permissions.contains(IDENTITY_PERMISSION);
  } catch {
    return false;
  }
}

/**
 * Requests the optional `identity` permission. MUST be called directly from
 * a user-gesture handler in an extension page (side panel) — Chrome rejects
 * the request from the service worker or after the gesture has expired, so
 * call it before any other `await` in the click handler.
 */
export async function requestIdentityPermission(): Promise<boolean> {
  try {
    return await chrome.permissions.request(IDENTITY_PERMISSION);
  } catch {
    return false;
  }
}

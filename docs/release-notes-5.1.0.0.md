# PagePocket 5.1.0.0 release notes

## Downloads are processed on the PagePocket server

- Saving a page now sends its HTML and assets (images, stylesheets, scripts, fonts, documents) to the PagePocket server, which assembles the archive. Assets from the same site are fetched with your cookies for that site, so content you are signed in to can be included. Redirected assets are fetched once and discarded if they end on a disallowed (private/intranet) host.
- The offline-only mode has been removed. Offline copies are still available: every archive can be downloaded as a ZIP. Temporary ZIP and session data are deleted from the server once your download completes, or after 24 hours if it never starts or finishes.
- A one-time notice in the side panel explains this; the store listing and privacy policy describe it too.
- The simple linked-pages option is retired.

## Cloud sign-in

- Sign in with email or Google to save pages to your private PagePocket library. "Keep me signed in on this device" restores the session after a browser restart; the cloud toggle is remembered, and defaults to ON for users who were already keeping themselves signed in.
- When PagePocket cannot be reached, the panel says so and the download runs as a ZIP-only download instead of showing "Checking sign-in..." indefinitely. Press Download waits up to 5 seconds for sign-in to resolve before starting.
- An expired or rejected access token is now refreshed for real (a 401 forces a token refresh) instead of retrying with the rejected token.

## Requirements

- Chrome 116 or newer is required (`minimum_chrome_version`).

## Fixes

- The extension's own pages opened in a tab are no longer rejected by the message sender check.
- Linked-page asset categories run one after another, and failed-asset counts are no longer double-counted.

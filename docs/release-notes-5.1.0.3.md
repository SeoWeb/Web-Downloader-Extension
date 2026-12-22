# PagePocket 5.1.0.3 release notes

## Google-only sign-in

- Signing in to PagePocket now uses Google only. Email/password sign-in and registration have been removed from the extension.
- If you signed in with a password in an earlier version and are still signed in, you stay signed in. Once that session ends, sign in with Google; the sign-in screen tells accounts that used a password to open the migration link they were sent.

## Google permission requested only when needed

- The Google `identity` permission stays optional. It is requested only the first time you choose "Continue with Google", after a short dialog that explains what it is used for (opening Google's sign-in window) and that it can be revoked at any time in Chrome's extension settings.
- If you decline, the panel explains how to try again. Updating the extension shows no new permission warning.

## Fixes

- Sign-in and token errors no longer show "Incorrect email or password."; they now show a Google sign-in or generic authentication error.

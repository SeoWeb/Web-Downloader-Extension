## Why

The 2026-10-27 security audit found two high-severity issues. **H1**: the extension's CRX signing private key `dist.pem` was committed in 2024 and is still retrievable today — not only from git history, but from the _tip_ of the pushed branch `origin/server-based` and the local-only branch `translation` (identical blob `7cf7a9cb`). The forward-fix (removal from `main`/`pagepocket` lineage) is done, but the runbook's history purge (`docs/key-rotation-runbook.md` §4) is still pending, so the key remains public. **H2**: the monolith's `POST /api/v1/auth/register` returns a client's live plaintext API key to _anyone_ who replays that client's `extension_instance_id` (`server/app/api/routes/auth.py:111-120`) — full access to the victim's sessions (browsing history), downloads, deletions, and cloud binding. The id is minted from `Date.now()` + `Math.random()` (`src/background/server-client.ts:1502-1521`), not a CSPRNG, and the per-instance rate limiter never throttles distinct guesses.

## What Changes

- **BREAKING** — `POST /api/v1/auth/register` (monolith) no longer returns an existing API key when `extension_instance_id` is already registered; it returns `409 Conflict` instead. Registration grants the key exactly once, at 201. No legitimate caller depends on the replay behavior: the extension mints a fresh instance id every browser session (key and id are both session-only).
- Server rejects malformed `extension_instance_id` values (empty, > 255 chars) with 422 before they reach the limiter or the DB, and converts the unique-constraint race (`IntegrityError`) into 409 instead of 500.
- Extension mints instance ids with `crypto.randomUUID()` (`ext-<uuid>`) instead of timestamp + `Math.random()`, and on a 409 register response rotates to a fresh instance id and retries once (within the existing single-flight mutex), instead of retrying the same doomed request 3×.
- Stale branches that carry the leaked key at their tips are deleted: `server-based` (local + `origin/server-based`) and `translation` (local-only) — both verified to contain zero unique commits vs `refs/heads/pagepocket`, so no work is lost.
- Runbook §4 history purge is executed: fresh `--no-local` clone → `git filter-repo --invert-paths --path dist.pem --path dist.crx` → force-push all branches/tags → stale-ref cleanup → GitHub cached-blob cleanup (support ticket / mirror-push) → verification checklist. Deploy workflow interaction is handled (rewritten tip has no CI run → ci-gate fails closed → no deploy; optionally disable `deploy.yml` during the operation).
- Runbook §3 Chrome Web Store upload-key rotation is completed and verified (fresh key off-repo, new version packed and uploaded to the existing listing — extension ID unchanged, existing installs unaffected).
- `docs/key-rotation-runbook.md` status updated from "history purge pending" to done, with the verification checklist checked off.

## Capabilities

### New Capabilities

(none)

### Modified Capabilities

- `server-api`: The **Client Registration** requirement changes — re-registration with an existing client identifier now returns `409 Conflict` without disclosing any key, and malformed client identifiers are rejected with 422. The "returns the existing API key" scenario is replaced.
- `extension-identity-lifecycle`: Instance identifiers SHALL be minted with a CSPRNG (`crypto.randomUUID`); registration SHALL treat `409 Conflict` as "identity superseded" — rotate to a fresh instance id and re-register once, single-flight, terminating definitively.
- `extension-security-hardening`: The **No private keys in the repository** requirement is extended — signing keys SHALL be absent from the working tree _and all reachable git history_ (including every local branch and remote refs), with the runbook purge and CWS rotation verified complete rather than merely prescribed.

## Impact

- **Code**: `server/app/api/routes/auth.py` (register route), `server/tests/test_auth_security.py` (new replay/validation tests); `src/background/server-client.ts` (`getOrCreateInstanceId`, `register`, 401/409 recovery paths).
- **API contract**: monolith register response for duplicate `extension_instance_id` changes from `200` + key to `409` + error body. The shipped extension is updated in the same change; any third-party monolith deployments relying on replay must re-register with a fresh id (which the 409 body documents).
- **Repo/infra**: git history rewrite on `origin` (`main`, `pagepocket`, `server-based` deletion, tags); force-push coordination for all clones; one-time interaction with `.github/workflows/deploy.yml` (fail-closed, no deploy occurs); GitHub support for cached blob removal.
- **Manual/external**: Chrome Web Store upload-key rotation and listing update (runbook §3) — user-performed, extension ID unchanged; production credentials unaffected.

## MODIFIED Requirements

### Requirement: No private keys in the repository

The repository SHALL NOT contain extension signing private keys or signed CRX artifacts — in the working tree, in any reachable git history (all refs: branches, tags, remote refs), or at the tip of any local or remote branch. `dist.pem` and `dist.crx` SHALL be removed from the working tree, ignored, **and purged from history per the security runbook (`docs/key-rotation-runbook.md` §4)**, including deletion of stale branches that still carry the leaked blob and cleanup of GitHub-cached views. The leaked upload key SHALL be treated as public and rotated per runbook §3 (Chrome Web Store upload key); the manifest key in `public/manifest.json` SHALL NOT be rotated (it is public by design and pins the extension ID).

#### Scenario: Fresh clone contains no signing material

- **WHEN** the repository is cloned after the change
- **THEN** no `*.pem` private key or `*.crx` file exists in the working tree and `.gitignore` prevents re-adding them

#### Scenario: History contains no signing material

- **WHEN** `git log --all --full-history -- dist.pem dist.crx` and `git rev-list --all --objects | grep -E 'dist\.(pem|crx)$'` are run in a fresh clone of the rewritten repository
- **THEN** both commands return nothing

#### Scenario: No branch tip carries the leaked blob

- **WHEN** the local and remote refs are inspected after the change
- **THEN** `server-based` and `translation` (verified to contain zero unique commits vs `refs/heads/pagepocket`) are deleted locally and on `origin`
- **AND** no ref on `origin` can resolve the leaked blob `7cf7a9cb`

#### Scenario: Upload key rotation is verified

- **WHEN** the runbook §3 verification steps are executed after packing and uploading a new extension version
- **THEN** the new version is signed with a key generated off-repo
- **AND** the extension ID is unchanged and existing installs update normally
- **AND** the runbook status reflects completion with the verification checklist checked

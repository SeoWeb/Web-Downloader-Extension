# Design: remove-github-links

## Context

The repo goes private soon. A full inventory (delegated audit) found **no runtime fetches** to GitHub and **no own-repo links in the shipped extension** (source and `dist/` verified clean) — so nothing functional breaks. The exposure is entirely in the **pagepocket marketing frontend** and content:

- 21 own-repo links (`github.com/SeoWeb/Web-Downloader-Extension`, `…/issues`) across the site-wide footer, About, homepage FAQ, Pricing, Privacy, Terms, Changelog page, `site-json-ld.ts` (Organization `sameAs`, emitted on every page), `content/docs/troubleshooting.mdx`, and `content/changelog/2026-10-20-website-relaunch.mdx`.
- GitHub is the **sole contact channel**: Pricing's Pro-upgrade path ("contact us on GitHub"), Privacy's account-deletion channel, Terms' dispute clause, and the troubleshooting support section all point there. Decision made with the product owner: the replacement channel is the **Chrome Web Store support tab** (`https://chromewebstore.google.com/detail/web-page-downloader/aeojmgngnebhbjpncamiplkimkbnmpmk/support`).
- The store-listing source text `description/en.md:45` advertises the repo URL (only `en.md`; 43 other locales have no URL).
- Three **active specs mandate** the link today: `pagepocket-frontend-marketing` (Trust Links), `marketing-content-engine` (About scenario, Content Honesty Policy, Store Description Brand Alignment), `marketing-seo-infrastructure` (Structured Data).
- The deployed `.next/` prerender serves these links today (372× repo URL) — fixed by rebuild + redeploy, not by editing build output.
- Existing guardrail: `site-json-ld.test.ts` asserts `sameAs` contains `GITHUB_REPO_URL` and will fail when the constant is removed — update it with the change.

## Goals / Non-Goals

**Goals:**

- Zero user-reachable links to the source repository once deployed (marketing pages, served MDX, JSON-LD, footer).
- Support, account-deletion, Pro-upgrade, and dispute flows keep working — routed to the Chrome Web Store support tab via a single shared constant.
- No false claims: "open source / audit the code" messaging disappears along with the links (honesty policy).
- Specs updated so the link cannot silently return in future changes; the `sameAs` test keeps guarding structured data.

**Non-Goals:**

- No new infrastructure: no contact page, form, or email address (owner's explicit choice for now).
- Third-party GitHub links stay: SingleFile citations (`comparisons.ts`, blog), `peazip.github.io` in the extension UI, `git-filter-repo` in the key-rotation runbook, `help.github.com` gitignore boilerplate — unaffected by our repo's visibility.
- Prose-only mentions without URLs stay (e.g., `use-cases/personas.ts:282`, blog competitor prose) — they cannot 404; rewording them is copyediting, not link hygiene.
- Internal repo docs untouched: README, `docs/`, script comments, `tests/*/README.md` — readable only with repo access.
- `openspec/changes/archive/**` history is never edited; the active specs are changed via delta specs instead.
- No extension changes (it ships no own-repo links).

## Decisions

### D1: One shared constant for the support URL; delete `GITHUB_REPO_URL`

Add `CHROME_WEB_STORE_SUPPORT_URL` next to the existing `CHROME_WEB_STORE_URL` in `src/components/marketing/site-json-ld.ts`; remove `GITHUB_REPO_URL` and drop it from `sameAs` (a store listing is the product's identity signal; the repo no longer is). Update `site-json-ld.test.ts` in the same commit.

_Alternative_: replace the constant's value with the support URL everywhere — rejected; keeping two distinct constants (listing vs support tab) preserves the install CTA's semantics.

### D2: Footer drops the "GitHub" link; "Report an issue" targets the support tab

The footer keeps only resolvable, honest destinations (Trust Links spec still satisfied). _Alternative_: keep a "GitHub" label pointing somewhere else — rejected; mislabeled links violate the honesty policy.

### D3: Reword claims that depend on public code — don't just de-link

About's "Open source" pillar, homepage FAQ answer, changelog lede, and Terms' source-code disclosure are rewritten to rest on what remains verifiable (store listing, product behavior). Leaving "open source — read the code" text with no link would be an unverifiable claim, which the honesty policy forbids. The dispute clause and deletion channel are reworded to the support tab (functional/legal text, not just a link swap).

### D4: MDX content edited in place

`troubleshooting.mdx` and the 2026-10-20 changelog entry are live-served content, not immutable history: edit the repo link/support section directly. The changelog entry keeps its substance minus the "proof you can verify" repository link.

### D5: `description/en.md` loses the Open Source block; live listing is a manual follow-up

The repo change fixes the source of truth; the actual Chrome Web Store listing must then be updated once in the store console (operator step — tracked in tasks, cannot be automated from here). The Store Description Brand Alignment spec delta flips "MUST reference the open-source repository" to "MUST NOT reference the source repository".

## Risks / Trade-offs

- [Chrome Web Store support tab is a weaker channel (store-mediated, less discoverable than a repo issue tracker)] → Owner's explicit choice; D1's single constant makes a later swap to email/form a one-line change plus content tweaks.
- [`.next` prerender serves dead links until the frontend redeploys] → Merge triggers the CI-gated frontend deploy which rebuilds; post-deploy verification greps rendered HTML; the repo visibility flip is sequenced after verification.
- [Scope creep into third-party/internal references] → Explicit exclusion lists in this design; the verification grep asserts only the `SeoWeb/Web-Downloader-Extension` URL is gone and everything else is untouched.
- [Stale locale listings] → Only `en.md` carries the URL (verified); other locales need no edit for this change.
- [Someone re-adds the link later] → Delta specs forbid it; `site-json-ld.test.ts` guards the JSON-LD path; verification step adds a repo-wide source grep.

## Migration Plan

1. Land all source/content/spec changes in one change (frontend pages + constants + test + MDX + `description/en.md`).
2. Merge → CI-gated frontend deploy regenerates `.next` and ships.
3. Verify on the deployed site: no `github.com/SeoWeb` in rendered marketing HTML; footer/pricing/privacy/terms links resolve to the store listing/support tab.
4. Operator step: update the live Chrome Web Store listing description (remove the Open Source URL block).
5. Only then flip the repository to private.
6. Rollback: revert the commit and redeploy — links return while the repo is still public; no data or state effects.

## Open Questions

- None. If a dedicated support email is introduced later, D1's constant is the single switch point.

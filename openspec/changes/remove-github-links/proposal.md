# Proposal: remove-github-links

## Why

The GitHub repository will soon be turned private, and the deployed marketing site currently links to it **21 times** (site-wide footer, About, homepage FAQ, Pricing, Privacy, Terms, Changelog, SEO JSON-LD, served docs) — every one becomes a dead 404 the moment visibility flips. Worse, GitHub is the site's **only support/contact channel**: it carries the Pro-upgrade path, the account-deletion channel, and the dispute-resolution clause. The links must be replaced before the repo goes private, not just deleted. (Verified: the browser extension itself ships zero own-repo links, and nothing fetches from GitHub at runtime — this is a marketing-site + content + listing fix.)

## What Changes

- **Replace the support channel**: all GitHub-based touchpoints — footer "Report an issue", Pricing Pro-upgrade instructions, Privacy account-deletion channel, Terms dispute clause, troubleshooting docs — point to the **Chrome Web Store listing's support tab** instead.
- **Remove every own-repo link** (`github.com/SeoWeb/Web-Downloader-Extension`, `…/issues`) from marketing pages, served MDX content, and the site-wide footer.
- **Retire "open source" claims** that depend on public code (About pillar, homepage FAQ answer, changelog lede, Terms source-code disclosure): the product is no longer publicly auditable, and the honesty policy forbids unverifiable claims. **BREAKING** to marketing claims (no API break).
- **Drop GitHub from SEO identity**: remove `GITHUB_REPO_URL` from the Organization JSON-LD `sameAs` (keep the Chrome Web Store URL) and update its guarding test.
- **Update the Chrome Web Store listing source text** (`description/en.md`): remove the Open Source URL block; the live store listing itself is updated manually in the console afterwards.
- **Update the three active specs that currently mandate the GitHub link**, so future changes don't re-introduce it: `pagepocket-frontend-marketing` (Trust Links), `marketing-content-engine` (Docs/Changelog/About, Content Honesty Policy, Store Description Brand Alignment), `marketing-seo-infrastructure` (Structured Data).

## Capabilities

### New Capabilities

- `product-repo-link-removal`: Product-facing surfaces (marketing pages, served content, structured data, store-listing source text) must not link to or reference the source repository, and user support flows are routed through the Chrome Web Store support tab.

### Modified Capabilities

- `pagepocket-frontend-marketing`: **Trust Links** — footer must not link the source repository; all footer links resolve without it.
- `marketing-content-engine`: **Docs, Changelog, About** (About links the store, not the repo), **Content Honesty Policy** (GitHub removed from allowed proof sources and link hygiene), **Store Description Brand Alignment** (listing must NOT reference the repository).
- `marketing-seo-infrastructure`: **Structured Data** — JSON-LD identifiers use the Chrome Web Store URL only, no GitHub.

## Impact

- **pagepocket frontend** (`pagepocket/frontend/src/`): marketing `layout.tsx` (footer), `about/page.tsx`, `page.tsx` (FAQ), `pricing/page.tsx`, `privacy/page.tsx`, `terms/page.tsx`, `changelog/page.tsx`, `site-json-ld.ts` + `site-json-ld.test.ts`, `use-cases/personas.ts` (prose mention).
- **Served content**: `content/docs/troubleshooting.mdx`, `content/changelog/2026-10-20-website-relaunch.mdx`.
- **Store listing source**: `description/en.md` (only `en.md` carries the URL; 43 other locales unaffected).
- **Specs**: delta specs for the three modified capabilities above.
- **Deployment**: frontend redeploy regenerates `.next` prerender (which serves the dead links today); plus a one-time manual edit of the live Chrome Web Store listing (operator step outside the repo).
- **Explicitly untouched**: the extension bundle (already clean), third-party GitHub links (SingleFile, PeaZip, git-filter-repo — unaffected by our repo's visibility), internal repo docs (README, `docs/`, script comments), and archived `openspec/changes/archive/**` history.

# marketing-seo-infrastructure (MODIFIED) — Delta Spec

## MODIFIED Requirements

### Requirement: Structured Data

The site SHALL emit JSON-LD structured data appropriate to each page type.

#### Scenario: Site-wide

- **WHEN** the landing page renders
- **THEN** it MUST include `SoftwareApplication` and `Organization` JSON-LD objects naming PagePocket, with the Chrome Web Store URL as the identifier/link
- **AND** the structured data MUST NOT reference the source repository

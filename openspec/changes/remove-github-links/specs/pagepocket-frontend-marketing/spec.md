# pagepocket-frontend-marketing (MODIFIED) — Delta Spec

## MODIFIED Requirements

### Requirement: Trust Links

The marketing shell SHALL link only real, resolvable destinations.

#### Scenario: Footer destinations

- **WHEN** any marketing page renders its footer
- **THEN** the footer MUST NOT link to the source repository
- **AND** the "Report an issue" link MUST point to the Chrome Web Store support tab (`https://chromewebstore.google.com/detail/web-page-downloader/aeojmgngnebhbjpncamiplkimkbnmpmk/support`)
- **AND** the install link MUST point to the Chrome Web Store listing (`https://chromewebstore.google.com/detail/web-page-downloader/aeojmgngnebhbjpncamiplkimkbnmpmk`)
- **AND** `/privacy` and `/terms` MUST exist and render real content
- **AND** no footer or header link MAY return 404

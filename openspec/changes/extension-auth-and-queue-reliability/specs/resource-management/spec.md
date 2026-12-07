## ADDED Requirements

### Requirement: Bounded robots.txt crawl delay

When honoring a robots.txt `Crawl-delay` directive, the domain limiter SHALL cap the effective delay at 2 seconds per request. Values that are not finite numbers, are negative, or are absurdly large (greater than 60 seconds) SHALL be ignored (treated as no crawl delay). The cap SHALL also apply to crawl-delay values served from the robots.txt cache.

#### Scenario: Large crawl delay is capped

- **GIVEN** a domain's robots.txt declares `Crawl-delay: 10` for `*`
- **WHEN** consecutive requests to that domain are scheduled
- **THEN** the limiter spaces them by at most 2 seconds

#### Scenario: Absurd crawl delay is ignored

- **GIVEN** a domain's robots.txt declares `Crawl-delay: 86400` (or a non-numeric / negative value)
- **WHEN** requests to that domain are scheduled
- **THEN** no crawl delay is applied and the domain is not blocked for hours

#### Scenario: Small crawl delay is honored as declared

- **GIVEN** a domain's robots.txt declares `Crawl-delay: 0.5`
- **WHEN** consecutive requests to that domain are scheduled
- **THEN** they are spaced by 500 ms

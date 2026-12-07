## ADDED Requirements

### Requirement: SSR Fallbacks Preserve Framework Control Flow

Server-component data loaders that catch errors to degrade gracefully (e.g. the dashboard's initial page-list fetch) SHALL rethrow Next.js control-flow errors — dynamic-rendering bailouts from `cookies()`/`headers()`, `redirect()`, `notFound()` — before handling any other error, so the framework can classify the route correctly and the build does not log them as failures.

#### Scenario: Build does not log a dynamic-usage error

- **WHEN** `next build` processes the `/app` route
- **THEN** the build output MUST NOT contain the dashboard's "initial page list fetch failed" error caused by Next's dynamic-usage signal

#### Scenario: Real fetch failures still fall back

- **WHEN** the gateway returns 401 or 5xx (or the network fails) during the SSR page-list fetch at request time
- **THEN** the loader MUST log the failure and render the unhydrated dashboard (client-side fetch), as before

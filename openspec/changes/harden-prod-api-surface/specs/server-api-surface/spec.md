# server-api-surface (NEW) — Delta Spec

## ADDED Requirements

### Requirement: Interactive API Docs Disabled by Default

The server SHALL mount the interactive API documentation surface — Swagger UI at `/docs`, ReDoc at `/redoc`, and the OpenAPI schema at `/openapi.json` — only when documentation is explicitly enabled via the `docs_enabled` configuration setting, which MUST default to `false`. When disabled, requests to these paths MUST NOT reveal the API's structure (404 responses), and this MUST hold with no environment-specific configuration (secure by default).

#### Scenario: Docs absent with default configuration

- **WHEN** the server starts without `docs_enabled` set
- **THEN** `GET /docs`, `GET /redoc`, and `GET /openapi.json` each return a 404 response
- **AND** the responses contain no endpoint listings or schema content

#### Scenario: Docs opt-in for local development

- **WHEN** the server starts with `DOCS_ENABLED=true`
- **THEN** `GET /docs` returns 200 with the Swagger UI
- **AND** `GET /openapi.json` returns 200 with the OpenAPI schema

#### Scenario: Production is safe with no extra configuration

- **WHEN** the production environment file does not mention any docs-related setting
- **THEN** the documentation surface is absent (404) at the public domain

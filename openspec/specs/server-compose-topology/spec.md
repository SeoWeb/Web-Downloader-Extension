# Server Compose Topology Specification

## Purpose

Governs the monolith's Docker Compose topology: a standalone base compose file that starts a working app + database server from a clean checkout with no external dependencies, and a PagePocket overlay compose file that layers in cloud integration (gRPC service addresses, mTLS material, proto mount, shared network).

## Requirements

### Requirement: Standalone monolith compose

The monolith's base compose file (`server/docker-compose.yml`) SHALL start a working server (app + database) from a clean checkout with no other compose project, network, or sibling directory present. The base file MUST NOT reference external networks, paths outside `server/`, or hard-coded gRPC service addresses or certificate paths. With the base file alone, `ARCHIVE_SERVICE_ADDR` and `AUTH_SERVICE_ADDR` MUST be empty unless set in `server/.env`, so cloud features are disabled and startup validation passes.

#### Scenario: Clean standalone start

- **WHEN** an operator runs `docker compose up -d` in `server/` on a host with no pagepocket stack, no `pagepocket-monolith` network, and no `../pagepocket` directory
- **THEN** the app and db services start and `GET /api/v1/health` returns 200

#### Scenario: Cloud endpoints disabled standalone

- **WHEN** the monolith runs from the base compose file only
- **THEN** cloud-binding features report the service as not configured, and no gRPC connection is attempted

### Requirement: PagePocket overlay compose

Cloud integration SHALL be enabled by an overlay compose file (`server/docker-compose.pagepocket.yml`) layered on the base file. The overlay MUST supply the archive and auth service addresses, the mTLS certificate paths, the proto mount, the certificate mount, and attachment to the external `pagepocket-monolith` network. The production runbook MUST document how the overlay is always applied (for example via `COMPOSE_FILE` in the production `server/.env`). Every runbook and script command that operates on the monolith compose project MUST produce the overlay-applied configuration.

#### Scenario: Production start with overlay

- **WHEN** an operator starts the monolith with the base and overlay files and the pagepocket stack is up
- **THEN** the app joins `pagepocket-monolith`, mTLS validation passes, and a cloud link round-trip succeeds

#### Scenario: Effective config contains the overlay

- **WHEN** `docker compose config` is run in production's `server/` directory using the documented invocation
- **THEN** the rendered app service contains `ARCHIVE_SERVICE_ADDR`, `AUTH_SERVICE_ADDR` and the `pagepocket-monolith` network

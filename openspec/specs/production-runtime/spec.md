# Production Runtime Specification

## Purpose

Production host runtime guarantees for the PagePocket platform: a supervised frontend process, post-boot and periodic health verification, private key file protection, and memory limits for every production container.

## Requirements

### Requirement: Supervised Frontend Process

The production Next.js frontend SHALL run under a systemd service unit that is enabled at boot, restarts automatically on exit (`Restart=always`), binds only to `127.0.0.1:3000`, and logs to the journal. Deploys SHALL (re)start the frontend only through that unit; ad-hoc `nohup`/`pkill` process management and pm2 SHALL NOT be used in production.

#### Scenario: Frontend returns after a host reboot

- **WHEN** the production host reboots
- **THEN** the frontend unit MUST start without operator action and `127.0.0.1:3000` MUST answer the health probe within the boot health window

#### Scenario: Crashed frontend is restarted

- **WHEN** the frontend process exits unexpectedly
- **THEN** systemd MUST restart it automatically

#### Scenario: Deploy uses the unit

- **WHEN** the deploy workflow swaps in a new frontend build
- **THEN** it MUST restart the frontend via `systemctl restart` on the unit and MUST fail the deploy if the unit is not active afterwards

### Requirement: Post-Boot and Periodic Frontend Health Verification

The production host SHALL run a frontend health check shortly after boot and periodically thereafter (the same probe set as the post-deploy health gate). A failed check SHALL attempt one restart of the unit and SHALL log at error priority so that external alerting can pick it up.

#### Scenario: Running-but-broken frontend is detected

- **WHEN** the frontend process is alive but the probe fails (e.g. 5xx on a dynamic route)
- **THEN** the periodic check MUST log an error-priority entry and restart the unit once

#### Scenario: Boot-time check runs

- **WHEN** the host has been up for the configured boot delay
- **THEN** the health check MUST have run at least once and its result MUST be visible in the journal

### Requirement: Private Key File Protection

On the production host, every TLS/mTLS private key file SHALL be non-world-readable (mode `0640` or stricter) and readable only by root and a dedicated group that the consuming containers are granted via compose `group_add`. The CA signing key (`ca-key.pem`) SHALL NOT be present in any directory that is bind-mounted into a container; it SHALL be kept offline or in a root-only host path and used only during certificate rotation.

#### Scenario: Keys are not world-readable

- **WHEN** an operator runs `stat -c '%a %U:%G %n' pagepocket/certs/*-key.pem` on the host
- **THEN** no key MUST have a non-zero "other" permission bit

#### Scenario: CA key is not reachable from containers

- **WHEN** any production container lists or reads its mounted certificate directory
- **THEN** `ca-key.pem` MUST NOT be present

#### Scenario: Services still complete mTLS

- **WHEN** the permission and mount changes are applied and the stack is recreated
- **THEN** gateway↔service and monolith→service mTLS connections MUST succeed and the backend health gate MUST pass

### Requirement: Memory Limits for Every Production Container

Every container in the production compose configurations (pagepocket stack with the prod overlay, and the monolith stack including its database) SHALL declare a memory limit, and CI SHALL fail when a rendered production compose configuration contains a service without one. Database memory settings (e.g. InnoDB buffer pool) SHALL fit within the container limit.

#### Scenario: Unlimited service is rejected

- **WHEN** the rendered production compose config contains a service without a memory limit (e.g. `server-db-1` or `archive-maintenance` as of 2026-12-07)
- **THEN** the CI compose-render check MUST fail naming the service

#### Scenario: Runaway process is contained

- **WHEN** one container exceeds its memory limit
- **THEN** only that container MUST be OOM-killed and restarted, not unrelated containers

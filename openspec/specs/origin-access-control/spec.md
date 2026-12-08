# Origin Access Control Specification

## Purpose

Production origin lockdown behind Cloudflare: which source ranges may reach the web server, how nginx restores and overwrites client-identity forwarding headers at the edge, and how direct-origin access and header spoofing are probed and recorded after every edge change.

## Requirements

### Requirement: Origin Reachable Only Through Cloudflare

The production origin web server SHALL accept HTTP and HTTPS requests for every public hostname (`pagepocket.app`, `app.pagepocket.app`, `server.pagepocket.app`, and the default server) only from Cloudflare. Enforcement SHALL consist of an nginx allow-list of Cloudflare's published IPv4/IPv6 ranges followed by `deny all`, a host firewall restricting ports 80/443 to the same ranges, and — recommended — Cloudflare Authenticated Origin Pulls verified by nginx (`ssl_verify_client`). The range list SHALL be generated from Cloudflare's published lists by a script in the repository, validated with `nginx -t` before reload, and refreshed on a schedule.

#### Scenario: Direct request to the origin IP is refused

- **WHEN** a client outside Cloudflare connects to the origin IP on port 443 with `Host: pagepocket.app` (or `server.pagepocket.app`)
- **THEN** the request MUST NOT reach the Next.js frontend or the monolith (connection refused/filtered, TLS client-cert failure, or 403/444 from nginx)

#### Scenario: Request through Cloudflare is served

- **WHEN** a browser requests `https://pagepocket.app/` through Cloudflare
- **THEN** the request MUST be served normally

#### Scenario: Range list update is safe

- **WHEN** the update script fetches Cloudflare's ranges and the generated config fails `nginx -t` or the fetch fails
- **THEN** the running configuration MUST remain unchanged and the script MUST exit non-zero

### Requirement: Forwarded Identity Headers Are Set by the Edge

nginx SHALL restore the real client address from `CF-Connecting-IP` only for connections from Cloudflare ranges (`set_real_ip_from` for each range, `real_ip_header CF-Connecting-IP`), and SHALL overwrite — never pass through or append to client-supplied values — `X-Real-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and `CF-Connecting-IP` on every proxied request to the frontend and the monolith.

#### Scenario: Client-supplied forwarding headers are discarded

- **WHEN** a request arriving via Cloudflare carries `X-Forwarded-For: 1.2.3.4`, `X-Real-IP: 1.2.3.4` and `X-Forwarded-Host: evil.example`
- **THEN** the upstream MUST receive `X-Forwarded-For` and `X-Real-IP` equal to the real client address and `X-Forwarded-Host` equal to the requested public host

#### Scenario: Monolith sees the real client, not a Cloudflare edge

- **WHEN** two clients behind the same Cloudflare PoP register with the monolith
- **THEN** the monolith's client-IP resolution (rightmost `X-Forwarded-For` under `TRUST_PROXY=true`) MUST yield each client's own address

### Requirement: Origin Lockdown Is Verified

The operations runbook SHALL contain a direct-origin probe (e.g. `curl --resolve <host>:443:<origin-ip>` from a non-Cloudflare network) and a header-spoof probe, and both SHALL be executed and recorded after every nginx or firewall change.

#### Scenario: Probe recorded after change

- **WHEN** an operator changes nginx or firewall configuration on the host
- **THEN** the runbook log MUST contain the probe commands and their results showing direct access refused and spoofed headers ignored

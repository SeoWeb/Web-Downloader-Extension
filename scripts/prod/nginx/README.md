# nginx reference snippets — origin-access-control (`pagepocket-edge-and-share-fixes` task 1.2)

The LIVE nginx config lives on the host in `/etc/nginx/sites-enabled/` and is
**not** in the repo (single-host topology: Cloudflare → nginx :443 →
`127.0.0.1:3000` Next.js / `127.0.0.1:8000` monolith). The files here are
**copy-in references**: an operator copies the directives/includes into the
host's server blocks; they are never deployed automatically.

Three of the files are not hand-maintained at all — they are GENERATED from
Cloudflare's published range lists by `scripts/prod/update-cloudflare-ips.sh`
(dry-run by default; `--apply` installs to `/etc/nginx/snippets/` with backup +
`nginx -t` + reload; runbook §1b):

| File                              | What it is                                                                                                                                               | Installed where (by the script)              |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| `cloudflare-geo.conf`             | `geo $realip_remote_addr $from_cloudflare { default 0; <CF range> 1; ... }` — **http{} context** (auto-included from `conf.d/`)                          | `/etc/nginx/conf.d/cloudflare-geo.conf`      |
| `cloudflare-gate.conf`            | `if ($from_cloudflare = 0) { return 444; }` — include in EVERY public `server{}`, after the realip snippet                                               | `/etc/nginx/snippets/cloudflare-gate.conf`   |
| `cloudflare-realip.conf`          | `set_real_ip_from <CF range>;` per range + `real_ip_header CF-Connecting-IP; real_ip_recursive on;` — include once per public site (or once at `http{}`) | `/etc/nginx/snippets/cloudflare-realip.conf` |
| `header-overwrites.conf`          | the five upstream identity headers, OVERWRITE semantics (never pass client values through)                                                               | copy into the site config (reference)        |
| `default-server.conf`             | catch-all vhosts on 80/443 returning 444 (TLS handshake rejected — no cert needed)                                                                       | copy into `/etc/nginx/sites-enabled/`        |
| `authenticated-origin-pulls.conf` | OPTIONAL Cloudflare Authenticated Origin Pulls — ships fully commented out (`optional` observe → `on` enforce)                                           | copy per site during the AOP rollout         |
| `site-example.conf`               | one full example `server{}` (app.pagepocket.app) showing the correct include order                                                                       | reference only                               |
| `site-admin-example.conf`         | one full example `server{}` for admin.pagepocket.app (static UI + `/api/` proxy to :8091 with the `X-Admin-Token` include, basic auth, caching; §18)      | reference only                               |

## How to include per site

```nginx
server {
    listen 443 ssl;
    server_name app.pagepocket.app;
    # ssl_certificate / ssl_certificate_key as configured today

    proxy_set_header Host $host;                 # per-site policy (see caveat below)
    include snippets/cloudflare-realip.conf;     # 1) restore real client IP (server level)
    include snippets/cloudflare-gate.conf;       # 2) Cloudflare-only: 444 unless the TCP peer is a CF range
    include snippets/authenticated-origin-pulls.conf;  # 3) OPTIONAL AOP (no-op while commented)
    include snippets/header-overwrites.conf;     # 4) overwrite identity headers (server level)

    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_http_version 1.1;
        # no proxy_set_header here — the location inherits all six lines above.
        # nginx drops ALL inherited proxy_set_header lines the moment a location
        # declares even ONE of its own; if a location ever needs an extra header,
        # re-include header-overwrites.conf inside it (header-overwrites.conf
        # header comment explains this).
    }
}
```

Apply the same pattern to `pagepocket.app`, `server.pagepocket.app` and the
default server (`default-server.conf`).

### Why a geo gate, not `allow`/`deny`

`real_ip` rewrites `$remote_addr` to the visitor address in the post-read
phase, **before** the access phase where `allow`/`deny` run. With both in one
`server{}`, `allow <CF ranges>; deny all;` therefore checks the visitor and
denies everyone. The generated `geo $realip_remote_addr $from_cloudflare` map
keys on the original TCP peer, which realip leaves untouched in
`$realip_remote_addr`, so restoration and gating coexist. The map is evaluated
per request (no ordering dependency). Requires `ngx_http_realip_module`
(`nginx -V` shows `--with-http_realip_module`; the distro package has it).

### Upstream identity headers

`header-overwrites.conf` sets `X-Real-IP`, `X-Forwarded-For`,
`CF-Connecting-IP` (all `$remote_addr`, the verified client), `X-Forwarded-Proto`
and `X-Forwarded-Host` with overwrite semantics. Client-sent values never reach
the upstream; `$proxy_add_x_forwarded_for` is deliberately not used. A static
check (`.github/scripts/check_nginx_edge.py`, run in CI) guards both this file
and the geo-gate design.

### Alternative: firewall-only (ufw)

The generator also emits `cloudflare-ufw.sh` (80,443/tcp from CF ranges only,
SSH pinned open first). It can replace or complement the nginx gate: with ufw
enforcing Cloudflare-only at the packet level the gate is defence in depth.
It is never executed automatically — review, then run as root, keeping a
second SSH session open. Beware Docker-published ports bypass ufw (they go
through the `DOCKER` iptables chain); nginx on the host is not affected.

## Host state (applied 2026-12-08)

- `app.pagepocket.app` is added to the `pagepocket.app` `server_name`.
- Each 443 named block includes `cloudflare-realip.conf`, `cloudflare-gate.conf`
  and `header-overwrites.conf`; the old `$proxy_add_x_forwarded_for` lines are
  replaced.
- `zz-default-server.conf` (from `default-server.conf`) replaced the old
  `default` site in `sites-enabled`.
- The port-80 certbot blocks are ungated.
- The cert now covers `pagepocket.app` and `app.pagepocket.app` (expanded
  2026-12-08; the port-80 block also names `app.pagepocket.app`). Cloudflare SSL
  can be switched to Full (strict) (user step in the dashboard).

## Rollout + verification

Order, probes and the probe log live in the private runbook:
`scripts/prod/README.md` §1b ("Origin lockdown"). Short version:
first give `app.pagepocket.app` an explicit name (the host has no such block; it only falls through to the `pagepocket.app` block, and the 444 default would break it), start on the `pagepocket.app` block → `nginx -t` → reload → probes → remaining sites →
default server → firewall (`cloudflare-ufw.sh`) → optional AOP → weekly timer.

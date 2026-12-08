# nginx reference snippets — origin-access-control (`pagepocket-edge-and-share-fixes` task 1.2)

The LIVE nginx config lives on the host in `/etc/nginx/sites-enabled/` and is
**not** in the repo (single-host topology: Cloudflare → nginx :443 →
`127.0.0.1:3000` Next.js / `127.0.0.1:8000` monolith). The files here are
**copy-in references**: an operator copies the directives/includes into the
host's server blocks; they are never deployed automatically.

Two of the snippets are not hand-maintained at all — they are GENERATED from
Cloudflare's published range lists by `scripts/prod/update-cloudflare-ips.sh`
(dry-run by default; `--apply` installs to `/etc/nginx/snippets/` with backup +
`nginx -t` + reload; runbook §1b):

| File                              | What it is                                                                                                                                               | Installed where (by the script)              |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------- |
| `cloudflare-allow.conf`           | `allow <CF range>;` per published range + `deny all;` — include in EVERY public `server{}`                                                               | `/etc/nginx/snippets/cloudflare-allow.conf`  |
| `cloudflare-realip.conf`          | `set_real_ip_from <CF range>;` per range + `real_ip_header CF-Connecting-IP; real_ip_recursive on;` — include once per public site (or once at `http{}`) | `/etc/nginx/snippets/cloudflare-realip.conf` |
| `header-overwrites.conf`          | the five upstream identity headers, OVERWRITE semantics (never pass client values through)                                                               | copy into the site config (reference)        |
| `default-server.conf`             | catch-all vhosts on 80/443 returning 444 (TLS handshake rejected — no cert needed)                                                                       | copy into `/etc/nginx/sites-enabled/`        |
| `authenticated-origin-pulls.conf` | OPTIONAL Cloudflare Authenticated Origin Pulls — ships fully commented out (`optional` observe → `on` enforce)                                           | copy per site during the AOP rollout         |
| `site-example.conf`               | one full example `server{}` (app.pagepocket.app) showing the correct include order                                                                       | reference only                               |

## How to include per site

```nginx
server {
    listen 443 ssl;
    server_name app.pagepocket.app;
    # ssl_certificate / ssl_certificate_key as configured today

    proxy_set_header Host $host;                 # per-site policy (see caveat below)
    include snippets/cloudflare-realip.conf;     # 1) restore real client IP (server level)
    include snippets/cloudflare-allow.conf;      # 2) Cloudflare-only: ranges, then deny all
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
default server (`default-server.conf`). `allow`/`deny` and
`set_real_ip_from`/`real_ip_header` are valid at http, server AND location
level, so the includes work in all of those contexts.

## Rollout + verification

Order, probes and the probe log live in the private runbook:
`scripts/prod/README.md` §1b ("Origin lockdown"). Short version:
`app.pagepocket.app` first → `nginx -t` → reload → probes → remaining sites →
default server → firewall (`cloudflare-ufw.sh`) → optional AOP → weekly timer.

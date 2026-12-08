#!/usr/bin/env python3
"""Static guard for the nginx Cloudflare-lockdown reference config.

Fails when the reference config regresses to the broken design where
`allow`/`deny` snippets are combined with realip in one server{} (realip
rewrites $remote_addr before the access phase, so every visitor is denied),
or when upstream identity headers stop being overwritten.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NGINX = ROOT / "scripts" / "prod" / "nginx"
UPDATER = ROOT / "scripts" / "prod" / "update-cloudflare-ips.sh"
errors: list[str] = []

site = (NGINX / "site-example.conf").read_text(encoding="utf-8")
code = "\n".join(
    ln for ln in site.splitlines() if not ln.lstrip().startswith("#")
)
if "cloudflare-allow.conf" in code:
    errors.append("site-example.conf includes cloudflare-allow.conf (allow/deny + realip blocks everyone)")
for need in ("snippets/cloudflare-realip.conf", "snippets/cloudflare-gate.conf", "snippets/header-overwrites.conf"):
    if need not in code:
        errors.append(f"site-example.conf missing `include {need}`")
if code.find("cloudflare-realip.conf") > code.find("cloudflare-gate.conf") >= 0:
    errors.append("realip include must come before the gate include")

hdr = (NGINX / "header-overwrites.conf").read_text(encoding="utf-8")
for h in ("X-Real-IP", "X-Forwarded-For", "CF-Connecting-IP"):
    if not re.search(rf"^proxy_set_header\s+{h}\s+\$remote_addr;", hdr, re.M):
        errors.append(f"header-overwrites.conf must overwrite {h} with $remote_addr")
if "$proxy_add_x_forwarded_for" in re.sub(r"(?m)^#.*$", "", hdr):
    errors.append("header-overwrites.conf must not use $proxy_add_x_forwarded_for")

upd = UPDATER.read_text(encoding="utf-8")
if "geo $realip_remote_addr $from_cloudflare" not in upd.replace("\\$", "$"):
    errors.append("update-cloudflare-ips.sh must generate the $realip_remote_addr geo map")
if re.search(r"printf 'allow %s;", upd):
    errors.append("update-cloudflare-ips.sh must not generate allow/deny lists")

if errors:
    print("nginx edge static check FAILED:", *errors, sep="\n  - ")
    sys.exit(1)
print("nginx edge static check OK")

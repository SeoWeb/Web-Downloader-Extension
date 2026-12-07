#!/usr/bin/env bash
# Generate mTLS leaf certificates for all gRPC services, signed by the
# EXISTING internal CA (deploy-pipeline-hardening 7A.3 / D10).
#
# CHANGE (7A.3): the CA key NO LONGER lives in (or is generated into) the
# certs/ directory — certs/ is bind-mounted read-only into every mTLS
# container, and a mounted CA key would let any compromised container mint
# identities. This script now READS the CA key from its protected location:
#
#   /root/pagepocket-ca/ca-key.pem        (0600 root:root, on prod after
#                                          scripts/prod/fix-cert-perms.sh --apply)
#   override: PAGEPOCKET_CA_KEY / PAGEPOCKET_CA_CERT env vars
#
# It FAILS LOUDLY when the CA key (or cert) is missing — silently minting a
# fresh CA would invalidate every deployed service cert at once (the old
# behavior of this script). It also verifies the key/cert pair matches before
# signing.
#
# On prod, rotation runs as root (the CA key is 0600 root:root):
#   sudo ./pagepocket/generate-certs.sh
#
# LOCAL DEV bootstrap (no /root/pagepocket-ca here — create a dev CA OUTSIDE
# certs/ and point the env vars at it; never copy dev certs to prod, README §9):
#   mkdir -p ~/pagepocket-dev-ca
#   openssl genrsa -out ~/pagepocket-dev-ca/ca-key.pem 4096
#   openssl req -new -x509 -days 3650 -key ~/pagepocket-dev-ca/ca-key.pem \
#     -out ~/pagepocket-dev-ca/ca.pem -subj "/CN=PagePocket Dev CA"
#   PAGEPOCKET_CA_KEY=~/pagepocket-dev-ca/ca-key.pem \
#   PAGEPOCKET_CA_CERT=~/pagepocket-dev-ca/ca.pem ./generate-certs.sh
#
# Service certs carry BOTH serverAuth and clientAuth: every backend service is
# also a gRPC CLIENT of its peers (shared/grpc_pool.py) and presents its
# SERVER_CERT as its client identity (shared/grpc_mtls.py falls back to
# SERVER_CERT when CLIENT_CERT is unset). A serverAuth-only cert is rejected
# by the peer's require_client_auth handshake ("unsupported certificate
# purpose"), so inter-service calls would fail.
#
# CERT_DIR may be overridden (e.g. CERT_DIR=/tmp/x ./generate-certs.sh) to
# write the leaf certs elsewhere than ./certs. The CA serial file is written
# into CERT_DIR (NOT next to the CA key) so /root/pagepocket-ca stays
# untouched by signing runs.
set -euo pipefail

CERT_DIR="${CERT_DIR:-$(dirname "$0")/certs}"
CA_KEY="${PAGEPOCKET_CA_KEY:-/root/pagepocket-ca/ca-key.pem}"
CA_CERT="${PAGEPOCKET_CA_CERT:-/root/pagepocket-ca/ca.pem}"
DAYS=3650

# --- the CA must exist; never (re)generate one here --------------------------
if [ ! -f "$CA_KEY" ]; then
  echo "ERROR: CA key not found at $CA_KEY." >&2
  echo "  This script signs leaf certs with the EXISTING CA — it deliberately no" >&2
  echo "  longer generates a CA (a fresh CA would break every deployed mTLS identity," >&2
  echo "  and the CA key must never live in the container-mounted certs/ dir)." >&2
  echo "  - On prod: the CA key is at /root/pagepocket-ca/ca-key.pem after" >&2
  echo "    scripts/prod/fix-cert-perms.sh --apply — run this script with sudo." >&2
  echo "  - For local dev: bootstrap a dev CA outside certs/ and point" >&2
  echo "    PAGEPOCKET_CA_KEY / PAGEPOCKET_CA_CERT at it (see the header of this script)." >&2
  exit 1
fi
if [ ! -f "$CA_CERT" ]; then
  echo "ERROR: CA certificate not found at $CA_CERT." >&2
  echo "  The CA cert is required to sign; it normally sits next to the key" >&2
  echo "  (set PAGEPOCKET_CA_CERT if yours lives elsewhere)." >&2
  exit 1
fi

# key/cert must be a matching pair (clear error beats a confusing signing failure)
key_mod="$(openssl rsa -noout -modulus -in "$CA_KEY" 2>/dev/null | sed 's/^Modulus=//')"
cert_mod="$(openssl x509 -noout -modulus -in "$CA_CERT" 2>/dev/null | sed 's/^Modulus=//')"
if [ -z "$key_mod" ] || [ "$key_mod" != "$cert_mod" ]; then
  echo "ERROR: $CA_CERT does not match $CA_KEY (modulus mismatch — wrong CA pair?)" >&2
  exit 1
fi

mkdir -p "$CERT_DIR"

echo "==> Using existing CA: $CA_CERT (key: $CA_KEY)"

generate_cert() {
  local name="$1"
  local san="$2"
  local usage="$3"   # server or client
  local key_out="$CERT_DIR/${name}-key.pem"
  local csr_out="$CERT_DIR/${name}.csr"
  local cert_out="$CERT_DIR/${name}.pem"

  echo "==> Generating cert for $name ($usage)..."

  openssl genrsa -out "$key_out" 2048 2>/dev/null
  openssl req -new -key "$key_out" -out "$csr_out" \
    -subj "/CN=${name}" 2>/dev/null

  local ext_file
  ext_file=$(mktemp)
  if [ "$usage" = "server" ]; then
    cat > "$ext_file" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=$san
EOF
  else
    cat > "$ext_file" <<EOF
authorityKeyIdentifier=keyid,issuer
basicConstraints=CA:FALSE
keyUsage=digitalSignature
extendedKeyUsage=clientAuth
EOF
  fi

  # Serial file lives in CERT_DIR (NOT beside the CA key) — signing must not
  # write anywhere into the protected CA directory.
  openssl x509 -req -days $DAYS -in "$csr_out" \
    -CA "$CA_CERT" -CAkey "$CA_KEY" \
    -CAserial "$CERT_DIR/ca.srl" -CAcreateserial \
    -out "$cert_out" -extfile "$ext_file" 2>/dev/null

  rm -f "$csr_out" "$ext_file"
}

# Server certs (for gRPC servers)
generate_cert "archive-service"  "DNS:archive-service,DNS:localhost,IP:127.0.0.1" "server"
generate_cert "auth-service"     "DNS:auth-service,DNS:localhost,IP:127.0.0.1"    "server"
generate_cert "library-service"  "DNS:library-service,DNS:localhost,IP:127.0.0.1" "server"
generate_cert "search-service"   "DNS:search-service,DNS:localhost,IP:127.0.0.1"  "server"
generate_cert "share-service"    "DNS:share-service,DNS:localhost,IP:127.0.0.1"   "server"

# Client certs (for gRPC clients / api-gateway / extension-server)
generate_cert "api-gateway"      "" "client"
generate_cert "extension-server" "" "client"

echo "==> Done. Leaf certificates written to $CERT_DIR/ (CA untouched at $(dirname "$CA_CERT"))"
ls -1 "$CERT_DIR/"

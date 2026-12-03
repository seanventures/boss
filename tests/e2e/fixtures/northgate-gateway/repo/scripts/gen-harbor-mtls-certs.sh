#!/bin/sh
# Generates a throwaway client CA + a client certificate/key signed by it,
# plus a server certificate/key for the gateway's own TLS listener, for
# demoing harbor-health's auth.type: mtls routes locally (make run-staging
# / run-prod). harbor-health.yaml's routes declare client_ca: /etc/ca.pem
# -- this script produces that file (plus a client cert/key a demo caller
# can present with curl --cert/--key, and a server cert/key for
# MTLS_CERT_FILE/MTLS_KEY_FILE) so the mTLS gap isn't just "no CA
# configured, route can never pass" in the compose demo environment.
#
# Usage: ./scripts/gen-harbor-mtls-certs.sh <output-dir>
# Writes: <output-dir>/ca.pem, <output-dir>/client.pem, <output-dir>/client-key.pem,
#         <output-dir>/server.pem, <output-dir>/server-key.pem
set -eu

out="${1:-./certs-harbor-mtls}"
mkdir -p "$out"

if [ -f "$out/ca.pem" ] && [ -f "$out/client.pem" ] && [ -f "$out/client-key.pem" ] \
   && [ -f "$out/server.pem" ] && [ -f "$out/server-key.pem" ]; then
  echo "gen-harbor-mtls-certs: $out already populated, leaving existing certs in place"
  exit 0
fi

ca_key="$out/ca-key.pem"

openssl genrsa -out "$ca_key" 2048 >/dev/null 2>&1
openssl req -x509 -new -nodes -key "$ca_key" -sha256 -days 365 \
  -subj "/CN=harbor-health-demo-ca" -out "$out/ca.pem" >/dev/null 2>&1

client_key="$out/client-key.pem"
openssl genrsa -out "$client_key" 2048 >/dev/null 2>&1
openssl req -new -key "$client_key" -subj "/CN=harbor-health-demo-client" \
  -out "$out/client.csr" >/dev/null 2>&1
openssl x509 -req -in "$out/client.csr" -CA "$out/ca.pem" -CAkey "$ca_key" \
  -CAcreateserial -out "$out/client.pem" -days 365 -sha256 \
  -extfile /dev/stdin <<'EOF' >/dev/null 2>&1
extendedKeyUsage = clientAuth
EOF
rm -f "$out/client.csr"

# Server certificate/key for the gateway's own TLS listener
# (MTLS_CERT_FILE/MTLS_KEY_FILE). Signed by the same demo CA so a single
# ca.pem value can be used both as the client-verification trust anchor
# and (by whoever curls the gateway with -k, as the other mock upstreams
# already require) for server identity in this throwaway demo setup.
server_key="$out/server-key.pem"
openssl genrsa -out "$server_key" 2048 >/dev/null 2>&1
openssl req -new -key "$server_key" -subj "/CN=gateway-staging" \
  -out "$out/server.csr" >/dev/null 2>&1
openssl x509 -req -in "$out/server.csr" -CA "$out/ca.pem" -CAkey "$ca_key" \
  -CAcreateserial -out "$out/server.pem" -days 365 -sha256 \
  -extfile /dev/stdin <<'EOF' >/dev/null 2>&1
extendedKeyUsage = serverAuth
subjectAltName = DNS:gateway-staging,DNS:gateway-production,DNS:localhost,IP:127.0.0.1
EOF
rm -f "$out/server.csr" "$out"/*.srl

echo "gen-harbor-mtls-certs: wrote $out/ca.pem, $out/client.pem, $out/client-key.pem, $out/server.pem, $out/server-key.pem"
echo "demo: curl --cacert $out/ca.pem --cert $out/client.pem --key $out/client-key.pem https://localhost:8081/v1/records"

#!/bin/bash
# Set up HTTPS/WSS termination for a public node surface — the chain RPC OR the media gateway.
#
# Run this ON the public node AFTER:
#   1. the upstream service is serving on 127.0.0.1:<port> (RPC 9944, or the media server e.g. 8066), and
#   2. an A record  <DOMAIN> -> <this node's public IP>  exists and has propagated (DNS-only / grey-cloud in
#      Cloudflare so the HTTP-01 challenge can reach this host on port 80).
#
# It installs nginx + certbot, proxies 443 (https + wss) to the local upstream, and gets a Let's Encrypt cert.
#
#   # chain RPC (default upstream):
#   sudo DOMAIN=<your-rpc-host> EMAIL=admin@<your-rpc-host> bash public-tls.sh
#   # media gateway (point at :8066, name the vhost):
#   sudo DOMAIN=<your-media-host> UPSTREAM=127.0.0.1:8066 VHOST=mnem-media bash public-tls.sh
set -euo pipefail
: "${DOMAIN:?set DOMAIN to your public host, e.g. rpc.example.com / media.example.com}"
EMAIL="${EMAIL:-admin@${DOMAIN#*.}}"
UPSTREAM="${UPSTREAM:-${RPC_UPSTREAM:-127.0.0.1:9944}}"   # the local service to front (RPC default; set for media)
VHOST="${VHOST:-mnem-rpc}"                                # nginx site name (use mnem-media for the gateway)
export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y nginx certbot python3-certbot-nginx

cat > /etc/nginx/sites-available/${VHOST} <<NGINX
map \$http_upgrade \$connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    server_name ${DOMAIN};

    client_max_body_size 0;   # don't cap body size (large media objects); harmless for RPC

    location / {
        proxy_pass http://${UPSTREAM};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$connection_upgrade;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_buffering off;      # stream responses (large sealed blobs); fine for RPC/wss too
        proxy_read_timeout 86400;
        proxy_send_timeout 86400;
    }
}
NGINX

ln -sf /etc/nginx/sites-available/${VHOST} /etc/nginx/sites-enabled/${VHOST}
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

# Obtain + install the certificate and have certbot rewrite the vhost for 443.
certbot --nginx -d "${DOMAIN}" --non-interactive --agree-tos -m "${EMAIL}" --redirect

systemctl reload nginx

# Say which key exchange this host really gives (PQ9a in docs/design/post-quantum.md). nginx needs no setting for
# it: its default (`ssl_ecdh_curve auto`) offers whatever the system OpenSSL offers, and OpenSSL offers the
# post-quantum hybrid X25519MLKEM768 from 3.5 (Debian 13 has it; Debian 12, Ubuntu 22.04 and 24.04 do not). Naming
# the group in the vhost on an older OpenSSL would only make `nginx -t` fail. A report: it never fails the setup.
key_exchange_report() {
  local version
  version="$(openssl version 2>/dev/null | cut -d' ' -f1-2)" || true
  if [ -z "$version" ]; then
    echo "key exchange: not checked (no openssl command here)"
  elif ! openssl list -tls-groups 2>/dev/null | grep -q X25519MLKEM768; then
    echo "key exchange: classical only. ${version} has no X25519MLKEM768 (3.5 or newer does):" \
         "traffic recorded now could be read by a future quantum computer. It needs a newer OS image."
  elif timeout 10 openssl s_client -connect 127.0.0.1:443 -servername "$1" -tls1_3 -groups X25519MLKEM768 -brief \
         </dev/null 2>&1 | grep -q 'CONNECTION ESTABLISHED'; then
    echo "key exchange: X25519MLKEM768 (post-quantum hybrid), for every client that offers it"
  else
    echo "key exchange: ${version} has X25519MLKEM768 but this host did not accept it: look for an" \
         "ssl_ecdh_curve line in /etc/nginx, and check that nginx listens on 127.0.0.1:443 and was restarted" \
         "after the OpenSSL upgrade."
  fi
}
key_exchange_report "${DOMAIN}" || true

echo "=== TLS ready: https://${DOMAIN}  (wss://${DOMAIN}) -> ${UPSTREAM} ==="
echo "test: curl -s -H 'Content-Type: application/json' -d '{\"id\":1,\"jsonrpc\":\"2.0\",\"method\":\"system_chain\"}' https://${DOMAIN}"

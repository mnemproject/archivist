#!/bin/bash
# metadata-guard.sh <node user> — keep the chain-node user OFF the GCE metadata server.
#
# The VM's service account can read the node seat's secret (install-host-pusher.sh grants it on that one
# secret). Any process that reaches the metadata server gets that account's token, so a node user that could
# reach it could read the seat's keys itself. This adds an OUTPUT rule, matched on the socket's owner uid,
# that REJECTs the node user's TCP (except DNS, port 53) to the metadata server's IPv4 address (169.254.169.254)
# and IPv6 address (fd20:ce::254; required when the VM has IPv6). Root, and every other uid, still reach it.
#
# Installed root:root 0755 as /opt/mnem-host-push/metadata-guard and run at every boot, before mnem-node, by
# mnem-metadata-guard.service (host-pusher-node-install.sh writes the unit). Idempotent: a rule already in
# place is not added twice. Uses iptables/ip6tables when present, else nftables (table inet mnem_guard).
# Exit 0 = the IPv4 rule is in place. host-push and the installer then PROVE it with
# `runuser -u <node user> -- curl … /token`, which must fail.
set -euo pipefail
U="${1:-mnem}"
[[ "$U" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || { echo "metadata-guard: bad user name" >&2; exit 2; }
UID_N="$(id -u "$U")" || { echo "metadata-guard: no user $U" >&2; exit 2; }
V4="169.254.169.254"
V6="fd20:ce::254"

# The VM has IPv6 when it holds a global or ULA address; then the IPv6 rule is REQUIRED, not best-effort.
has_v6(){ command -v ip >/dev/null && [ -n "$(ip -6 addr show scope global 2>/dev/null)" ]; }
# TCP only, and never port 53: the metadata address is also the VM's DNS resolver (and NTP is UDP), which
# the node user still needs. tcp-reset makes a blocked connect fail as "connection refused" (curl exit 7),
# which is the ONLY result host-push and the installer accept as proof.
MATCH=(-p tcp '!' --dport 53 -m owner --uid-owner "$UID_N" -j REJECT --reject-with tcp-reset)

if command -v iptables >/dev/null; then
  rule=(OUTPUT -d "$V4" "${MATCH[@]}")
  iptables -w -C "${rule[@]}" 2>/dev/null || iptables -w -I "${rule[@]:0:1}" 1 "${rule[@]:1}"
  echo "metadata-guard: iptables rejects uid $UID_N ($U) -> $V4 (tcp, not 53)"
  rule6=(OUTPUT -d "$V6" "${MATCH[@]}")
  if command -v ip6tables >/dev/null && { ip6tables -w -C "${rule6[@]}" 2>/dev/null \
       || ip6tables -w -I "${rule6[@]:0:1}" 1 "${rule6[@]:1}"; }; then
    echo "metadata-guard: ip6tables rejects uid $UID_N ($U) -> $V6 (tcp, not 53)"
  elif has_v6; then
    echo "metadata-guard: this VM has IPv6 but no IPv6 rule could be added; the metadata server is NOT guarded" >&2
    exit 1
  else
    echo "metadata-guard: no IPv6 rule (this VM has no global/ULA IPv6 address)"
  fi
elif command -v nft >/dev/null; then
  nft delete table inet mnem_guard 2>/dev/null || true
  nft -f - <<EOF
table inet mnem_guard {
  chain out {
    type filter hook output priority 0; policy accept;
    meta skuid $UID_N ip daddr $V4 tcp dport != 53 reject with tcp reset
    meta skuid $UID_N ip6 daddr $V6 tcp dport != 53 reject with tcp reset
  }
}
EOF
  echo "metadata-guard: nftables (inet mnem_guard) rejects uid $UID_N ($U) -> $V4, $V6 (tcp, not 53)"
else
  echo "metadata-guard: neither iptables nor nft is installed; cannot guard the metadata server" >&2
  exit 1
fi

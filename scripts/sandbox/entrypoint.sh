#!/bin/sh
# The api/worker entrypoint (IDENTITY.md §7.6). Starts as root ONLY to fence the sandbox uids,
# then becomes `boss` for good and execs the service.
#
#   1. Network: processes of the sandbox uid pool (61000-61999) may reach on loopback ONLY their
#      own per-uid allocated port range (BOSS_SANDBOX_LOOPBACK_PORTS, 21000-30999, 10 ports per
#      uid, owner-matched via CONNMARK so another uid squatting on the port cannot answer),
#      explicitly allowed loopback services (Docker DNS 127.0.0.11:53 and the BOSS model proxy on
#      BOSS_MODEL_PROXY_PORTS, 18300-18331), and on the container's own networks ONLY the BOSS API
#      (8000) and boss-egress (8090 git/API proxy, 8091 the allowlisted CONNECT proxy that is the
#      model gateway and package mirror route, and the link gateway's ports BOSS_LINK_PORTS,
#      18100-18199: one per cross-app link, F5). Other concurrent runs' loopback listeners and
#      control-plane loopback services (e.g. 5432, 6379, 8000, 8080, 8099) are rejected.
#      App previews listen in BOSS_PREVIEW_PORTS (19000-19999), refused to the pool even on
#      loopback: a build reaches another app's preview only through the link gateway, which
#      checks the build's link pass. Previews themselves run as a pool uid too (preview_service),
#      so the same rules fence them; the one exception is a preview's OWN port: pool uid
#      61000+i may reach port <first preview port>+i on loopback, which is the port
#      preview_service gives the preview holding that uid (an app calling itself, e.g. SSR).
#      Everything else — the database, Infisical, the host, the internet — is rejected.
#      BOSS_SANDBOX_NETWORK=enforce (default): when the rules cannot be installed (rootless
#      Docker, gVisor, some WSL2 and VPS kernels without iptables owner match), BOSS STILL STARTS,
#      says so loudly, and holds every build ("Sandbox unavailable") until the host is fixed: the
#      console, people and access keep working, and nothing ever runs unfenced.
#      `required` refuses to start instead. `off` skips the rules (builds then reach this
#      container's networks: your choice, reported by posture and boss doctor).
#   2. The run and shim roots exist, owned by boss, 0711 (a sandbox uid can traverse to its own
#      run directory, never list or enter another).
#   3. The identity key volume and the artifacts are boss-only.
#   4. The DATABASE MIGRATION, as the database owner (BOSSAPP-1535), when the environment names
#      the owner (BOSS_DB_OWNER_URL, the API's only): the schema, the app role boss_app and its
#      grants (boss_engine.db_roles migrate), then, in the background after the start and within
#      a budget, the owner's table-rewriting maintenance (… maintain). It runs as a uid of its own (BOSS_MIGRATE_UID, never
#      boss nor a sandbox uid), from a root-owned copy of the code (/opt/boss-owner: the boss
#      uid owns /app and could otherwise plant code the owner would run), with Python isolated
#      from the environment's paths. A failed migration stops the start; compose restarts it.
#   5. exec as boss, keeping in the bounding set only what boss-sandbox-exec's file capabilities
#      need; nothing else can ever be regained. The owner's URL and the role passwords are
#      removed from the service's environment first: the API connects as boss_app (DATABASE_URL).
set -eu

# Refuse restored state before privileged initialization or any application import.
python3 /usr/local/libexec/boss/recovery_guard.py --check

UID_RANGE="61000-61999"
RUN_ROOT="${BOSS_SANDBOX_RUN_ROOT:-/var/lib/boss/sandboxes}"
SHIM_ROOT="/run/boss-shim"
PORTS="${BOSS_SANDBOX_ALLOWED_PORTS:-8000,8090,8091}"
LINK_PORTS="$(echo "${BOSS_LINK_PORTS:-18100-18199}" | tr '-' ':')"
PREVIEW_PORTS="$(echo "${BOSS_PREVIEW_PORTS:-19000-19999}" | tr '-' ':')"
MODEL_PROXY_PORTS="$(echo "${BOSS_MODEL_PROXY_PORTS:-18300-18331}" | tr '-' ':')"
LOOPBACK_PORTS="$(echo "${BOSS_SANDBOX_LOOPBACK_PORTS:-21000-30999}" | tr '-' ':')"
LOOPBACK_PORT_STRIDE="${BOSS_SANDBOX_LOOPBACK_PORT_STRIDE:-10}"
LOOPBACK_ALLOWED_PORTS="${BOSS_SANDBOX_LOOPBACK_ALLOWED_PORTS:-}"
# Build services (build_services.py): the per-run Postgres server's port, never the BOSS
# database's 5432. A run reaches only its own database there (its own role; CONNECT revoked).
BSVC_PORT="${BOSS_BUILD_SERVICES_SANDBOX_PORT:-}"
case "$BSVC_PORT" in
  ''|5432) ;;
  *[!0-9]*) echo "boss: BOSS_BUILD_SERVICES_SANDBOX_PORT must be a port number; ignored" >&2 ;;
  *) PORTS="$PORTS,$BSVC_PORT" ;;
esac
MODE="${BOSS_SANDBOX_NETWORK:-enforce}"

# The install's enterprise network (extra CA, outbound proxy: scripts/install/with-extra-ca.sh),
# for the service and everything it starts. Fixed path in this image; absent, the service starts
# directly.
NETWORK_WRAPPER=/usr/local/libexec/boss/with-extra-ca
[ -x "$NETWORK_WRAPPER" ] || NETWORK_WRAPPER=

OWNER_ENV="BOSS_DB_OWNER_URL BOSS_APP_DB_PASSWORD BOSS_SELFTEST_DB_PASSWORD BOSS_BACKUP_DB_PASSWORD"
MIGRATE_UID="${BOSS_MIGRATE_UID:-60990}"
MIGRATE_CODE=/opt/boss-owner
[ -d "$MIGRATE_CODE/engine/boss_engine" ] || MIGRATE_CODE=/app
as_owner() {
  # $1: the db_roles step (migrate | maintain). -I: no PYTHONPATH, no user site, no current
  # directory on the path; only the root-owned copy below.
  step=$1
  set -- python3 -I -B -c "import sys; sys.path[:0] = ['$MIGRATE_CODE/engine', '$MIGRATE_CODE']; \
from boss_engine.db_roles import _main; raise SystemExit(_main(['$step']))"
  if [ "$(id -u)" = "0" ]; then
    set -- setpriv --reuid="$MIGRATE_UID" --regid="$MIGRATE_UID" --clear-groups --inh-caps=-all \
      --bounding-set=-all -- env HOME=/nonexistent BOSS_RUNTIME_USER= "$@"
  fi
  cd / && exec "$@"
}
migrate_as_owner() {
  [ -n "${BOSS_DB_OWNER_URL:-}" ] || return 0
  (as_owner migrate) || { echo "boss: the database migration failed (above); not starting" >&2; exit 1; }
  # The table-rewriting maintenance, once, AFTER the start, within its budget, in the background
  # (db_roles.maintain: BOSS_OWNER_MAINTENANCE_DELAY_SECONDS, BOSS_OWNER_MAINTENANCE_BUDGET_SECONDS).
  # Only as its own uid: started without root it would run, holding the owner's URL, under the
  # service's own uid for as long as the service lives, so it is skipped (a root start runs it).
  if [ "$(id -u)" = "0" ]; then
    (as_owner maintain) </dev/null &
  else
    echo "boss: not started as root: the owner's start-up maintenance is skipped" >&2
  fi
}
without_owner_env() {
  set -- env
  for name in $OWNER_ENV; do set -- "$@" -u "$name"; done
  printf '%s ' "$@"
}

if [ "$(id -u)" != "0" ]; then
  migrate_as_owner
  exec $(without_owner_env) $NETWORK_WRAPPER "$@"
fi

ipv6_unavailable() {
  # Missing rules are safe only when the kernel cannot create an IPv6 socket.
  # An empty address list or disabled interface is not proof: another interface may appear.
  python3 - <<'PY'
import errno
import socket
import sys
try:
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
except OSError as exc:
    sys.exit(0 if exc.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT) else 1)
else:
    sock.close()
    sys.exit(1)
PY
}

fence_ipv6() {
  if ipv6_unavailable; then
    return 0
  fi
  command -v ip6tables >/dev/null 2>&1 || return 1
  ip6tables -L >/dev/null 2>&1 || return 1
  ip6tables -N BOSS_SANDBOX 2>/dev/null || ip6tables -F BOSS_SANDBOX || return 1
  ip6tables -D OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY 2>/dev/null || true
  ip6tables -D OUTPUT -m owner --uid-owner "$UID_RANGE" -j BOSS_SANDBOX 2>/dev/null || true
  # The same preview and per-uid loopback isolation rules on ::1 (a Node/Python app listening on
  # `::` is reachable there too). preview_self_rules and sandbox_loopback_rules are defined by
  # fence_network, which runs first.
  # A missing or failed ip6tables-restore must not be skipped: IPv4 success is not a fence.
  preview_self_rules | ip6tables-restore --noflush || return 1
  sandbox_loopback_rules ipv6 | ip6tables-restore --noflush || return 1
  ip6tables -A BOSS_SANDBOX -o lo -p tcp -m connmark --mark 0x5B400000/0xFFC00000 -j REJECT --reject-with tcp-reset || return 1
  ip6tables -A BOSS_SANDBOX -o lo -p tcp --syn -m conntrack --ctstate INVALID -j REJECT --reject-with tcp-reset || return 1
  ip6tables -A BOSS_SANDBOX -p tcp --dport "$PREVIEW_PORTS" -j BOSS_PREVIEW_SELF || return 1
  ip6tables -A BOSS_SANDBOX -p tcp --dport "$PREVIEW_PORTS" -j REJECT || return 1
  ip6tables -A BOSS_SANDBOX -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || return 1
  ip6tables -A BOSS_SANDBOX -o lo -d ::1/128 -j BOSS_SANDBOX_LO || return 1
  ip6tables -A BOSS_SANDBOX -j REJECT || return 1
  ip6tables -A OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY || return 1
  ip6tables -A OUTPUT -m owner --uid-owner "$UID_RANGE" -j BOSS_SANDBOX || return 1
  # Do not issue the fenced marker unless the required rules can also be read back.
  ip6tables -C BOSS_SANDBOX -o lo -d ::1/128 -j BOSS_SANDBOX_LO || return 1
  ip6tables -C BOSS_SANDBOX -j REJECT || return 1
  ip6tables -C OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY || return 1
  ip6tables -C OUTPUT -m owner --uid-owner "$UID_RANGE" -j BOSS_SANDBOX || return 1
}

fence_network() {
  command -v iptables >/dev/null 2>&1 || return 1
  iptables -N BOSS_SANDBOX 2>/dev/null || iptables -F BOSS_SANDBOX || return 1
  iptables -D OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY 2>/dev/null || true
  iptables -D OUTPUT -m owner --uid-owner "$UID_RANGE" -j BOSS_SANDBOX 2>/dev/null || true
  lo_proxy_ports="${MODEL_PROXY_PORTS:-${BOSS_MODEL_PROXY_PORTS:-18300-18331}}"
  case "$lo_proxy_ports" in *-*) lo_proxy_ports="${lo_proxy_ports%%-*}:${lo_proxy_ports#*-}" ;; esac
  lo_ports="${LOOPBACK_PORTS:-${BOSS_SANDBOX_LOOPBACK_PORTS:-21000-30999}}"
  case "$lo_ports" in *-*) lo_ports="${lo_ports%%-*}:${lo_ports#*-}" ;; esac
  lo_stride="${LOOPBACK_PORT_STRIDE:-${BOSS_SANDBOX_LOOPBACK_PORT_STRIDE:-10}}"
  lo_extra_ports="${LOOPBACK_ALLOWED_PORTS:-${BOSS_SANDBOX_LOOPBACK_ALLOWED_PORTS:-}}"
  # A TEST'S OWN EPHEMERAL LISTENER (G22): `listen(0)`, supertest and Playwright's webServer bind
  # a kernel-chosen port (net.ipv4.ip_local_port_range) on loopback and connect to it from the
  # same process tree. Each pool uid may open loopback connections to that range on 127.0.0.1 /
  # ::1 only (never the container's own address), marked with its uid like its slice, and the
  # reply rule below refuses any answer from a socket another uid owns: the control plane's and
  # other runs' ephemeral listeners stay unreachable, and the client is reset (refused), never
  # left hanging. BOSS_SANDBOX_EPHEMERAL_PORTS=off turns it off; LOW-HIGH overrides the range.
  lo_ephemeral="${EPHEMERAL_PORTS:-${BOSS_SANDBOX_EPHEMERAL_PORTS:-}}"
  if [ -z "$lo_ephemeral" ] && [ -r /proc/sys/net/ipv4/ip_local_port_range ]; then
    # cat, not `read`: a sysctl file answers only a whole read (dash reads byte by byte and
    # gets the first digit).
    e_range="$(cat /proc/sys/net/ipv4/ip_local_port_range 2>/dev/null)" || e_range=""
    set -- $e_range
    if [ "$#" -eq 2 ]; then lo_ephemeral="$1-$2"; fi
  fi
  case "$lo_ephemeral" in
    off|'') lo_ephemeral="" ;;
    *[!0-9:-]*|*[-:]*[-:]*) echo "boss: BOSS_SANDBOX_EPHEMERAL_PORTS must be LOW-HIGH or off; ignored" >&2; lo_ephemeral="" ;;
    *-*) lo_ephemeral="${lo_ephemeral%%-*}:${lo_ephemeral#*-}" ;;
  esac
  # Loopback isolation (BOSSAPP-1537): concurrent builds share the api/worker container, so a
  # blanket `-o lo -d 127.0.0.0/8 -j ACCEPT` would expose other runs' loopback listeners and
  # control-plane loopback services (DB, Redis, API, admin ports). Previews first: no build or
  # preview reaches an app's preview directly, on any address (F5 §5.4), except a preview its own
  # port on loopback (BOSS_PREVIEW_SELF, one rule per uid). Then loopback traffic is routed
  # through BOSS_SANDBOX_LO, which permits only explicitly allowed loopback services (Docker DNS
  # 127.0.0.11:53, the model proxy ports, and any explicit operator allowlist) plus each uid's
  # own disjoint loopback port slice with CONNMARK owner-match reply enforcement.
  preview_self_rules() {
    uid_low=${UID_RANGE%%-*}; uid_high=${UID_RANGE##*-}
    port_low=${PREVIEW_PORTS%%:*}; port_high=${PREVIEW_PORTS##*:}
    echo "*filter"
    echo ":BOSS_PREVIEW_SELF - [0:0]"
    i=0
    while [ $((uid_low + i)) -le "$uid_high" ] && [ $((port_low + i)) -le "$port_high" ]; do
      echo "-A BOSS_PREVIEW_SELF -o lo -p tcp -m owner --uid-owner $((uid_low + i)) --dport $((port_low + i)) -j ACCEPT"
      i=$((i + 1))
    done
    echo "COMMIT"
  }
  sandbox_loopback_rules() {
    family="${1:-ipv4}"
    uid_low=${UID_RANGE%%-*}; uid_high=${UID_RANGE##*-}
    port_low=${lo_ports%%:*}; port_high=${lo_ports##*:}
    stride="${lo_stride:-10}"
    if [ "$family" = "ipv6" ]; then
      lo_dst="::1/128"
    else
      lo_dst="127.0.0.1/32"
    fi
    echo "*filter"
    echo ":BOSS_SANDBOX_LO - [0:0]"
    echo ":BOSS_SANDBOX_LO_REPLY - [0:0]"
    echo ":BOSS_SANDBOX_LO_DENY - [0:0]"
    # A reply from a socket another uid owns, on a connection a pool uid opened: dropped, and
    # the connection marked DENIED (0x00400000 over the pool's 0x5B000000+i), so the client's
    # next packet (its SYN retransmit) is reset by BOSS_SANDBOX: refused, not a hang.
    # A reset passes (no payload; the kernel's own RST for a closed port has no owner): a
    # connect to a port nothing listens on is refused at once.
    echo "-A BOSS_SANDBOX_LO_DENY -p tcp --tcp-flags RST RST -j RETURN"
    echo "-A BOSS_SANDBOX_LO_DENY -j CONNMARK --or-mark 0x00400000"
    echo "-A BOSS_SANDBOX_LO_DENY -j DROP"
    if [ "$family" = "ipv4" ]; then
      # Docker's embedded DNS: its nat OUTPUT rules (DOCKER_OUTPUT) DNAT 127.0.0.11:53 to a random
      # high port BEFORE this filter chain sees the packet, so `--dport 53` never matches and every
      # name lookup from a sandbox uid fails (EAI_AGAIN). Match the connection's ORIGINAL
      # destination instead: only what was sent to 127.0.0.11:53 passes, never the high port
      # itself. It also matches when nothing DNATs (the original and the seen tuple are equal).
      echo "-A BOSS_SANDBOX_LO -o lo -d 127.0.0.11/32 -p udp -m conntrack --ctorigdst 127.0.0.11 --ctorigdstport 53 -j ACCEPT"
      echo "-A BOSS_SANDBOX_LO -o lo -d 127.0.0.11/32 -p tcp -m conntrack --ctorigdst 127.0.0.11 --ctorigdstport 53 -j ACCEPT"
    fi
    if [ -n "$lo_proxy_ports" ]; then
      echo "-A BOSS_SANDBOX_LO -o lo -d $lo_dst -p tcp --dport $lo_proxy_ports -j ACCEPT"
    fi
    if [ -n "$lo_extra_ports" ]; then
      echo "-A BOSS_SANDBOX_LO -o lo -d $lo_dst -p tcp -m multiport --dports $lo_extra_ports -j ACCEPT"
    fi
    i=0
    while [ $((uid_low + i)) -le "$uid_high" ]; do
      u=$((uid_low + i))
      p_start=$((port_low + i * stride))
      p_end=$((p_start + stride - 1))
      [ "$p_start" -gt "$port_high" ] && break
      [ "$p_end" -gt "$port_high" ] && p_end="$port_high"
      mark=$((0x5B000000 + i))
      dports="$p_start:$p_end${lo_ephemeral:+,$lo_ephemeral}"
      echo "-A BOSS_SANDBOX_LO -o lo -d $lo_dst -p tcp -m owner --uid-owner $u -m multiport --dports $dports -m conntrack --ctstate NEW -j CONNMARK --set-xmark $mark/0xffffffff"
      echo "-A BOSS_SANDBOX_LO -o lo -d $lo_dst -p tcp -m owner --uid-owner $u -m multiport --dports $dports -j ACCEPT"
      # Socketless packets (the kernel's own RST for a port nothing listens on, a TIME_WAIT
      # ACK) carry no payload and pass, so a connect to a closed port is refused at once.
      # Masked past the DENIED bit, so the listener's retransmitted SYN-ACK is refused too.
      echo "-A BOSS_SANDBOX_LO_REPLY -m connmark --mark $mark/0xffbfffff -m owner --socket-exists ! --uid-owner $u -j BOSS_SANDBOX_LO_DENY"
      i=$((i + 1))
    done
    echo "-A BOSS_SANDBOX_LO -j REJECT"
    echo "COMMIT"
  }
  preview_self_rules | iptables-restore --noflush || return 1
  sandbox_loopback_rules ipv4 | iptables-restore --noflush || return 1
  iptables -A BOSS_SANDBOX -o lo -p tcp -m connmark --mark 0x5B400000/0xFFC00000 -j REJECT --reject-with tcp-reset || return 1
  iptables -A BOSS_SANDBOX -o lo -p tcp --syn -m conntrack --ctstate INVALID -j REJECT --reject-with tcp-reset || return 1
  iptables -A BOSS_SANDBOX -p tcp --dport "$PREVIEW_PORTS" -j BOSS_PREVIEW_SELF || return 1
  iptables -A BOSS_SANDBOX -p tcp --dport "$PREVIEW_PORTS" -j REJECT || return 1
  iptables -A BOSS_SANDBOX -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || return 1
  iptables -A BOSS_SANDBOX -o lo -d 127.0.0.0/8 -j BOSS_SANDBOX_LO || return 1
  # The container's own (non-default-route) networks: the compose network, by subnet.
  for net in $(python3 - <<'PY'
import socket, struct
with open("/proc/net/route") as fh:
    next(fh)
    for line in fh:
        f = line.split()
        dest, mask = int(f[1], 16), int(f[7], 16)
        if dest == 0 or mask == 0:
            continue
        print(f"{socket.inet_ntoa(struct.pack('<I', dest))}/{bin(mask).count('1')}")
PY
  ); do
    iptables -A BOSS_SANDBOX -d "$net" -p tcp -m multiport --dports "$PORTS,$LINK_PORTS" -j ACCEPT || return 1
  done
  iptables -A BOSS_SANDBOX -j REJECT || return 1
  iptables -A OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY || return 1
  iptables -A OUTPUT -m owner --uid-owner "$UID_RANGE" -j BOSS_SANDBOX || return 1
  iptables -C BOSS_SANDBOX -o lo -d 127.0.0.0/8 -j BOSS_SANDBOX_LO || return 1
  iptables -C OUTPUT -o lo -j BOSS_SANDBOX_LO_REPLY || return 1
  fence_ipv6 || return 1
}

# THE SEALED SUB-POOL (the Acceptance Agent's sandbox, sandbox_identity.SEALED_BASE..): the top
# 100 pool uids get their own chain AHEAD of the pool's, LOOPBACK ONLY — not the BOSS API on the
# compose network, not boss-egress or its CONNECT proxy, not Docker's DNS (127.0.0.11, a way out
# by name), not any app preview. The API refuses a sealed sandbox without .network-sealed.
SEALED_RANGE="$(( ${UID_RANGE%%-*} + 900 ))-${UID_RANGE##*-}"
# LOOPBACK ONLY TO ITS OWN LISTENERS (BOSSAPP-1318). A per-session network namespace would be
# cleanest, but Docker's default seccomp refuses unshare(CLONE_NEWNET) without CAP_SYS_ADMIN. So
# every loopback connection a sealed uid OPENS is marked with that uid (BOSS_SEALED_OWN,
# CONNMARK), and any packet sent on a marked connection by ANOTHER socket owner — another run's
# dev server, a runtime service, BOSS itself answering — is rejected (BOSS_SEALED_REPLY). The
# session's own server (same uid) still answers; a listener of any other uid never completes.
sealed_own_rules() {
  low=${SEALED_RANGE%%-*}; high=${SEALED_RANGE##*-}
  echo "*filter"
  echo ":BOSS_SEALED_OWN - [0:0]"
  echo ":BOSS_SEALED_REPLY - [0:0]"
  i=0
  while [ $((low + i)) -le "$high" ]; do
    mark=$((0x5EA10000 + i))
    echo "-A BOSS_SEALED_OWN -m owner --uid-owner $((low + i)) -m conntrack --ctstate NEW -j CONNMARK --set-xmark $mark/0xffffffff"
    # Inbound (N3): a sealed uid never answers a connection it did not open itself — another
    # uid connecting to the session's listener never completes the handshake.
    echo "-A BOSS_SEALED_OWN -m owner --uid-owner $((low + i)) -m connmark ! --mark $mark/0xffffffff -j REJECT"
    echo "-A BOSS_SEALED_REPLY -m connmark --mark $mark/0xffffffff -m owner ! --uid-owner $((low + i)) -j REJECT"
    i=$((i + 1))
  done
  echo "COMMIT"
}

# THE SAME MARKS IN NATIVE NFTABLES, for a kernel without xt_connmark (Docker Desktop's WSL2
# kernel on Windows: iptables answers "Extension CONNMARK revision 0 not supported"). nftables'
# own `ct mark` needs only conntrack. One inet table (IPv4 and IPv6), hooked on output just ahead
# of iptables' filter chains, sends loopback traffic through two chains named like the iptables
# ones, holding both halves for every sealed uid:
#   BOSS_SEALED_REPLY: any loopback packet on a connection uid U opened, sent by another owner
#   BOSS_SEALED_OWN:   U's loopback connections are marked U when they open; anything else U sends
#                      on loopback (an answer to another uid's connection) is refused
# A reject here is final; an accept goes on to iptables' BOSS_SEALED, which applies the rest.
# NOT IDENTICAL TO xt_owner: `meta skuid` only matches a packet that has a full socket, so
# `meta skuid != U` never matches a socketless packet (a kernel RST, a TIME_WAIT ACK), where
# iptables' `! --uid-owner` does. Those carry no payload, so no data path opens, but the nft
# REPLY rule lets them through where the iptables one rejects them.
sealed_own_nft() {
  low=${SEALED_RANGE%%-*}; high=${SEALED_RANGE##*-}
  echo "add table inet boss_sealed"
  echo "delete table inet boss_sealed"
  echo "table inet boss_sealed {"
  echo "  chain BOSS_SEALED_REPLY {"
  i=0
  while [ $((low + i)) -le "$high" ]; do
    echo "    ct mark $((0x5EA10000 + i)) meta skuid != $((low + i)) reject"
    i=$((i + 1))
  done
  echo "  }"
  echo "  chain BOSS_SEALED_OWN {"
  i=0
  while [ $((low + i)) -le "$high" ]; do
    mark=$((0x5EA10000 + i))
    echo "    meta skuid $((low + i)) ct state new ct mark set $mark"
    echo "    meta skuid $((low + i)) ct mark != $mark reject"
    i=$((i + 1))
  done
  echo "  }"
  echo "  chain output {"
  echo "    type filter hook output priority -1; policy accept;"
  echo "    oifname \"lo\" jump BOSS_SEALED_REPLY"
  echo "    oifname \"lo\" jump BOSS_SEALED_OWN"
  echo "  }"
  echo "}"
}

# Whether an iptables-restore error says the kernel lacks CONNMARK / the connmark or conntrack
# match — the only failure the nftables marks stand in for. Any other error (a lock, a backend
# mismatch, a chain already there) is a real fault and fails the seal closed. So does an
# iptables-nft build that prints only "iptables-restore: line N failed" without the extension
# warning: every rule line uses connmark, so the line number cannot tell a missing CONNMARK from
# anything else, and an unexplained failure is never taken as permission to fall back.
missing_connmark() {
  case "$1" in
    *[Cc][Oo][Nn][Nn][Mm][Aa][Rr][Kk]*|*[Cc][Oo][Nn][Nn][Tt][Rr][Aa][Cc][Kk]*) return 0 ;;
  esac
  return 1
}

seal_network() {
  # The marks: iptables' CONNMARK, else native nftables (sealed_own_nft); neither, no seal.
  if restore_err="$(sealed_own_rules | iptables-restore --noflush 2>&1)"; then
    SEALED_MARKS=iptables
  elif ! missing_connmark "$restore_err"; then
    echo "boss: sealed sandbox: iptables-restore failed (not a missing CONNMARK; no fallback):" >&2
    printf '%s\n' "$restore_err" >&2
    return 1
  else
    echo "boss: sealed sandbox: iptables cannot load CONNMARK/conntrack here:" >&2
    printf '%s\n' "$restore_err" >&2
    if ! command -v nft >/dev/null 2>&1; then
      echo "boss: sealed sandbox: and nft is not installed, so there is no seal." >&2
      return 1
    fi
    if ! nft_err="$(sealed_own_nft | nft -f - 2>&1)"; then
      echo "boss: sealed sandbox: the nftables marks failed too:" >&2
      printf '%s\n' "$nft_err" >&2
      return 1
    fi
    SEALED_MARKS=nft
    echo "boss: sealed sandbox: its loopback marks are native nftables instead (table inet boss_sealed)" >&2
  fi
  iptables -D OUTPUT -o lo -j BOSS_SEALED_REPLY 2>/dev/null || true
  iptables -N BOSS_SEALED 2>/dev/null || iptables -F BOSS_SEALED || return 1
  iptables -D OUTPUT -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED 2>/dev/null || true
  iptables -A BOSS_SEALED -d 127.0.0.11/32 -j REJECT || return 1
  iptables -A BOSS_SEALED -p tcp --dport "$PREVIEW_PORTS" -j REJECT || return 1
  # BOSS's own service ports (the API, egress, link ports) even on loopback.
  iptables -A BOSS_SEALED -p tcp -m multiport --dports "$PORTS" -j REJECT || return 1
  # The link gateway's ports (one per cross-app link): never from the acceptance sandbox.
  iptables -A BOSS_SEALED -p tcp --dport "$LINK_PORTS" -j REJECT || return 1
  if [ "$SEALED_MARKS" = iptables ]; then
    iptables -A BOSS_SEALED -o lo -j BOSS_SEALED_OWN || return 1
  fi
  # TCP only (N2): a one-way UDP datagram needs no reply, so the reply rule cannot stop it.
  iptables -A BOSS_SEALED -o lo -d 127.0.0.0/8 -p tcp -j ACCEPT || return 1
  iptables -A BOSS_SEALED -j REJECT || return 1
  iptables -I OUTPUT 1 -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED || return 1
  if [ "$SEALED_MARKS" = iptables ]; then
    iptables -I OUTPUT 1 -o lo -j BOSS_SEALED_REPLY || return 1
    iptables -C OUTPUT -o lo -j BOSS_SEALED_REPLY || return 1
    iptables -C BOSS_SEALED -o lo -j BOSS_SEALED_OWN || return 1
  else
    nft list chain inet boss_sealed output >/dev/null || return 1
    nft list chain inet boss_sealed BOSS_SEALED_REPLY >/dev/null || return 1
    nft list chain inet boss_sealed BOSS_SEALED_OWN >/dev/null || return 1
  fi
  iptables -C BOSS_SEALED -p tcp --dport "$LINK_PORTS" -j REJECT || return 1
  iptables -C BOSS_SEALED -j REJECT || return 1
  iptables -C OUTPUT -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED || return 1
  if ! ipv6_unavailable; then
    # nftables' inet table already covers IPv6 loopback.
    if [ "$SEALED_MARKS" = iptables ]; then
      sealed_own_rules | ip6tables-restore --noflush || return 1
    fi
    ip6tables -D OUTPUT -o lo -j BOSS_SEALED_REPLY 2>/dev/null || true
    ip6tables -N BOSS_SEALED 2>/dev/null || ip6tables -F BOSS_SEALED || return 1
    ip6tables -D OUTPUT -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED 2>/dev/null || true
    ip6tables -A BOSS_SEALED -p tcp --dport "$PREVIEW_PORTS" -j REJECT || return 1
    ip6tables -A BOSS_SEALED -p tcp -m multiport --dports "$PORTS" -j REJECT || return 1
    ip6tables -A BOSS_SEALED -p tcp --dport "$LINK_PORTS" -j REJECT || return 1
    if [ "$SEALED_MARKS" = iptables ]; then
      ip6tables -A BOSS_SEALED -o lo -j BOSS_SEALED_OWN || return 1
    fi
    ip6tables -A BOSS_SEALED -o lo -d ::1/128 -p tcp -j ACCEPT || return 1
    ip6tables -A BOSS_SEALED -j REJECT || return 1
    ip6tables -I OUTPUT 1 -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED || return 1
    if [ "$SEALED_MARKS" = iptables ]; then
      ip6tables -I OUTPUT 1 -o lo -j BOSS_SEALED_REPLY || return 1
      ip6tables -C OUTPUT -o lo -j BOSS_SEALED_REPLY || return 1
    fi
    ip6tables -C OUTPUT -m owner --uid-owner "$SEALED_RANGE" -j BOSS_SEALED || return 1
  fi
}

mkdir -p "$SHIM_ROOT"
rm -f "$SHIM_ROOT/.network-fenced" "$SHIM_ROOT/.network-unfenced" "$SHIM_ROOT/.network-sealed"
case "$MODE" in
  off) echo "boss: BOSS_SANDBOX_NETWORK=off — sandboxed builds can reach this container's networks" >&2 ;;
  *)
    if ! fence_network; then
      echo "boss: ************************************************************************" >&2
      echo "boss: could not install the sandbox network rules (needs IPv4 and usable IPv6" >&2
      echo "boss: iptables with the owner" >&2
      echo "boss: match, and cap_add NET_ADMIN). Rootless Docker, gVisor and some WSL2 and VPS" >&2
      echo "boss: kernels cannot do this." >&2
      if [ "$MODE" = "required" ]; then
        echo "boss: BOSS_SANDBOX_NETWORK=required: refusing to start." >&2
        exit 1
      fi
      echo "boss: BOSS IS STARTING WITHOUT IT: builds are held until this is fixed. Everything" >&2
      echo "boss: else works. Fix the host, or set BOSS_SANDBOX_NETWORK=off in .env if you accept" >&2
      echo "boss: builds reaching this container's networks. See docs/community/SANDBOX.md." >&2
      echo "boss: ************************************************************************" >&2
      # Read by the API (sandbox_identity.network_problem) and boss doctor: why builds are held.
      echo "IPv4/IPv6 owner-match rules could not be installed" > "$SHIM_ROOT/.network-unfenced"
      chmod 0444 "$SHIM_ROOT/.network-unfenced"
    else
    # The API refuses to start an isolated build without this marker (sandbox_identity.available).
    : > "$SHIM_ROOT/.network-fenced"
    chown root:root "$SHIM_ROOT/.network-fenced"
    chmod 0444 "$SHIM_ROOT/.network-fenced"
    # The Acceptance Agent's loopback-only sandbox: refused (never unsealed) without this marker.
    if seal_network; then
      : > "$SHIM_ROOT/.network-sealed"
      chown root:root "$SHIM_ROOT/.network-sealed"
      chmod 0444 "$SHIM_ROOT/.network-sealed"
    else
      echo "boss: the sealed (loopback-only) acceptance sandbox rules could not be installed;" >&2
      echo "boss: acceptance checks that run commands are refused until they are." >&2
    fi
    fi ;;
esac

# --- heal_ownership (begin) ---------------------------------------------------------------------
# Heal what a root `docker compose exec api …` wrote before BOSS code dropped root on import
# (boss_engine/_runtime_user.py): an install seeded as root failed its first build on a root-owned
# artifact directory. This runs AS ROOT over volumes other containers write, so it NEVER follows a
# symlink (D2): find -P never descends one and -xdev never leaves the volume; only real
# directories and regular files are chowned (a planted link is skipped, never its target); and
# chown -h, run by -execdir from inside each directory, never dereferences the name it is given.
heal_ownership() {
  find -P "$1" -xdev -mindepth 1 \( -type d -o -type f \) ! -user "$2" \
    -execdir chown -h "$2:$2" {} + 2>/dev/null || true
}
# --- heal_ownership (end) -----------------------------------------------------------------------

mkdir -p "$RUN_ROOT" "$SHIM_ROOT"
chown boss:boss "$RUN_ROOT" "$SHIM_ROOT"
chmod 0711 "$RUN_ROOT" "$SHIM_ROOT"
for d in /var/lib/boss/identity /var/lib/boss/artifacts; do
  if [ -d "$d" ] && [ ! -L "$d" ]; then
    chown -h boss:boss "$d"; chmod 0750 "$d"
    heal_ownership "$d" boss
  fi
done
chmod 0700 /var/lib/boss/identity 2>/dev/null || true

# The build-services superuser's password (build_services.py; the build-services container reads
# it as root). Generated once, here, as root; readable by boss only — never by a sandbox uid.
if [ -n "${BOSS_BUILD_SERVICES_PG_PASSWORD_FILE:-}" ]; then
  bsvc_dir=$(dirname "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE")
  if [ -d "$bsvc_dir" ] && [ ! -L "$bsvc_dir" ] && [ ! -L "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE" ]; then
    if [ ! -s "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE" ]; then
      (umask 077; head -c 64 /dev/urandom | od -An -tx1 | tr -d ' \n' | head -c 48 \
        > "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE")
    fi
    chown -h boss:boss "$bsvc_dir" "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE"
    chmod 0700 "$bsvc_dir"; chmod 0400 "$BOSS_BUILD_SERVICES_PG_PASSWORD_FILE"
  fi
fi

migrate_as_owner

exec setpriv --reuid=boss --regid=boss --init-groups --inh-caps=-all \
  --bounding-set=-all,+setuid,+setgid,+chown,+fowner -- $(without_owner_env) $NETWORK_WRAPPER "$@"

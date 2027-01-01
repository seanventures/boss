#!/usr/bin/env bash
# THE AIR-GAPPED REFERENCE DEPLOYMENT, INSTALLED (Phase 6 exit; workflow deploy-e2e, job airgap).
#
#   deploy/e2e/airgap-install.sh --bundle DIR [--work DIR] [--keep]
#
# DIR is what deploy/airgap/export-images.sh --source wrote on the connected side. This script
# plays the machine inside the boundary:
#
#   1. A Docker-in-Docker "machine" starts on the default network, only long enough to add the
#      installer's own tools (bash, git, python3, make, curl: what a prepared VM image has).
#   2. It is then DISCONNECTED and attached to a network created with `--internal` (no route out
#      of the host), its DNS pointed at an address nobody answers, and a default route through
#      that network, so ANY packet for the outside leaves through one interface, where an
#      iptables rule counts it (and the internal network drops it).
#   3. Inside: import-images.sh --bundle (checksums, docker load), `git clone` of the source
#      bundle, then the documented offline install: BOSS_PRELOADED_IMAGES=1 ./install.sh
#      --no-install-deps --no-discover --no-local-model --skip-model-key --yes.
#   4. It asserts the API answers /health, offline-check.sh passes on the install's .env, and the
#      counter is ZERO: no outbound connection (and no DNS lookup of an outside name) was attempted
#      by the installer or by anything BOSS started.
#
# Needs docker on the host and permission to run a privileged container. No model, no credential.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BUNDLE=""
WORK="${RUNNER_TEMP:-/tmp}/boss-airgap"
KEEP=0
NAME=boss-airgap-machine
NET=boss-airgap-internal
SUBNET=172.30.99.0/24
MACHINE_IP=172.30.99.10
GATEWAY=172.30.99.1
NOBODY_DNS=172.30.99.53
DIND_IMAGE="${BOSS_DIND_IMAGE:-docker:27.5.1-dind}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle) BUNDLE="${2:?--bundle needs a directory}"; shift 2 ;;
    --work) WORK="${2:?--work needs a directory}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    *) echo "airgap-install: unknown option $1" >&2; exit 2 ;;
  esac
done
[[ -d "$BUNDLE" && -f "$BUNDLE/boss-source.bundle" ]] ||
  { echo "airgap-install: --bundle DIR must hold an export made with --source" >&2; exit 2; }
BUNDLE="$(cd "$BUNDLE" && pwd -P)"
mkdir -p "$WORK/docker" "$WORK/home"

in_machine() { docker exec -i -e HOME=/work/home "$NAME" "$@"; }
counter() {  # packets that tried to leave through the boundary interface
  in_machine sh -c '{ for c in OUTPUT DOCKER-USER; do iptables -w -L $c -v -n -x; done
    for c in OUTPUT FORWARD; do ip6tables -w -L $c -v -n -x; done; } 2>/dev/null |
    awk "\$3 == \"BOSS_OUT\" {n += \$1} END {print n+0}"'
}
cleanup() {
  rc=$?
  if [[ $rc -ne 0 ]]; then
    echo "::group::the machine's containers"; in_machine docker ps -a 2>&1 || true; echo "::endgroup::"
    for svc in api worker egress db; do
      echo "::group::logs $svc"
      in_machine sh -c "docker logs -t --tail 120 \$(docker ps -aq --filter label=com.docker.compose.service=$svc | head -1)" 2>&1 || true
      echo "::endgroup::"
    done
    echo "::group::outbound attempts (iptables)"; in_machine sh -c 'iptables -w -L OUTPUT -v -n -x; iptables -w -L DOCKER-USER -v -n -x' 2>&1 || true; echo "::endgroup::"
  fi
  if [[ "$KEEP" -eq 0 ]]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
  fi
  exit $rc
}
trap cleanup EXIT

echo "== 1. the machine, still connected, gets the installer's own tools"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --privileged --name "$NAME" \
  -v "$WORK/docker:/var/lib/docker" -v "$WORK:/work" -v "$BUNDLE:/bundle:ro" \
  -v "$HERE/../airgap:/airgap:ro" \
  "$DIND_IMAGE" >/dev/null
for _ in $(seq 1 60); do in_machine docker info >/dev/null 2>&1 && break; sleep 2; done
in_machine docker info >/dev/null
in_machine apk add --no-cache bash git python3 openssl make curl coreutils findutils grep sed gawk \
  util-linux iproute2 ncurses tcpdump >/dev/null

echo "== 2. across the gap: --internal network, no DNS, every way out counted"
docker network rm "$NET" >/dev/null 2>&1 || true
docker network create --internal --subnet "$SUBNET" --gateway "$GATEWAY" "$NET" >/dev/null
docker network disconnect bridge "$NAME"
docker network connect --ip "$MACHINE_IP" "$NET" "$NAME"
IFACE="$(in_machine sh -c "ip -o -4 addr show | awk '/ $MACHINE_IP\\// {print \$2}'" | tr -d '\r')"
[[ -n "$IFACE" ]] || { echo "airgap-install: the machine has no interface on $NET" >&2; exit 1; }
in_machine sh -c "ip route replace default via $GATEWAY dev $IFACE"
in_machine sh -c "printf 'nameserver $NOBODY_DNS\noptions timeout:1 attempts:1\n' > /etc/resolv.conf"
# Count (and log) every packet that leaves through the boundary interface: from the machine itself
# (the installer, dockerd) and forwarded from the containers BOSS starts. Nothing else is there.
# The chain only COUNTS (RETURN): the --internal network drops the packet on the host, and the
# packet still reaches tcpdump below, so a failure names its destination.
# Kernel LOG lines from inside a container's network namespace reach the host's log only with
# nf_log_all_netns (best effort: needs root on the host, as on a CI runner).
sudo -n sysctl -qw net.netfilter.nf_log_all_netns=1 2>/dev/null || sysctl -qw net.netfilter.nf_log_all_netns=1 2>/dev/null || true
in_machine sh -c "iptables -w -N BOSS_OUT && iptables -w -A BOSS_OUT -j LOG --log-prefix 'BOSS-OUT ' && iptables -w -A BOSS_OUT -j RETURN"
# DOCKER-USER: the chain Docker evaluates first for forwarded traffic and never reorders.
# Multicast is left out: an interface coming up sends IGMP/MLD reports and router solicitations to
# its own link (224.0.0.0/4, ff00::/8). They are kernel link chatter, never a connection; the first
# run counted 12 of them and nothing else. IPv6 unicast is counted too (ip6tables).
in_machine sh -c "iptables -w -I OUTPUT 1 -o $IFACE ! -d 224.0.0.0/4 -j BOSS_OUT && iptables -w -I DOCKER-USER 1 -o $IFACE ! -d 224.0.0.0/4 -j BOSS_OUT"
in_machine sh -c "ip6tables -w -N BOSS_OUT && ip6tables -w -A BOSS_OUT -j LOG --log-prefix 'BOSS-OUT6 ' && ip6tables -w -A BOSS_OUT -j RETURN && ip6tables -w -I OUTPUT 1 -o $IFACE ! -d ff00::/8 -j BOSS_OUT && ip6tables -w -I FORWARD 1 -o $IFACE ! -d ff00::/8 -j BOSS_OUT"
in_machine sh -c 'if curl -s --max-time 5 https://example.com >/dev/null 2>&1; then exit 1; fi'
probe="$(counter)"
[[ "$probe" -ge 1 ]] || { echo "airgap-install: the counter did not see a deliberate outbound probe; the check would prove nothing" >&2; exit 1; }
in_machine sh -c 'iptables -w -Z OUTPUT && iptables -w -Z DOCKER-USER && ip6tables -w -Z OUTPUT && ip6tables -w -Z FORWARD'
# What tried to leave, for the report: each packet's source, destination and, for DNS, the name.
# ... and every process BOSS's containers run, with when it was first seen: a look-up made by a
# child process (a CLI) has no Python stack to name it.
docker exec -d "$NAME" sh -c 'while true; do for c in $(docker ps -q 2>/dev/null); do n=$(docker inspect -f "{{.Name}}" $c 2>/dev/null); docker top $c -eo args 2>/dev/null | tail -n +2 | sed "s|^|$n |"; done | while IFS= read -r l; do grep -qxF "$l" /work/procs.seen 2>/dev/null || { printf "%s\n" "$l" >> /work/procs.seen; printf "%s %s\n" "$(date -u +%H:%M:%S.%N | cut -c1-12)" "$l" >> /work/procs.txt; }; done; sleep 0.3; done'
docker exec -d "$NAME" sh -c "tcpdump -i any -n -l -s 512 -e udp port 53 or tcp port 53 > /work/outbound.txt 2>/work/tcpdump.err"
echo "   a deliberate probe was counted and refused; counter reset to 0"

echo "== 3. inside: import the bundle, clone the source, install offline"
in_machine bash /airgap/import-images.sh --bundle /bundle
in_machine sh -c 'rm -rf /work/boss-release && git clone -q /bundle/boss-source.bundle /work/boss-release'
in_machine sh -c 'cd /work/boss-release && git config user.email ci@boss.invalid && git config user.name "BOSS CI"'
in_machine bash -c 'cd /work/boss-release &&
  export BOSS_TELEMETRY=off DO_NOT_TRACK=1 BOSS_EGRESS_CONNECT_DEFAULTS=off BOSS_PRELOADED_IMAGES=1 &&
  ./install.sh --dir "$PWD" --no-install-deps --no-discover --no-local-model --skip-model-key \
    --no-mailpit --yes' 2>&1 | tee "$WORK/install.log"
[[ "${PIPESTATUS[0]}" -eq 0 ]] || { echo "airgap-install: install.sh failed (above)" >&2; exit 1; }

echo "== 4. assertions"
health="$(in_machine sh -c 'curl -fsS --max-time 10 http://127.0.0.1:${BOSS_API_PORT:-8000}/health')" ||
  { echo "airgap-install: the API's /health did not answer" >&2; exit 1; }
echo "   /health: $(printf '%s' "$health" | head -c 300)"
in_machine bash -c 'cd /work/boss-release && bash deploy/airgap/offline-check.sh --env .env --images --only-core'
attempts="$(counter)"
if [[ "$attempts" -ne 0 ]]; then
  echo "airgap-install: $attempts packet(s) tried to leave the boundary during the install:" >&2
  echo "Every DNS question asked in the machine (tcpdump on all interfaces):" >&2
  in_machine sh -c 'grep -oE "A{1,4}\\? [^ ]+" /work/outbound.txt | sort | uniq -c | sort -rn | head -60' >&2 || true
  echo "Each question with the address that asked it (interface, source > resolver):" >&2
  in_machine sh -c 'grep -E "A{1,4}\\? [^ ]*[a-z][^ ]*\\.[a-z]" /work/outbound.txt | head -20' >&2 || true
  echo "The first time each name was asked (UTC; correlate with the api log):" >&2
  in_machine sh -c 'grep -E "A{1,4}\\? " /work/outbound.txt | sed -E "s/^([0-9:.]+) .*A{1,4}\\? ([^ ]+).*/\\1 \\2/" | sort -k2,2 -u | sort' >&2 || true
  echo "The kernel's log of each counted packet (SRC, DST, PROTO, DPT):" >&2
  { sudo -n dmesg 2>/dev/null || dmesg 2>/dev/null; } | grep -E "BOSS-OUT6? " | sed -E 's/.*(BOSS-OUT6? )/\1/' |
    grep -oE "BOSS-OUT6? |SRC=[^ ]+|DST=[^ ]+|PROTO=[^ ]+|DPT=[^ ]+" | paste -sd' ' | sed 's/BOSS-OUT/\nBOSS-OUT/g' |
    sort | uniq -c | sort -rn | head -40 >&2 || true
  in_machine sh -c 'cat /work/tcpdump.err' >&2 || true
  echo "Processes first seen in the 6 s before each outside name was asked:" >&2
  in_machine sh -c 'grep -E "A{1,4}\\? [^ ]*[a-z][^ ]*\\.[a-z]" /work/outbound.txt | cut -c1-8 | sort -u | while read -r at; do
      echo "-- $at"; awk -v at="$at" "{ split(\$1,a,\":\"); split(at,b,\":\"); d=(b[1]*3600+b[2]*60+b[3])-(a[1]*3600+a[2]*60+a[3]); if (d>=0 && d<=6) print }" /work/procs.txt | cut -c1-220 | head -30; done' >&2 || true
  echo "Which container each source address is:" >&2
  in_machine sh -c 'for c in $(docker ps -q); do printf "%s " "$(docker inspect -f "{{.Name}}" $c)"; docker inspect -f "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}" $c; done' >&2 || true
  # WHICH CODE ASKED: restart the Python services with an audit hook that prints the stack of
  # every name look-up that is not an address, then watch for 90 s.
  echo "Which code asked (Python audit hook, api/worker/build-runner restarted, 90 s):" >&2
  in_machine sh -c 'cat > /work/sitecustomize.py <<PY
import sys, traceback
def _boss_dns_audit(event, args):
    if event == "socket.getaddrinfo" and args and args[0]:
        host = args[0].decode() if isinstance(args[0], bytes) else str(args[0])
        name = host.rstrip(".")
        if "." in name and any(ch.isalpha() for ch in name):
            frames = [f for f in traceback.extract_stack()[:-1] if "/app/" in f.filename][-8:]
            sys.stderr.write("BOSS-DNS-AUDIT %s\n%s" % (host, "".join(traceback.format_list(frames))))
sys.addaudithook(_boss_dns_audit)
PY
for svc in api worker build-runner; do
  c=$(docker ps -q --filter label=com.docker.compose.service=$svc | head -1)
  [ -n "$c" ] || continue
  docker cp /work/sitecustomize.py $c:/usr/local/lib/python3.11/site-packages/sitecustomize.py && docker restart $c >/dev/null
done
sleep 90
for svc in api worker build-runner; do
  c=$(docker ps -q --filter label=com.docker.compose.service=$svc | head -1)
  [ -n "$c" ] || continue
  echo "--- $svc"; docker logs --since 95s $c 2>&1 | grep -A16 "BOSS-DNS-AUDIT" | grep -vE "^\s*$" | head -60
done' >&2 || true
  exit 1
fi
echo "airgap-install: installed with no outbound attempt (0 packets counted), /health answered, offline-check passed"

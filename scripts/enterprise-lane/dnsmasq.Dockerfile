# The lane's "company DNS": internal names (*.entlane.internal) answer with the private registry
# address; everything else is forwarded to the VM's own resolver.
# Base: alpine:3.25.1, digest pinned 2026-12-17 (multi-arch index); 3.20 was past end of life.
# It runs as root only to bind port 53: dnsmasq itself drops to its own unprivileged user
# (`dnsmasq`, created by the package) once the socket is open.
FROM alpine:3.25.1@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
RUN apk upgrade --no-cache && apk add --no-cache dnsmasq
ENTRYPOINT ["dnsmasq", "-k", "--log-facility=-"]

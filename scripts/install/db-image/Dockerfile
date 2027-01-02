# syntax=docker/dockerfile:1.7
# BOSS's database image: PostgreSQL 16 on Alpine with pgvector and Apache AGE compiled in
# (BOSSAPP-622; operator decision 2026-10-22).
#
# The base is the image installs ran before (postgres:16 on Alpine, musl), so an existing data
# directory opens unchanged: the upgrade is an image swap, and the schema step creates the
# extensions (CREATE EXTENSION IF NOT EXISTS vector, age). No dump and restore.
#
# Pinned: PostgreSQL 16.16 on Alpine 3.23, pgvector 0.8.1, Apache AGE 1.6.0 (the newest AGE
# release for PostgreSQL 16). Both extensions are built here from their release sources and only
# their installed files are copied into the final image, so it stays the size of the base plus
# a few megabytes. pgvector is built without -march=native (OPTFLAGS=""), so the image runs on
# any x86-64 or arm64 host, not only the one that built it.
#
# The base is pinned by the digest of its multi-arch index (security audit D-05): tag
# postgres:16.16-alpine3.23, pinned 2026-12-17. A minor PostgreSQL release opens the same data
# directory, and staying on the Alpine 3.23 line keeps musl and ICU the versions the data
# directory was made with. To refresh: `docker buildx imagetools inspect postgres:16.<n>-alpine3.23`,
# replace the tag, the digest and the date here, and the image tag in community-compose.yml.
ARG PG_IMAGE=postgres:16.16-alpine3.23@sha256:9cd3f3bf488bc5b8baa92709d87b7dfd903e6f479bddc87052ffc34adcedfa06

FROM ${PG_IMAGE} AS build
ARG PGVECTOR_VERSION=0.8.1
ARG AGE_VERSION=1.6.0
# The enterprise network for this step (docs/community/ENTERPRISE_NETWORK.md): the proxy, and the
# company CA as the BuildKit secret boss_build_ca, through the same helper Dockerfile.community
# uses (bind-mounted, never copied). Without it a TLS-inspecting gateway stopped the install here
# ("apk ... TLS: unspecified error"; enterprise lane, BOSSAPP-1430).
ARG BOSS_UPSTREAM_PROXY=
ARG BOSS_UPSTREAM_HTTP_PROXY=
ARG BOSS_UPSTREAM_NO_PROXY=
RUN --mount=type=secret,id=boss_build_ca \
    --mount=type=bind,source=build-network.sh,target=/usr/local/libexec/boss-build-network \
    --mount=type=tmpfs,target=/run/boss-build-network \
    . /usr/local/libexec/boss-build-network \
    && apk add --no-cache --virtual .build build-base bison flex perl curl ca-certificates \
    && mkdir -p /out \
    && curl -fsSL -o /tmp/pgvector.tar.gz \
        "https://github.com/pgvector/pgvector/archive/refs/tags/v${PGVECTOR_VERSION}.tar.gz" \
    && tar -xzf /tmp/pgvector.tar.gz -C /tmp \
    && make -C "/tmp/pgvector-${PGVECTOR_VERSION}" OPTFLAGS="" with_llvm=no \
    && make -C "/tmp/pgvector-${PGVECTOR_VERSION}" OPTFLAGS="" with_llvm=no install DESTDIR=/out \
    && curl -fsSL -o /tmp/age.tar.gz \
        "https://archive.apache.org/dist/age/PG16/${AGE_VERSION}/apache-age-${AGE_VERSION}-src.tar.gz" \
    && tar -xzf /tmp/age.tar.gz -C /tmp \
    && make -C "/tmp/apache-age-${AGE_VERSION}" with_llvm=no \
    && make -C "/tmp/apache-age-${AGE_VERSION}" with_llvm=no install DESTDIR=/out

FROM ${PG_IMAGE}
ARG PGVECTOR_VERSION=0.8.1
ARG AGE_VERSION=1.6.0
# ALPINE FIXES AND NO GO BINARY (security audit D-05). `apk upgrade` takes the Alpine 3.23 security
# fixes published since the base was cut. The base's gosu (the entrypoint's "become postgres") is
# a Go binary, and every Go standard-library advisory since it was compiled is reported against
# it (31 HIGH/CRITICAL at the audit); su-exec, Alpine's C equivalent that this image used before
# the upstream switch to gosu, takes its place under the same name and the same arguments
# (`gosu postgres <cmd>` -> `su-exec postgres <cmd>`), so docker-entrypoint.sh is unchanged. The
# Go binary is deleted (a whiteout, so layer scanners see it gone) and `gosu` is found on PATH at
# /usr/sbin/gosu instead of /usr/local/bin/gosu.
# The container still starts as root, as the official image does: the entrypoint must chown the
# data directory and then drops to postgres for the server itself.
ARG BOSS_UPSTREAM_PROXY=
ARG BOSS_UPSTREAM_HTTP_PROXY=
ARG BOSS_UPSTREAM_NO_PROXY=
RUN --mount=type=secret,id=boss_build_ca \
    --mount=type=bind,source=build-network.sh,target=/usr/local/libexec/boss-build-network \
    --mount=type=tmpfs,target=/run/boss-build-network \
    . /usr/local/libexec/boss-build-network \
    && apk upgrade --no-cache \
    && apk add --no-cache su-exec \
    && rm -f /usr/local/bin/gosu && ln -s /sbin/su-exec /usr/sbin/gosu \
    && gosu nobody true
LABEL org.opencontainers.image.title="boss-community-db" \
      org.boss.pgvector="${PGVECTOR_VERSION}" org.boss.age="${AGE_VERSION}"
COPY --from=build /out/usr/local/ /usr/local/
# AGE and pg_stat_statements (statement statistics, GET /v1/system/queries) are loaded at server
# start. Compose also passes -c shared_preload_libraries=age,pg_stat_statements, which covers a data
# directory whose postgresql.conf predates this image.
RUN printf "\nshared_preload_libraries = 'age,pg_stat_statements'\npg_stat_statements.track_utility = off\n" >> /usr/local/share/postgresql/postgresql.conf.sample

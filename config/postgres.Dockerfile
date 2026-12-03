# syntax=docker/dockerfile:1
# Extend pinned postgres:18.7-alpine3.24 with pinned pgvector v0.8.7
# compiled from source in a multi-stage build so no compiler toolchain ships
# in the runtime image.
#
# Security & maintenance notes:
# - Marks vector.control as `trusted = true` so non-superuser db-broker tenant
#   database owners (e.g. svc_steam) can run `CREATE EXTENSION IF NOT EXISTS vector;`
#   in their own database without superuser intervention or db-broker connecting
#   as superuser into tenant databases.
# - Every PGVECTOR_VERSION bump MUST audit upstream `sql/vector.sql` and any new
#   `sql/vector--*.sql` scripts before retaining `trusted = true`, and patch-pin
#   / update pgvector promptly on C memory-safety advisories (like postgres/nginx).
# - If a SHA-256 mismatch occurs on an unchanged PGVECTOR_COMMIT (e.g. GitHub
#   archive compression changes), verify the extracted tree against upstream
#   commit PGVECTOR_COMMIT rather than blindly updating PGVECTOR_SHA256.

FROM postgres:18.7-alpine3.24 AS builder

ARG PGVECTOR_VERSION=0.8.7
ARG PGVECTOR_COMMIT=f37c13f68b57d2c3472b2214fbcff699d6d34876
ARG PGVECTOR_SHA256=83d673c3b287cddbf3879f86215f043f2c2b56c69d37b2a77504910db1ed6e56

RUN set -eux; \
    test -n "$DOCKER_PG_LLVM_DEPS"; \
    apk add --no-cache \
        build-base \
        ca-certificates \
        coreutils \
        curl \
        $DOCKER_PG_LLVM_DEPS; \
    mkdir -p /usr/src/pgvector; \
    curl -fsSL "https://github.com/pgvector/pgvector/archive/${PGVECTOR_COMMIT}.tar.gz" \
        -o /tmp/pgvector.tar.gz; \
    echo "${PGVECTOR_SHA256}  /tmp/pgvector.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/pgvector.tar.gz -C /usr/src/pgvector --strip-components=1; \
    rm -f /tmp/pgvector.tar.gz; \
    make -C /usr/src/pgvector -j"$(nproc)" OPTFLAGS=""; \
    make -C /usr/src/pgvector DESTDIR=/stage OPTFLAGS="" install; \
    control_file="/stage/usr/local/share/postgresql/extension/vector.control"; \
    test -f /stage/usr/local/lib/postgresql/vector.so; \
    test -f /stage/usr/local/lib/postgresql/bitcode/vector.index.bc; \
    test -d /stage/usr/local/lib/postgresql/bitcode/vector; \
    test -f "$control_file"; \
    test -f "/stage/usr/local/share/postgresql/extension/vector--${PGVECTOR_VERSION}.sql"; \
    if ! grep -Eq '^[[:space:]]*trusted[[:space:]]*=' "$control_file"; then \
        if [ -n "$(tail -c 1 "$control_file")" ]; then \
            printf '\n' >> "$control_file"; \
        fi; \
        printf 'trusted = true\n' >> "$control_file"; \
    fi; \
    grep -Fx 'trusted = true' "$control_file"; \
    rm -rf /usr/src/pgvector

FROM postgres:18.7-alpine3.24

COPY --from=builder /stage/usr/local/lib/postgresql/vector.so /usr/local/lib/postgresql/vector.so
COPY --from=builder /stage/usr/local/lib/postgresql/bitcode/vector.index.bc /usr/local/lib/postgresql/bitcode/vector.index.bc
COPY --from=builder /stage/usr/local/lib/postgresql/bitcode/vector /usr/local/lib/postgresql/bitcode/vector
COPY --from=builder /stage/usr/local/share/postgresql/extension/ /usr/local/share/postgresql/extension/

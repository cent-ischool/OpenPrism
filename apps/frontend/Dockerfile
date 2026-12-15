# Production web image: builds the SPA, serves it with Caddy and proxies /api (incl. websockets) to the Django api.
# Build from the repo root (the frontend imports the shared /design package):
#   docker build -f apps/frontend/Dockerfile -t openprism-web .
FROM node:20-bookworm-slim AS build
WORKDIR /repo
COPY package.json package-lock.json ./
COPY apps/frontend/package.json apps/frontend/
RUN npm ci --workspace apps/frontend --include-workspace-root
COPY design design
COPY apps/frontend apps/frontend
COPY apps/api/VERSION apps/api/VERSION
RUN npm --workspace apps/frontend run build

# Caddy, not nginx: nginx before 1.30.7 / 1.31.9 has the nginx2root memory-safety flaws (CVE-2026-123007 and four
# others); Caddy is Go. Pinned to a release; bump it like any dependency.
FROM caddy:2.11.9-alpine
# The image grants the binary cap_net_bind_service as a file capability. With every capability dropped and
# no_new_privs (the chart's securityContext) the kernel refuses to exec such a binary, and :8080 needs none.
RUN apk add --no-cache --virtual .setcap libcap \
 && setcap -r /usr/bin/caddy \
 && apk del .setcap
# The root filesystem is read-only in Kubernetes: Caddy may only write under /tmp (an emptyDir there).
ENV XDG_CONFIG_HOME=/tmp/caddy/config XDG_DATA_HOME=/tmp/caddy/data
COPY apps/frontend/Caddyfile /etc/caddy/Caddyfile
COPY --from=build /repo/apps/frontend/dist /srv
# The uid nginx-unprivileged used, which the chart's runAsUser/runAsGroup name.
USER 101:101
EXPOSE 8080

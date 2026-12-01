# syntax=docker/dockerfile:1.7
FROM node:22.22.2-alpine3.23@sha256:8ea2348b068a9544dae7317b4f3aafcdc032df1647bb7d768a05a5cad1a7683f AS build
ARG VERSION=0.1.0-rc.32
ARG REVISION=unknown
ARG BUILD_TIME=unknown
ARG FRONTEND_ASSET_ID=unknown
ENV PM_FRONTEND_VERSION="${VERSION}" \
    PM_FRONTEND_REVISION="${REVISION}" \
    PM_FRONTEND_BUILD_TIME="${BUILD_TIME}" \
    PM_FRONTEND_ASSET_ID="${FRONTEND_ASSET_ID}"
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.30.4-alpine3.24@sha256:44e36330f74d4f3a1d4e222acca9e23b401fb87811a7597024502bb759c4dd49
ARG VERSION=0.1.0-rc.32
ARG REVISION=unknown
ARG BUILD_TIME=unknown
USER root
# The SPA serves static files. Removing the inherited optional modules permits
# the patched Alpine nginx package while retaining the unprivileged config.
RUN /sbin/apk del --no-network \
      nginx-module-geoip nginx-module-image-filter nginx-module-njs nginx-module-xslt \
    && /sbin/apk add --no-cache --upgrade \
      nginx=1.30.8-r0 \
      brotli-libs=1.2.1-r0 \
      curl=8.23.0-r0 \
      libcurl=8.23.0-r0 \
      libcrypto3=3.5.9-r1 \
      libssl3=3.5.9-r1 \
      libexpat=2.11.0-r0 \
      libuuid=2.42.3-r1 \
      musl-utils=1.2.6-r3 \
      pcre2=10.49-r0 \
      zlib=1.4-r0 \
    && rm -f /etc/nginx/nginx.conf.apk-new
LABEL org.opencontainers.image.title="PowerMeter V2 frontend" \
      org.opencontainers.image.description="Same-origin PowerMeter V2 browser application" \
      org.opencontainers.image.source="https://github.com/mhilton7/power-monitor-v2" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      org.opencontainers.image.licenses="MIT"
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /build/dist /usr/share/nginx/html
USER 101
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/healthz"]

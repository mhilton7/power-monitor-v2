FROM golang:1.26.11-alpine3.23@sha256:23f198931d4bd83b4f5a613bd75656257ae8bf832dcbc2db80e1050b5219ca2a AS builder

ENV GOTOOLCHAIN=local \
    GOPROXY=https://proxy.golang.org \
    GOSUMDB=sum.golang.org
WORKDIR /src

COPY gateway/go.mod gateway/go.sum ./
RUN go mod download && go mod verify

COPY gateway/main.go ./
COPY LICENSE /src/POWER-METER-V2-LICENSE.txt
RUN set -eux; \
    install -d -m 0755 /out/licenses; \
    go mod tidy -diff; \
    go list -mod=readonly -m all > /out/modules.txt; \
    grep -Fx 'github.com/caddyserver/caddy/v2 v2.11.9' /out/modules.txt; \
    grep -Fx 'golang.org/x/mod v0.42.0' /out/modules.txt; \
    grep -Fx 'golang.org/x/net v0.62.0' /out/modules.txt; \
    grep -Fx 'golang.org/x/text v0.44.0' /out/modules.txt; \
    grep -Fx 'google.golang.org/grpc v1.85.0' /out/modules.txt; \
    ldflags='-s -w -buildid= -X github.com/caddyserver/caddy/v2.CustomVersion=v2.11.9-pmv2.1'; \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false \
      -tags=nobadger,nomysql,nopgx \
      -ldflags "$ldflags" -o /out/caddy.first .; \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false \
      -tags=nobadger,nomysql,nopgx \
      -ldflags "$ldflags" -o /out/caddy.second .; \
    cmp -s /out/caddy.first /out/caddy.second; \
    mv /out/caddy.first /out/caddy; \
    rm /out/caddy.second; \
    go version -m /out/caddy > /out/caddy-buildinfo.txt; \
    grep -Fx '/out/caddy: go1.26.11' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+github.com/caddyserver/caddy/v2[[:space:]]+v2\.11\.9[[:space:]]+h1:bhZtcRKQOq0fuLvEgCdPYvUxXyGn9kzjG4lh2332DTE=' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+golang.org/x/net[[:space:]]+v0\.62\.0[[:space:]]' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+golang.org/x/text[[:space:]]+v0\.44\.0[[:space:]]' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+google.golang.org/grpc[[:space:]]+v1\.85\.0[[:space:]]' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+github.com/go-jose/go-jose/v4[[:space:]]+v4\.1\.9[[:space:]]' /out/caddy-buildinfo.txt; \
    grep -Eq 'dep[[:space:]]+github.com/klauspost/compress[[:space:]]+v1\.20\.3[[:space:]]' /out/caddy-buildinfo.txt; \
    test -z "$(grep -F 'github.com/go-jose/go-jose/v3' /out/caddy-buildinfo.txt || true)"; \
    cp /go/pkg/mod/github.com/caddyserver/caddy/v2@v2.11.9/LICENSE \
      /out/licenses/CADDY-LICENSE.txt; \
    cp /go/pkg/mod/golang.org/x/net@v0.62.0/LICENSE \
      /out/licenses/X-NET-LICENSE.txt; \
    cp /go/pkg/mod/golang.org/x/text@v0.44.0/LICENSE \
      /out/licenses/X-TEXT-LICENSE.txt; \
    cp /go/pkg/mod/google.golang.org/grpc@v1.85.0/LICENSE \
      /out/licenses/GRPC-LICENSE.txt; \
    cp /usr/local/go/LICENSE /out/licenses/GO-STDLIB-LICENSE.txt; \
    cp /src/POWER-METER-V2-LICENSE.txt \
      /out/licenses/POWER-METER-V2-LICENSE.txt

FROM caddy:2.11.4-alpine@sha256:5f5c8640aae01df9654968d946d8f1a56c497f1dd5c5cda4cf95ab7c14d58648

ARG VERSION=0.1.0-rc.32
ARG REVISION=unknown
ARG BUILD_TIME=unknown
LABEL org.opencontainers.image.title="PowerMeter V2 gateway" \
      org.opencontainers.image.source="https://github.com/mhilton7/power-monitor-v2" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${BUILD_TIME}" \
      org.opencontainers.image.base.name="docker.io/library/caddy:2.11.4-alpine" \
      org.opencontainers.image.base.digest="sha256:5f5c8640aae01df9654968d946d8f1a56c497f1dd5c5cda4cf95ab7c14d58648" \
      io.powermeter.gateway.caddy.source="https://github.com/caddyserver/caddy/tree/0d98caea58f794f88e709b1bef2880996a471bca" \
      io.powermeter.gateway.caddy.module-sum="h1:bhZtcRKQOq0fuLvEgCdPYvUxXyGn9kzjG4lh2332DTE=" \
      io.powermeter.gateway.caddy.version="v2.11.9-pmv2.1"

COPY --from=builder /out/caddy /usr/bin/caddy
COPY --from=builder /out/caddy-buildinfo.txt /usr/share/powermeter-gateway/caddy-buildinfo.txt
COPY --from=builder /out/modules.txt /usr/share/powermeter-gateway/modules.txt
COPY --from=builder /out/licenses/ /usr/share/licenses/powermeter-gateway/

# Port 8443 does not need the inherited privileged-port file capability. Keeping
# it would make Caddy unexecutable when every process capability is dropped.
RUN set -eux; \
    /sbin/apk add --no-cache --upgrade \
      c-ares=1.34.9-r0 \
      curl=8.23.0-r0 \
      libcurl=8.23.0-r0 \
      musl=1.2.5-r24 \
      musl-utils=1.2.5-r24; \
    apk info --exists 'c-ares=1.34.9-r0'; \
    apk info --exists 'curl=8.23.0-r0'; \
    apk info --exists 'libcurl=8.23.0-r0'; \
    apk info --exists 'musl=1.2.5-r24'; \
    apk info --exists 'musl-utils=1.2.5-r24'; \
    chmod 0755 /usr/bin/caddy; \
    chmod 0644 /usr/share/powermeter-gateway/* \
      /usr/share/licenses/powermeter-gateway/*; \
    install -d -o 1000 -g 1000 -m 0750 \
      /var/log/powermeter /var/log/powermeter/gateway; \
    chown -R 1000:1000 /data /config; \
    chmod 0750 /data /config; \
    /usr/sbin/setcap -r /usr/bin/caddy 2>/dev/null || true; \
    test -z "$(/usr/sbin/getcap /usr/bin/caddy)"

USER 1000:1000

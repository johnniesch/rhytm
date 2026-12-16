# HEXLINE — HEX + NIGHTLINE merged panel (one Railway service, two engines)
#
# HEX (PasarGuard + Xray) is the users' database, admin UI and subscription gateway.
# NIGHTLINE (Xray + sing-box + mtg) runs in the same container on 127.0.0.1:3000, its users are
# mirrored from HEX, its panel is shown inside the HEX UI and its links are appended to the HEX
# subscription (/sub/<token>/hexline).
FROM pasarguard/node:latest AS node

# ---- NIGHTLINE runtime pieces -------------------------------------------------------------------
# Node 22 (NIGHTLINE needs >= 20; Debian's own nodejs package is too old) + its npm dependency
FROM node:22-bookworm-slim AS nlbuild
WORKDIR /opt/nightline
COPY nightline/package.json nightline/package-lock.json* ./
RUN npm install --omit=dev --no-audit --no-fund \
 && test -d node_modules/ws

# sing-box + mtg + routing data, downloaded once at build time (xray comes from the HEX image)
FROM debian:bookworm-slim AS nlbin
ARG SINGBOX_VERSION=1.14.4
ARG MTG_VERSION=2.3.0
ARG TARGETARCH=amd64
# optional GitHub mirror, e.g. --build-arg GH_MIRROR=https://gh-proxy.com/
ARG GH_MIRROR=
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl tar \
 && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    mkdir -p /nlbin/srs; \
    case "${TARGETARCH}" in amd64) SB=amd64; MT=amd64 ;; arm64) SB=arm64; MT=arm64 ;; *) echo "unsupported arch ${TARGETARCH}"; exit 1 ;; esac; \
    dl() { url="$1"; out="$2"; \
      for mirror in ${GH_MIRROR:+"$GH_MIRROR"} ""; do \
        for attempt in 1 2 3 4 5; do \
          rm -f "$out"; \
          if curl -fSL --retry 3 --retry-delay 2 --retry-all-errors --connect-timeout 20 --max-time 600 -o "$out" "${mirror}${url}" && [ -s "$out" ]; then return 0; fi; \
          sleep $((attempt * 3)); \
        done; \
      done; return 1; }; \
    dl "https://github.com/SagerNet/sing-box/releases/download/v${SINGBOX_VERSION}/sing-box-${SINGBOX_VERSION}-linux-${SB}.tar.gz" /tmp/sb.tgz; \
    tar -xzf /tmp/sb.tgz -C /tmp; \
    mv "/tmp/sing-box-${SINGBOX_VERSION}-linux-${SB}/sing-box" /nlbin/sing-box; \
    chmod +x /nlbin/sing-box; /nlbin/sing-box version; \
    # mtg only powers the Telegram MTProto proxy: the build keeps going without it
    if dl "https://github.com/9seconds/mtg/releases/download/v${MTG_VERSION}/mtg-${MTG_VERSION}-linux-${MT}.tar.gz" /tmp/mtg.tgz; then \
      tar -xzf /tmp/mtg.tgz -C /tmp && mv "/tmp/mtg-${MTG_VERSION}-linux-${MT}/mtg" /nlbin/mtg && chmod +x /nlbin/mtg || true; \
    fi; \
    ok=1; \
    for f in geosite.dat geoip.dat; do \
      dl "https://raw.githubusercontent.com/Chocolate4U/Iran-v2ray-rules/release/$f" "/nlbin/$f" || ok=0; done; \
    for f in geosite-category-ir geoip-ir geosite-category-ads-all geosite-malware geosite-phishing geoip-malware; do \
      dl "https://raw.githubusercontent.com/Chocolate4U/Iran-sing-box-rules/rule-set/$f.srs" "/nlbin/srs/$f.srs" || ok=0; done; \
    if [ "$ok" = "1" ]; then printf '{"iran":true}\n' > /nlbin/.iran-rules.json; else printf '{"iran":false}\n' > /nlbin/.iran-rules.json; fi; \
    rm -rf /tmp/*

# ---- final image: HEX ----------------------------------------------------------------------------
FROM pasarguard/panel:latest

RUN apt-get update && apt-get install -y --no-install-recommends nginx openssl ca-certificates curl libstdc++6 \
 && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled/default

# node binary + xray core + geo files (static Go binaries, run fine on debian)
COPY --from=node /app/main /opt/pg-node/main
COPY --from=node /usr/local/bin/xray /usr/local/bin/xray
COPY --from=node /usr/local/share/xray /usr/local/share/xray

COPY nginx.conf.template /etc/nginx/nginx.conf.template
COPY ws.inc /etc/nginx/ws.inc
COPY hex-ui.js /etc/nginx/hex-ui.js
COPY hex-wait.html /etc/nginx/hex/hex-wait.html
COPY hex-home.html /etc/nginx/hex/hex-home.html
COPY entrypoint.sh /entrypoint.sh
COPY bootstrap.py /code/bootstrap.py
COPY genpaths.py /code/genpaths.py
COPY guard.py /code/guard.py
COPY hexnode.py /code/hexnode.py
COPY cleanip.py /code/cleanip.py
COPY sub.html /code/custom_templates/subscription/index.html
COPY healthcheck.sh /usr/local/bin/hex-healthcheck
COPY hex_ui /code/hex_ui
COPY hex_bridge /code/hex_bridge
# HEXLINE bridge (Python)
COPY hexline.py /code/hexline.py
COPY hexline-sync.py /code/hexline-sync.py
COPY hexline_sub.py /code/hexline_sub.py

# Separate venv: the upstream PasarGuard environment does not contain pip.
# Keep Hex dependencies isolated so they cannot overwrite panel dependencies.
RUN /usr/local/bin/python -m venv /opt/hex-venv \
 && /opt/hex-venv/bin/python -m pip install --no-cache-dir Flask==3.0.3 gunicorn==22.0.0 qrcode==7.4.2 \
 && /opt/hex-venv/bin/python -c "import flask, gunicorn, qrcode; print('Hex dependencies OK')"
# strip Windows line endings (safe if files were edited on a phone/PC), then make executable
RUN sed -i "s/\r$//" /entrypoint.sh /usr/local/bin/hex-healthcheck /code/bootstrap.py /code/genpaths.py /code/guard.py /code/hexnode.py /code/cleanip.py /code/hexline.py /code/hexline-sync.py /code/hexline_sub.py /code/hex_bridge/*.py /etc/nginx/nginx.conf.template /etc/nginx/ws.inc /etc/nginx/hex-ui.js /etc/nginx/hex/hex-home.html \
 && chmod +x /entrypoint.sh /opt/pg-node/main /usr/local/bin/xray /usr/local/bin/hex-healthcheck

# ---- NIGHTLINE (127.0.0.1:3000 inside this container) ----
COPY --from=nlbuild /usr/local/bin/node /usr/local/bin/node
COPY --from=nlbuild /opt/nightline/node_modules /opt/nightline/node_modules
COPY nightline/package.json /opt/nightline/package.json
COPY nightline/src /opt/nightline/src
COPY nightline/public /opt/nightline/public
COPY nightline/scripts /opt/nightline/scripts
COPY --from=nlbin /nlbin /opt/nightline/bin
# NIGHTLINE starts xray from NL_BIN_DIR and looks for geo files next to it: reuse HEX's xray binary via a link
RUN ln -sf /usr/local/bin/xray /opt/nightline/bin/xray \
 && chmod +x /opt/nightline/bin/sing-box /opt/nightline/bin/mtg 2>/dev/null; \
    node --version && /opt/nightline/bin/sing-box version | head -1 && test -d /opt/nightline/node_modules/ws

ENV PORT=8080 \
    UVICORN_HOST=127.0.0.1 \
    UVICORN_PORT=8000 \
    UVICORN_PROXY_HEADERS=True \
    UVICORN_FORWARDED_ALLOW_IPS=127.0.0.1 \
    SQLALCHEMY_DATABASE_URL=sqlite+aiosqlite:////var/lib/pasarguard/db.sqlite3 \
    CUSTOM_TEMPLATES_DIRECTORY=/code/custom_templates/ \
    SUBSCRIPTION_PAGE_TEMPLATE=subscription/index.html \
    SUBSCRIPTION_PATH=sub \
    XRAY_EXECUTABLE_PATH=/usr/local/bin/xray \
    XRAY_ASSETS_PATH=/usr/local/share/xray \
    HEX_DATA=/var/lib/pasarguard \
    HEX_RUN=/run/hex \
    # HEXLINE bridge. NIGHTLINE_PASSWORD is NOT set here: entrypoint.sh generates a random one on the volume.
    NIGHTLINE_URL=http://127.0.0.1:3000 \
    NIGHTLINE_ADMIN=hexline \
    HEXLINE_SYNC=1 \
    HEXLINE_INTERVAL=120 \
    HEXLINE_STATE=/var/lib/pasarguard/hexline.json \
    NL_DATA_DIR=/var/lib/pasarguard/nightline \
    NL_PANEL_PORT=3000 \
    NL_PANEL_ONLY=1 \
    NL_BIND_HOST=127.0.0.1 \
    NL_BIN_DIR=/opt/nightline/bin \
    NL_ALLOW_EPHEMERAL=1

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD hex-healthcheck || exit 1
ENTRYPOINT ["/entrypoint.sh"]

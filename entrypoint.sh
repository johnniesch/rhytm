#!/usr/bin/env bash
set -uo pipefail
ulimit -n 65535 2>/dev/null || ulimit -n 16384 2>/dev/null || true   # many users at once
DATA=/var/lib/pasarguard
RUN=/run/hex
MODE="$(echo "${HEX_MODE:-panel}" | tr 'A-Z' 'a-z')"
mkdir -p "$DATA/node-certs" /var/lib/pg-node "$RUN"
rm -f "$RUN"/*.pid "$RUN/fatal"
: > "$RUN/host.log"; chmod 666 "$RUN/host.log"
: > "$RUN/nginx-error.log"   # Hex log viewer reads this file; emptied on every boot so it cannot grow forever
# Railway may inject its own PORT and health-checks that port: nginx answers on it too, the domain stays on 8080
RPORT="${PORT:-8080}"; case "$RPORT" in ''|*[!0-9]*) RPORT=8080;; esac
# never take a port the parts inside use (panel 8000, fast ping 8099, owner service 8100/8101, core 62050, configs 10001-10099)
if [ "$RPORT" -eq 8000 ] || [ "$RPORT" -eq 8098 ] || [ "$RPORT" -eq 8099 ] || [ "$RPORT" -eq 8100 ] || [ "$RPORT" -eq 8101 ] || [ "$RPORT" -eq 62050 ] \
   || { [ "$RPORT" -ge 10001 ] && [ "$RPORT" -le 10099 ]; } || [ "$RPORT" -lt 1 ] || [ "$RPORT" -gt 65535 ]; then RPORT=8080; fi
export PORT=8080   # nginx always listens on 8080, and also on the platform $PORT (Render/Koyeb/Northflank/Fly) via EXTRA below
export HEX_RPORT="$RPORT"
export HEX_DATA="$DATA" HEX_RUN="$RUN" HEX_MODE="$MODE"
echo "[hex] mode: $MODE | region: ${RAILWAY_REPLICA_REGION:-${FLY_REGION:-${RENDER_REGION:-unknown}}} | domain: ${PUBLIC_DOMAIN:-${RAILWAY_PUBLIC_DOMAIN:-${RENDER_EXTERNAL_HOSTNAME:-${KOYEB_PUBLIC_DOMAIN:-not set yet}}}}"

# ---- HEXLINE: NIGHTLINE owner password ----
# NIGHTLINE listens on loopback only and is reached through the HEX login, so this account is internal.
# A random password is generated once and kept on the volume (override with NIGHTLINE_PASSWORD).
mkdir -p "$DATA/nightline"
if [ -z "${NIGHTLINE_PASSWORD:-}" ]; then
  if [ ! -s "$DATA/nightline_admin_pass" ]; then
    if [ -s "$DATA/nightline/nightline.json" ]; then
      # upgrade of an older HEXLINE install: its NIGHTLINE owner already exists with the old default password
      ( umask 077; printf '%s' 'HxL1n3!Railway' > "$DATA/nightline_admin_pass" )
      echo "[hexline] existing NIGHTLINE owner kept (legacy password). Set NIGHTLINE_PASSWORD and change it in NIGHTLINE when convenient." >&2
    else
      ( umask 077; python -c "import secrets;print(secrets.token_urlsafe(24), end='')" > "$DATA/nightline_admin_pass" )
    fi
  fi
  export NIGHTLINE_PASSWORD="$(cat "$DATA/nightline_admin_pass")"
fi
export NIGHTLINE_ADMIN="${NIGHTLINE_ADMIN:-hexline}"

# Validate first-boot credentials for the experimental adapter.
unset SUDO_USERNAME SUDO_PASSWORD
if [ "$MODE" != "node" ]; then
  export DEMO_RESELLER=off
  echo "[hex] WARNING: first-boot default credentials are admin/admin; change them immediately." >&2
fi

if [ "$MODE" = "node" ]; then
  # ---- location mode: only core + nginx, files come from HEX_CODE ----
  python /code/hexnode.py setup 2>&1 || exit 1
  NODE_LISTEN=0.0.0.0          # the panel reaches this core through Railway's TCP proxy (port 62050)
else
  # ---- node secrets: generated once, kept on the volume ----
  [ -f "$DATA/node_api_key" ] || python -c "import uuid;print(uuid.uuid4())" > "$DATA/node_api_key"
  # cert also valid for Railway TCP proxy hosts, so other regions can join as locations
  if [ ! -f "$DATA/node-certs/cert.pem" ] || [ ! -f "$DATA/node-certs/.san2" ]; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
      -keyout "$DATA/node-certs/key.pem" -out "$DATA/node-certs/cert.pem" -subj "/CN=hex-node" \
      -addext "subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:*.proxy.rlwy.net,DNS:*.up.railway.app" >/dev/null 2>&1 \
      && touch "$DATA/node-certs/.san2"
  fi
  NODE_LISTEN=127.0.0.1
  EXTRA=""; [ "$RPORT" != "$PORT" ] && EXTRA="listen ${RPORT}; listen [::]:${RPORT} ipv6only=on;"
  sed -e "s/__PORT__/${PORT}/g" -e "s/#__EXTRA_LISTEN__/${EXTRA}/" /etc/nginx/nginx.conf.template > /etc/nginx/nginx.conf
fi

# ---- unique config paths for this install (kept on the volume / taken from the code) ----
python /code/genpaths.py 2>&1 || exit 1
# IPv6 listeners (Railway private network / metal edge); dropped if this container has no IPv6
[ -s /proc/net/if_inet6 ] || sed -i 's/listen \[::\]:[0-9]* [^;]*;//g' /etc/nginx/nginx.conf
nginx -t 2>&1 || { sed -i 's/listen \[::\]:[0-9]* [^;]*;//g' /etc/nginx/nginx.conf; nginx -t 2>&1 || exit 1; }

# ---- supervisor: keeps ONE part alive; guard.py restarts a broken part by stopping it ----
supervise() {   # supervise <name> <command...>
  local name="$1"; shift
  while [ ! -f "$RUN/fatal" ]; do
    "$@" &
    echo $! > "$RUN/$name.pid"
    wait $!
    echo "[hex] $name stopped, starting again in 3s"
    sleep 3
  done
}

run_node()  { cd /opt/pg-node && SERVICE_PORT=62050 NODE_HOST=$NODE_LISTEN SERVICE_PROTOCOL=grpc \
                API_KEY="$(cat $DATA/node_api_key)" \
                SSL_CERT_FILE="$DATA/node-certs/cert.pem" SSL_KEY_FILE="$DATA/node-certs/key.pem" \
                exec ./main 2>&1; }
run_panel() { cd /code && exec python main.py 2>&1; }
run_hex()   { cd /code/hex_bridge && exec /opt/hex-venv/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8098 --timeout 120 "preview_app:create_app()" 2>&1; }
run_nginx() { exec nginx -g 'daemon off;' 2>&1; }
run_boot()  { cd /code && exec python bootstrap.py 2>&1; }
run_join()  { cd /code && exec python hexnode.py join 2>&1; }
run_guard() { cd /code && exec python guard.py 2>&1; }
# ---- HEXLINE: NIGHTLINE panel (Xray + sing-box) and the HEX->NIGHTLINE user sync ----
run_nightline() {
  local entry=""
  for f in src/boot.js src/index.js; do [ -f "/opt/nightline/$f" ] && { entry="$f"; break; }; done
  if [ -z "$entry" ]; then   # NIGHTLINE source not in the image: do not crash-loop, HEX keeps working alone
    echo "[hexline] NIGHTLINE source (src/boot.js or src/index.js) missing in /opt/nightline: second engine disabled" >&2
    sleep 86400; return 0
  fi
  cd /opt/nightline && PORT=3000 NL_PANEL_PORT=3000 NL_PANEL_ONLY=1 NL_BIND_HOST=127.0.0.1 DATA_DIR="$DATA/nightline" NL_ALLOW_EPHEMERAL=1 exec node "/opt/nightline/$entry" 2>&1; }
nightline_present() { [ -f /opt/nightline/src/boot.js ] || [ -f /opt/nightline/src/index.js ]; }
run_hexline()  { cd /code && exec python hexline-sync.py 2>&1; }

# nginx first: Railway's health check and the "getting ready" page on the domain answer within seconds
supervise nginx run_nginx &
if [ "$MODE" != "node" ]; then
  ( cd /code && python -m alembic upgrade head 2>&1 ) || echo "[hex] migration warning, panel will retry"
fi
supervise node  run_node  &
if [ "$MODE" = "node" ]; then
  supervise join run_join &   # checks in with the panel every minute
else
  supervise panel run_panel &
  supervise hex run_hex &
  supervise boot  run_boot  &   # auto setup + owner key + locations
fi
supervise guard run_guard &   # guard bots + /jx-status
if [ "$MODE" != "node" ]; then      # location (node) mode has no panel and no users: nothing to mirror
  supervise nightline run_nightline &   # second engine: NIGHTLINE panel on 127.0.0.1:3000
  if nightline_present; then
    supervise hexline  run_hexline  &   # mirrors HEX users into NIGHTLINE, appends their links to the sub page
  else
    echo "[hexline] skipped: NIGHTLINE is not in the image" >&2
  fi
fi

# ---- last line of defence: full service restart only if guard asks for it,
#      or the whole service does not answer for ~3 minutes ----
sleep 120; fails=0
while true; do
  if [ -f "$RUN/fatal" ]; then echo "[hex] guard asked for a full restart ($(cat $RUN/fatal))"; break; fi
  if /usr/local/bin/hex-healthcheck; then fails=0; else fails=$((fails+1)); fi
  if [ "$fails" -ge 6 ]; then echo "[hex] watchdog: service not answering, restarting"; break; fi
  sleep 30
done
touch "$RUN/fatal"
for f in "$RUN"/*.pid; do kill "$(cat "$f")" 2>/dev/null; done
exit 1

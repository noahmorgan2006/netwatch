#!/usr/bin/env bash
# BatchForge Coding Solutions
# netwatch installer for Raspberry Pi and other Linux machines (systemd).
# Run it from the netwatch folder after filling in netwatch.conf:
#     sudo bash install/linux.sh              # install or update (rerun after editing netwatch.conf)
#     sudo bash install/linux.sh uninstall    # remove the service (keeps your data)
#
# Installs to /opt/netwatch and runs netwatch as a service that starts at boot and restarts if it stops.
# It does not join networks for you: connect this machine to the network you want to watch first.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then echo "Run with sudo:  sudo bash install/linux.sh"; exit 1; fi
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/netwatch
CONF="$SRC/netwatch.conf"
UNIT=/etc/systemd/system/netwatch.service
RUN_USER="${SUDO_USER:-root}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
AUTOSTART="$HOME_DIR/.config/autostart/netwatch-view.desktop"

say()  { echo "-- $*"; }
warn() { echo "!! $*"; }

# ---- uninstall ----
if [ "${1:-}" = "uninstall" ]; then
  systemctl disable --now netwatch.service 2>/dev/null || true
  rm -f "$UNIT" "$AUTOSTART"
  systemctl daemon-reload
  say "netwatch service removed. Your data is still in $DEST (delete that folder to remove it)."
  exit 0
fi

# ---- read netwatch.conf (KEY=VALUE lines; never executed as a script) ----
declare -A C=()
if [ -f "$CONF" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" == *=* ]] || continue
    key="$(echo "${line%%=*}" | tr -d '[:space:]')"
    val="${line#*=}"
    val="${val#"${val%%[![:space:]]*}"}"; val="${val%"${val##*[![:space:]]}"}"
    [[ "$val" =~ ^\"(.*)\"$ ]] && val="${BASH_REMATCH[1]}"
    C[$key]="$val"
  done < "$CONF"
  echo "== netwatch setup (settings from $CONF)"
else
  echo "== netwatch setup (no netwatch.conf found - using defaults: standalone, page on port 8080)"
fi
cfg() { echo "${C[$1]:-${2:-}}"; }
yes_() { [[ "$(cfg "$1" "${2:-no}")" =~ ^([Yy]es|[Tt]rue|1|[Oo]n)$ ]]; }

# ---- 1. files ----
command -v python3 >/dev/null || { echo "python3 is missing - install it (sudo apt install python3) and rerun."; exit 1; }
python3 -c 'import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)' \
  || { echo "netwatch needs Python 3.8 or newer."; exit 1; }
mkdir -p "$DEST"
for f in netwatch.py server.py analyze.py compare.py; do
  [ -f "$SRC/$f" ] || { echo "Missing $f - run this from the netwatch folder."; exit 1; }
  [ "$SRC/$f" -ef "$DEST/$f" ] || cp "$SRC/$f" "$DEST/"
done
if [ -f "$CONF" ] && ! [ "$CONF" -ef "$DEST/netwatch.conf" ]; then cp "$CONF" "$DEST/netwatch.conf"; fi
touch "$DEST/netwatch.conf"
chown -R "$RUN_USER:" "$DEST"
chmod 600 "$DEST/netwatch.conf"   # may hold a password / hub token
say "files installed in $DEST (runs as user '$RUN_USER')"

# ---- 2. tools (optional, for Wi-Fi details) ----
if ! command -v iw >/dev/null && command -v apt-get >/dev/null; then
  say "installing iw (Wi-Fi details)"
  apt-get install -y -qq iw >/dev/null 2>&1 || warn "couldn't install iw - Wi-Fi details may be missing (rerun once online)"
fi

# ---- 3. what is this machine connected to? ----
DEF_IF="$(ip -4 route show default 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')"
IS_WIFI=no
if [ -n "$DEF_IF" ] && [ -d "/sys/class/net/$DEF_IF/wireless" ]; then IS_WIFI=yes; fi
if [ -z "$DEF_IF" ]; then
  warn "no network connection right now. netwatch will still install and start logging."
elif [ "$IS_WIFI" = yes ]; then
  SSID="$(iw dev "$DEF_IF" link 2>/dev/null | awk -F': ' '/SSID/{print $2}')"
  say "connected over Wi-Fi ($DEF_IF) to: ${SSID:-unknown}"
  if [ -n "$(ip -4 route show default | grep -v "dev $DEF_IF" || true)" ]; then
    warn "there's also a wired connection. Unplug it if you want to test only the Wi-Fi."
  fi
else
  say "connected over a wired connection ($DEF_IF)"
fi

# ---- 4. Wi-Fi power saving off (it causes short drops that look like outages) ----
IW_BIN="$(command -v iw || true)"
PRE=""
if [ "$IS_WIFI" = yes ] && yes_ WIFI_POWERSAVE_OFF yes; then
  if command -v nmcli >/dev/null; then
    CON="$(nmcli -t -f NAME,DEVICE connection show --active | awk -F: -v d="$DEF_IF" '$2==d{print $1; exit}')"
    [ -n "$CON" ] && nmcli connection modify "$CON" 802-11-wireless.powersave 2 connection.autoconnect yes \
      connection.autoconnect-retries 0 2>/dev/null || true
  fi
  [ -n "$IW_BIN" ] && "$IW_BIN" dev "$DEF_IF" set power_save off 2>/dev/null || true
  [ -n "$IW_BIN" ] && PRE="ExecStartPre=-+$IW_BIN dev $DEF_IF set power_save off"
  say "Wi-Fi power saving turned off (and the connection set to always reconnect)"
fi

# ---- 5. clock (outage times only line up between nodes if clocks are right) ----
NTP="$(cfg NTP_SERVER)"
if [ -n "$NTP" ]; then
  mkdir -p /etc/systemd/timesyncd.conf.d
  printf '[Time]\nNTP=%s\n' "$NTP" > /etc/systemd/timesyncd.conf.d/netwatch.conf
  timedatectl set-ntp true 2>/dev/null || true
  systemctl restart systemd-timesyncd 2>/dev/null || true
  say "time server set to $NTP"
fi
if timedatectl show -p NTPSynchronized --value 2>/dev/null | grep -q yes; then
  say "clock is synchronized"
else
  warn "clock isn't synchronized yet (can take a minute after connecting). If it stays that way, set NTP_SERVER."
fi

# ---- 6. quick checks ----
if [ -n "$DEF_IF" ]; then
  code="$(python3 - <<'PY' 2>/dev/null || true
import http.client
try:
    c = http.client.HTTPConnection("connectivitycheck.gstatic.com", 80, timeout=8)
    c.request("GET", "/generate_204"); print(c.getresponse().status)
except Exception:
    print("fail")
PY
)"
  case "$code" in
    204) say "internet check passed" ;;
    fail) warn "internet isn't reachable right now - netwatch will log that, which is fine." ;;
    *) warn "something is intercepting web traffic (a sign-in / registration page?). Sign this device in through a browser." ;;
  esac
fi
HUB_URL="$(cfg HUB_URL)"
if [ -n "$HUB_URL" ]; then
  if [ -z "$(cfg HUB_TOKEN)" ]; then
    warn "HUB_URL is set but HUB_TOKEN is empty - netwatch won't start until you add the token (or clear HUB_URL)."
  elif python3 -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1].rstrip('/')+'/healthz', timeout=10)" "$HUB_URL" 2>/dev/null; then
    say "hub is reachable: $HUB_URL"
  else
    warn "can't reach the hub right now. netwatch keeps logging and uploads once it can - nothing is lost."
  fi
else
  say "no hub set: running standalone"
fi

# ---- 7. service ----
cat > "$UNIT" <<EOF
[Unit]
Description=netwatch connectivity logger
After=network.target

[Service]
User=$RUN_USER
WorkingDirectory=$DEST
$PRE
ExecStart=/usr/bin/env python3 -u $DEST/netwatch.py -q --config $DEST/netwatch.conf -d $DEST/netwatch.db
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable netwatch.service >/dev/null 2>&1
systemctl restart netwatch.service
sleep 5
if systemctl is-active --quiet netwatch.service; then
  say "netwatch service is running"
else
  warn "netwatch service isn't running. Last log lines:"; journalctl -u netwatch -n 15 --no-pager || true
fi

# ---- 8. optional live window on the desktop ----
TERM_APP="$(command -v lxterminal || command -v x-terminal-emulator || true)"
if yes_ SHOW_TERMINAL no && [ -n "$TERM_APP" ] && [ "$RUN_USER" != root ]; then
  mkdir -p "$(dirname "$AUTOSTART")"
  cat > "$AUTOSTART" <<EOF
[Desktop Entry]
Type=Application
Name=netwatch live view
Comment=Live status of netwatch (logging continues if this is closed)
Exec=$TERM_APP --title=netwatch -e python3 $DEST/netwatch.py --watch -d $DEST/netwatch.db
X-GNOME-Autostart-enabled=true
EOF
  chown -R "$RUN_USER:" "$HOME_DIR/.config"
  say "a live netwatch window will open on the desktop at login"
else
  rm -f "$AUTOSTART"
fi

# ---- done ----
PORT="$(cfg WEB_PORT 8080)"
if [ "$PORT" != "0" ]; then
  if [ -n "$(cfg WEB_PASSWORD)" ]; then
    IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
    PAGE="http://${IP:-this-device}:$PORT  (user: admin, your WEB_PASSWORD)"
  else
    PAGE="http://localhost:$PORT  (on this machine only - set WEB_PASSWORD to open it from other devices)"
  fi
else
  PAGE="turned off (WEB_PORT=0)"
fi
cat <<EOF

== Done. netwatch starts automatically at boot and logs to $DEST/netwatch.db
   Status page:   $PAGE
   Live view:     python3 $DEST/netwatch.py --watch -d $DEST/netwatch.db
   Service log:   journalctl -u netwatch -f
   Change settings: edit netwatch.conf, then rerun:  sudo bash install/linux.sh
EOF

#!/bin/bash
# Install / upgrade the HL2DM panel on the Steam Deck. Runs ON the Deck.
#
# Idempotent: safe to re-run after every deploy. Everything lives under $HOME because
# SteamOS has a read-only rootfs and OS updates wipe /usr.
#
#   ./install.sh              install or upgrade, keep existing config
#   ./install.sh --no-enable  install but do not enable autostart
#   ./install.sh --uninstall  remove units, shortcut and panel code (keeps the game + maps)

set -euo pipefail

STAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PANEL_DIR="$HOME/hl2dm-panel"
SERVER_DIR="$HOME/hl2dm-server"
UNIT_DIR="$HOME/.config/systemd/user"
DESKTOP_FILE="$HOME/Desktop/hl2dm-server.desktop"
APPS_DIR="$HOME/.local/share/applications"

ENABLE=1
UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
    --no-enable) ENABLE=0 ;;
    --uninstall) UNINSTALL=1 ;;
    *)
        echo "unknown option: $arg" >&2
        exit 2
        ;;
    esac
done

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!!\033[0m %s\n' "$*" >&2; }
die() {
    printf '\033[1;31mxxx\033[0m %s\n' "$*" >&2
    exit 1
}

# --------------------------------------------------------------------- uninstall

if [ "$UNINSTALL" = 1 ]; then
    say "Stopping and disabling services"
    systemctl --user disable --now hl2dm.service hl2dm-panel.service hl2dm-inhibit.service 2>/dev/null || true
    rm -f "$UNIT_DIR"/hl2dm.service "$UNIT_DIR"/hl2dm-panel.service "$UNIT_DIR"/hl2dm-inhibit.service
    systemctl --user daemon-reload
    rm -f "$DESKTOP_FILE" "$APPS_DIR/hl2dm-server.desktop"
    say "Removing panel code (config and maps are kept)"
    rm -rf "$PANEL_DIR/lib" "$PANEL_DIR/bin" "$PANEL_DIR/share"
    say "Done. $PANEL_DIR/data and $SERVER_DIR were left alone."
    exit 0
fi

# ------------------------------------------------------------------- preflight

say "Preflight"
[ -d "$SERVER_DIR" ] || die "no game server at $SERVER_DIR"
[ -x "$SERVER_DIR/srcds_run" ] || die "no srcds_run at $SERVER_DIR"
command -v python3 >/dev/null || die "python3 not found"
command -v script >/dev/null || die "script(1) not found - srcds needs it for a pty"
command -v systemctl >/dev/null || die "systemctl not found"
python3 - <<'PY' || die "python3 is too old (need 3.11+)"
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
PY
echo "    python3 $(python3 -V 2>&1 | cut -d' ' -f2), $(script --version | head -1)"

# SteamOS kills a user's processes on logout unless lingering is on, which silently takes
# the server down whenever the SSH session ends.
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != "yes" ]; then
    say "Enabling user lingering (keeps services alive after logout)"
    loginctl enable-linger "$USER" || warn "could not enable lingering; the server will stop when you log out"
fi

# ------------------------------------------------------- retire the old arrangement

if [ -f "$UNIT_DIR/hl2dm.service" ] && grep -q "tmux new-session" "$UNIT_DIR/hl2dm.service" 2>/dev/null; then
    say "Replacing the old tmux-based unit"
    systemctl --user stop hl2dm.service 2>/dev/null || true
    tmux kill-session -t hl2dm 2>/dev/null || true
    cp "$UNIT_DIR/hl2dm.service" "$UNIT_DIR/hl2dm.service.pre-panel.bak"
fi

# ---------------------------------------------------------------------- install

say "Installing panel into $PANEL_DIR"
mkdir -p "$PANEL_DIR"/{lib,bin,share,data} "$UNIT_DIR" "$APPS_DIR"
# Replace the code wholesale so a renamed or deleted module cannot linger and shadow the
# new one; data/ is never touched.
rm -rf "$PANEL_DIR/lib/hl2dm_panel"
cp -r "$STAGE_DIR/panel/hl2dm_panel" "$PANEL_DIR/lib/"
cp "$STAGE_DIR/panel/bin/"* "$PANEL_DIR/bin/"
cp "$STAGE_DIR/desktop/hl2dm-server.svg" "$PANEL_DIR/share/"
chmod +x "$PANEL_DIR/bin/"*
chmod 700 "$PANEL_DIR/data"
find "$PANEL_DIR/lib" -type f -name '*.py' -exec chmod 644 {} +

say "Installing systemd user units"
for unit in hl2dm.service hl2dm-panel.service hl2dm-inhibit.service; do
    install -m 644 "$STAGE_DIR/systemd/$unit" "$UNIT_DIR/$unit"
done
systemctl --user daemon-reload

say "Generating server.cfg, mapcycle.txt and launch arguments"
PYTHONPATH="$PANEL_DIR/lib" python3 -m hl2dm_panel render-cfg

say "Installing the desktop shortcut"
install -m 755 "$STAGE_DIR/desktop/hl2dm-server.desktop" "$APPS_DIR/hl2dm-server.desktop"
mkdir -p "$HOME/Desktop"
install -m 755 "$STAGE_DIR/desktop/hl2dm-server.desktop" "$DESKTOP_FILE"
# KDE refuses to run a .desktop file it does not consider trusted; the executable bit is
# what marks it trusted, and it must be set on the copy sitting on the Desktop.
chmod +x "$DESKTOP_FILE"
command -v kbuildsycoca6 >/dev/null && kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true

# ------------------------------------------------------------------------ start

if [ "$ENABLE" = 1 ]; then
    say "Enabling autostart on boot"
    systemctl --user enable hl2dm-panel.service hl2dm.service >/dev/null
fi

# The sleep blocker is enabled separately and deliberately NOT tied to boot: it is
# WantedBy=hl2dm.service, so systemd starts it with the game server and stops it with it.
# The disable first clears the old default.target.wants symlink from installs where this unit
# started at boot and then held an idle inhibitor forever — which stopped the Deck blanking,
# locking or suspending even with the server shut down.
systemctl --user disable hl2dm-inhibit.service >/dev/null 2>&1 || true
systemctl --user enable hl2dm-inhibit.service >/dev/null 2>&1 || true

say "Starting the panel"
systemctl --user restart hl2dm-panel.service
sleep 2

say "Restarting the game server on the new unit"
systemctl --user restart hl2dm.service

PANEL_PORT="$(python3 - <<'PY'
import json, pathlib
p = pathlib.Path.home() / "hl2dm-panel/data/config.json"
try:
    print(json.loads(p.read_text())["panel_port"])
except Exception:
    print(27100)
PY
)"
LAN_IP="$(ip -4 -br addr show scope global | awk '{print $3}' | cut -d/ -f1 | head -1)"

cat <<EOF

$(say "Installed.")

  Panel        http://${LAN_IP:-<deck-ip>}:${PANEL_PORT}/     (LAN / ZeroTier only - do not port-forward)
  RCON pass    $(PYTHONPATH="$PANEL_DIR/lib" python3 -m hl2dm_panel secrets | head -1 | awk '{print $2}')
  Desktop icon $DESKTOP_FILE   (click toggles the server; right-click for everything else)

  Next:
    1. Open the panel and set a login password (first visit asks).
    2. Install a bot engine, then pick it in the Bots tab:
         ./scripts/install-64bit.sh && ./scripts/install-botrix.sh   (Botrix, 64-bit)
         ./scripts/install-hrcbot.sh                                 (hrcbot, any map)
    3. Settings > go public, paste a GSLT token, then forward the ports.

  Handy:
    $PANEL_DIR/bin/hl2dm-ctl status
    $PANEL_DIR/bin/hl2dm-ctl console
    journalctl --user -u hl2dm-panel -f

EOF

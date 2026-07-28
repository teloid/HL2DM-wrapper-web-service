#!/bin/bash
# Install hrcbot (Hurricane Bot) for HL2DM. Runs ON the server host.
#
# hrcbot is a 2013 Valve server plugin that still loads on this engine, and it is the
# only bot system here that needs no per-map authoring: it derives its own navigation
# data at runtime. That makes it the fallback for maps nobody has waypointed. Movement is
# more robotic than Botrix's, but it works anywhere.
#
# It is a 32-bit plugin, so the panel runs it under the 32-bit engine (engine_mode 32).
# Botrix is the primary engine and runs 64-bit; see scripts/install-botrix.sh.
#
#   ./install-hrcbot.sh              install or update hrcbot
#   ./install-hrcbot.sh --uninstall  remove hrcbot (the game itself is untouched)

set -euo pipefail

SERVER_DIR="${HL2DM_SERVER_DIR:-$HOME/hl2dm-server}"
GAME_DIR="$SERVER_DIR/hl2mp"
DL_DIR="${HL2DM_PANEL_DIR:-$HOME/hl2dm-panel}/.dl"

HRCBOT_URL="https://hurrikhan.eu/hrcbot/hrcbot-1.3.4-20130501.tar.bz2"

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() {
    printf '\033[1;31mxxx\033[0m %s\n' "$*" >&2
    exit 1
}

if [ "${1:-}" = "--uninstall" ]; then
    say "Removing hrcbot"
    rm -rf "$GAME_DIR/addons/hrcbot_server_plugin"
    rm -f "$GAME_DIR/addons/hrcbot_server_plugin.so" \
          "$GAME_DIR/addons/hrcbot_server_plugin.vdf" \
          "$GAME_DIR/addons/hrcbot_server_plugin.vdf.off"
    say "Done. Restart the server: systemctl --user restart hl2dm"
    exit 0
fi

[ -d "$GAME_DIR" ] || die "no game dir at $GAME_DIR"

say "Installing hrcbot (Hurricane Bot 1.3.4, 2013)"
mkdir -p "$DL_DIR"
curl -fsSL --retry 3 -o "$DL_DIR/hrcbot.tar.bz2" "$HRCBOT_URL"
rm -rf "$DL_DIR"/hrcbot-*/
tar xjf "$DL_DIR/hrcbot.tar.bz2" -C "$DL_DIR"
src=$(ls -d "$DL_DIR"/hrcbot-*/ | head -1)
mkdir -p "$GAME_DIR/addons"
cp "$src/addons/hrcbot_server_plugin.so" "$GAME_DIR/addons/"
cp -rn "$src/addons/hrcbot_server_plugin" "$GAME_DIR/addons/" 2>/dev/null || true
# Its licence requires the original text files to travel with the binaries.
cp "$src"/*.TXT "$GAME_DIR/addons/hrcbot_server_plugin/" 2>/dev/null || true
# The VDF is what makes the engine load it, and only at boot: srcds answers
# "cannot load a plugin while running a map" to plugin_load. Installed disabled so the
# panel decides which bot system is in charge (it parks/unparks .vdf <-> .vdf.off).
printf '"Plugin"\n{\n\t"file" "addons/hrcbot_server_plugin"\n}\n' \
    > "$GAME_DIR/addons/hrcbot_server_plugin.vdf.off"

cat <<EOF

$(say "Installed but not enabled.")

  Turn it on in the panel's Bots tab (engine switches to 32-bit), then restart:
                        systemctl --user restart hl2dm

  Its navigation data lands in addons/hrcbot_server_plugin/<map>-<n>.hrcbot.
  Back those up: the author calls them "a critical part of the AI".

EOF

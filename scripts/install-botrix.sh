#!/bin/bash
# Install Botrix (the HL2DM-specific bot with per-bot AI levels + auto-waypoints).
# Runs ON the Deck. Botrix needs the 64-bit engine, so run scripts/install-64bit.sh first.
#
#   ./install-botrix.sh          download + install Botrix, patch its config
#   ./install-botrix.sh --uninstall
#
# What this sets up, all established against a live boot:
#  - botrix.so (x86-64 Linux plugin, borzh/botrix, BUILD Feb 2025) into hl2mp/addons/
#  - addons/botrix/ (config.ini + 121 bundled waypoint graphs, incl. all 8 stock maps)
#  - addons/botrix.vdf so the server loads it (parked/unparked per engine mode by the panel)
#  - a config.ini patch: Botrix derives the "game" folder from the module path, which under
#    the ctypes launcher is bin/linux64, so it sees game="bin". Adding bin/linux64/
#    hl2dm-server to the games line makes the HL2DM mod section match and its movement
#    tuning load (otherwise: "no mod that matches current game").
#  - the unsuffixed 64-bit lib symlinks Botrix links against (libtier0.so, libvstdlib.so)
#    — created by install-64bit.sh; re-checked here.

set -euo pipefail
SERVER="${HL2DM_SERVER_DIR:-$HOME/hl2dm-server}"
G="$SERVER/hl2mp"
DL="${HL2DM_PANEL_DIR:-$HOME/hl2dm-panel}/.dl"
SO_URL="https://github.com/borzh/botrix/raw/master/botrix.so"
SRC_URL="https://github.com/borzh/botrix/archive/refs/heads/master.tar.gz"

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mxxx\033[0m %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" = "--uninstall" ]; then
    say "Removing Botrix"
    rm -f "$G/addons/botrix.so" "$G/addons/botrix.vdf" "$G/addons/botrix.vdf.off"
    rm -rf "$G/addons/botrix"
    say "Done (waypoints and config removed). Engine libs/symlinks left in place."
    exit 0
fi

[ -d "$G/addons" ] || mkdir -p "$G/addons"
[ -d "$SERVER/bin/linux64" ] || die "no bin/linux64 — run scripts/install-64bit.sh first"
command -v curl >/dev/null || die "curl not found"
mkdir -p "$DL"

say "Downloading botrix.so (x86-64 Linux plugin)"
curl -fsSL --retry 3 -o "$DL/botrix.so" "$SO_URL"
file "$DL/botrix.so" | grep -q "64-bit" || die "downloaded botrix.so is not 64-bit"

say "Downloading Botrix runtime (config + waypoints)"
curl -fsSL --retry 3 -o "$DL/botrix-src.tar.gz" "$SRC_URL"
rm -rf "$DL/botrix-master"
tar xzf "$DL/botrix-src.tar.gz" -C "$DL"

say "Installing into $G/addons"
cp "$DL/botrix.so" "$G/addons/botrix.so"
# runtime/addons/botrix/ holds config.ini and waypoints/
cp -r "$DL/botrix-master/runtime/addons/botrix" "$G/addons/"
printf '"Plugin"\n{\n\t"file" "addons/botrix"\n}\n' > "$G/addons/botrix.vdf"

WP=$(ls "$G/addons/botrix/waypoints"/*.way 2>/dev/null | wc -l)
say "$WP waypoint graphs installed"

# --- config.ini patch: make the HL2DM mod section match under the ctypes launcher -----
CFG="$G/addons/botrix/config.ini"
[ -f "$CFG.orig" ] || cp "$CFG" "$CFG.orig"
if ! grep -q "^games = Half-Life 2 Deathmatch.*bin" "$CFG"; then
    python3 - "$CFG" <<'PY'
import sys
p = sys.argv[1]
t = open(p, encoding="utf-8", errors="replace").read()
old = "games = Half-Life 2 Deathmatch, HL2DM,  Source Sdk Base 2013 Multiplayer"
if old in t and ", bin," not in t:
    t = t.replace(old, old + ", bin, linux64, hl2dm-server")
    open(p, "w", encoding="utf-8").write(t)
    print("    patched games line so the HL2DM mod section matches")
PY
fi

# --- the unsuffixed 64-bit libs Botrix links against ---------------------------------
say "Ensuring 64-bit unsuffixed lib symlinks (Botrix links libtier0.so, libvstdlib.so)"
cd "$SERVER/bin/linux64"
for base in libtier0 libvstdlib; do
    if [ ! -e "${base}.so" ] && [ -e "${base}_srv.so" ]; then
        ln -s "${base}_srv.so" "${base}.so"
        echo "    linked ${base}.so -> ${base}_srv.so"
    fi
done

cat <<EOF

$(say "Botrix installed.")
  Switch to it in the panel: Bots tab -> Botrix (this flips the engine to 64-bit and
  restarts). Or set bot_engine=botrix + engine_mode=64 and restart hl2dm.
  Verify after restart:
    journalctl --user -u hl2dm -n 40 -o cat | grep -i botrix   # expect "Botrix plugin 1.0.1"
  AI levels: fool < stupied < normal < smart < pro (+ random).
EOF

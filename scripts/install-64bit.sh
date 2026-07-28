#!/bin/bash
# Prepare the HL2DM install to run the 64-bit engine. Runs ON the Deck.
#
# Valve ships the whole 64-bit engine in the 232370 dedicated-server depot but omits the
# srcds_linux64 launcher. This project replaces the launcher with panel/bin/srcds-run-64
# (a ctypes shim — no compiler needed), so the only thing this script has to sort out is
# a matching-vintage 64-bit libsteam_api.so.
#
# The catch: the 64-bit engine imports the OLD un-suffixed SteamInternal_GameServer_Init
# and SteamInternal_FindOrCreate* symbols. Modern Steam runtimes only export the _V2 forms.
# So we cannot use ~/.local/share/Steam/steamrt64/libsteam_api.so — it gives
# "undefined symbol". We need a Steamworks ~1.53 vintage lib that exports all 17 symbols
# the 64-bit engine/dedicated/server modules need. This script finds one already present on
# the machine (Proton and several games bundle it) and, failing that, tells you how to fetch
# one anonymously from a Source 2013 dedicated server.
#
#   ./install-64bit.sh          find + install a matching libsteam_api.so, verify a boot
#   ./install-64bit.sh --check  report only, change nothing

set -euo pipefail
SERVER="${HL2DM_SERVER_DIR:-$HOME/hl2dm-server}"
LIB64="$SERVER/bin/linux64"
CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mxxx\033[0m %s\n' "$*" >&2; exit 1; }

[ -d "$LIB64" ] || die "no $LIB64 — this install has no 64-bit engine libs"

# The exact symbols the three 64-bit modules import from libsteam_api.so.
say "Collecting the Steam symbols the 64-bit engine needs"
mapfile -t NEED < <(
  for m in "$LIB64/engine_srv.so" "$LIB64/dedicated_srv.so" "$SERVER/hl2mp/bin/linux64/server_srv.so"; do
    [ -f "$m" ] && nm -D -u "$m" 2>/dev/null | grep -oE 'Steam[A-Za-z0-9_]+'
  done | sort -u )
echo "    ${#NEED[@]} symbols required (incl. un-suffixed SteamInternal_GameServer_Init)"

covers_all() {  # $1 = candidate .so
  file -b "$1" 2>/dev/null | grep -q '64-bit' || return 1
  local have; have=$(nm -D --defined-only "$1" 2>/dev/null | grep -oE 'Steam[A-Za-z0-9_]+')
  local s
  for s in "${NEED[@]}"; do grep -qxF "$s" <<<"$have" || return 1; done
  return 0
}

# Already correct?
if covers_all "$LIB64/libsteam_api.so"; then
  say "bin/linux64/libsteam_api.so already exports all ${#NEED[@]} symbols — nothing to do"
else
  say "Searching the Steam library for a matching-vintage 64-bit libsteam_api.so"
  match=""
  while IFS= read -r f; do
    if covers_all "$f"; then match="$f"; break; fi
  done < <(find "$HOME/.local/share/Steam" "$HOME/.steam" -name 'libsteam_api.so' 2>/dev/null)
  if [ -z "$match" ]; then
    cat >&2 <<EOF
xxx No matching libsteam_api.so found on the machine.
    Fetch one anonymously from a Source 2013 dedicated server, e.g. TF2 (232250):
      ~/steamcmd/steamcmd.sh +login anonymous +app_update 232250 validate +quit
    then copy its bin/linux64/libsteam_api.so (or bin/x64/) into $LIB64/.
EOF
    exit 1
  fi
  say "Found: $match"
  [ "$CHECK_ONLY" = 1 ] && { echo "    (--check: not installing)"; exit 0; }
  cp -n "$LIB64/libsteam_api.so" "$LIB64/libsteam_api.so.toonew" 2>/dev/null || true
  cp "$match" "$LIB64/libsteam_api.so"
  say "Installed a ${#NEED[@]}/${#NEED[@]} libsteam_api.so into bin/linux64/"
fi

[ "$CHECK_ONLY" = 1 ] && exit 0

# Unsuffixed 64-bit lib symlinks. Valve names the 64-bit libs *_srv.so, but TF2-style
# server plugins (Botrix) link the unsuffixed libtier0.so / libvstdlib.so. Provide them so
# such a plugin's dlopen finds a 64-bit lib (not the 32-bit one in bin/).
say "Ensuring unsuffixed 64-bit lib symlinks for server plugins"
( cd "$LIB64"
  for base in libtier0 libvstdlib; do
    if [ ! -e "${base}.so" ] && [ -e "${base}_srv.so" ]; then
      ln -s "${base}_srv.so" "${base}.so" && echo "    linked ${base}.so -> ${base}_srv.so"
    fi
  done )

# Smoke test: boot 64-bit on a spare port under a pty, confirm it hibernates.
say "Smoke-testing a 64-bit boot on port 27016 (LAN-only, separate from the live server)"
LAUNCHER="${HL2DM_PANEL_DIR:-$HOME/hl2dm-panel}/bin/srcds-run-64"
[ -f "$LAUNCHER" ] || LAUNCHER="$(cd "$(dirname "$0")/../panel/bin" && pwd)/srcds-run-64"
cd "$SERVER"
export LD_LIBRARY_PATH="$LIB64:$SERVER/bin"
timeout 60 script -q -e -f -c "python3 '$LAUNCHER' -game hl2mp -console -port 27016 +sv_lan 1 +maxplayers 24 +tv_enable 0 +map dm_lockdown" /dev/null > /tmp/srcds64_smoke.log 2>&1 || true
if grep -q "Server is hibernating" /tmp/srcds64_smoke.log; then
  say "64-bit engine booted successfully (reached hibernation)."
  echo "    Launch it for real with:  LD_LIBRARY_PATH=$LIB64:$SERVER/bin \\"
  echo "      script -qefc \"python3 $LAUNCHER -game hl2mp -console -port 27015 ...\" /dev/null"
  echo
  echo "    NOTE: 32-bit plugins (Metamod:Source, RCBot2, hrcbot) do NOT load in 64-bit mode."
  echo "    Install the x64 plugin stack before switching a bots server over."
else
  echo "    Boot did not reach hibernation — see /tmp/srcds64_smoke.log" >&2
  tail -15 /tmp/srcds64_smoke.log >&2
  exit 1
fi

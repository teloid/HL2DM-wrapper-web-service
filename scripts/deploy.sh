#!/bin/bash
# Push this repo to the Steam Deck and run the installer there. Runs on the Mac.
#
#   ./scripts/deploy.sh                 sync + install + restart
#   ./scripts/deploy.sh --code-only     sync + restart the panel only (fast iteration)
#   ./scripts/deploy.sh --dry-run       show what would be copied
#
# HOST can be overridden:  HOST=deck@192.168.1.50 ./scripts/deploy.sh

set -euo pipefail

HOST="${HOST:-deck@steamdeck}"
# 'steamdeck' is SteamOS's default mDNS name, but it resolves unreliably from some machines.
# If so, set HOST (or FALLBACK_HOST) to the Deck's LAN IP, e.g. deck@192.168.1.50.
FALLBACK_HOST="${FALLBACK_HOST:-}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REMOTE_STAGE="/home/deck/hl2dm-panel/.stage"

CODE_ONLY=0
DRY=()
for arg in "$@"; do
    case "$arg" in
    --code-only) CODE_ONLY=1 ;;
    --dry-run) DRY=(--dry-run) ;;
    *)
        echo "unknown option: $arg" >&2
        exit 2
        ;;
    esac
done

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }

say "Checking $HOST is reachable"
if ! ssh -o ConnectTimeout=10 -o BatchMode=yes "$HOST" true 2>/dev/null; then
    if [ -n "$FALLBACK_HOST" ]; then
        say "$HOST unreachable, trying $FALLBACK_HOST"
        ssh -o ConnectTimeout=10 -o BatchMode=yes "$FALLBACK_HOST" true
        HOST="$FALLBACK_HOST"
    else
        echo "cannot reach $HOST — set HOST=deck@<ip> (or FALLBACK_HOST=deck@<ip>)" >&2
        exit 1
    fi
fi

say "Syncing to $HOST:$REMOTE_STAGE"
ssh "$HOST" "mkdir -p $REMOTE_STAGE"
# --delete keeps the staging dir a mirror, so a file removed here disappears there too.
# No paths here contain spaces, which matters because macOS ships openrsync without
# --protect-args.
# ${DRY[@]+...} guards the expansion: macOS still ships bash 3.2, where an empty array
# under `set -u` is an unbound-variable error.
rsync -az --delete ${DRY[@]+"${DRY[@]}"} \
    --exclude '.git' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    "$REPO/panel" "$REPO/systemd" "$REPO/desktop" "$REPO/scripts" \
    "$HOST:$REMOTE_STAGE/"

if [ "${#DRY[@]+${#DRY[@]}}" != "" ] && [ ${#DRY[@]} -gt 0 ]; then
    say "Dry run finished; nothing was installed."
    exit 0
fi

if [ "$CODE_ONLY" = 1 ]; then
    say "Fast path: replacing panel code and restarting the panel"
    ssh "$HOST" '
        set -e
        rm -rf ~/hl2dm-panel/lib/hl2dm_panel
        cp -r ~/hl2dm-panel/.stage/panel/hl2dm_panel ~/hl2dm-panel/lib/
        cp ~/hl2dm-panel/.stage/panel/bin/* ~/hl2dm-panel/bin/
        chmod +x ~/hl2dm-panel/bin/*
        systemctl --user restart hl2dm-panel.service
        sleep 2
        systemctl --user is-active hl2dm-panel.service
    '
    say "Panel restarted."
    exit 0
fi

say "Running the installer on the Deck"
ssh -t "$HOST" "chmod +x $REMOTE_STAGE/scripts/*.sh && $REMOTE_STAGE/scripts/install.sh"

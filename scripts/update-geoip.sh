#!/bin/bash
# Build the panel's offline IPv4 -> country table. Runs ON the server.
#
# Downloads the five Regional Internet Registries' own "delegated-extended" statistics
# files and flattens them into data/ip2country.tsv (start-int, end-int, country-code).
#
# Why this rather than a geolocation API: the panel then resolves visitor addresses
# locally, so player IP addresses are never sent to a third party. It is also the same
# registry data whois would report, in bulk, and SteamOS ships no whois binary.
#
# Re-run occasionally (monthly is plenty) to pick up new allocations.
#
#   ./update-geoip.sh

set -euo pipefail

PANEL_DIR="${HL2DM_PANEL_DIR:-$HOME/hl2dm-panel}"
DATA_DIR="$PANEL_DIR/data"
DL_DIR="$PANEL_DIR/.dl/geoip"
OUT="$DATA_DIR/ip2country.tsv"

BASES=(
    "https://ftp.ripe.net/pub/stats/ripencc/delegated-ripencc-extended-latest"
    "https://ftp.arin.net/pub/stats/arin/delegated-arin-extended-latest"
    "https://ftp.apnic.net/stats/apnic/delegated-apnic-extended-latest"
    "https://ftp.lacnic.net/pub/stats/lacnic/delegated-lacnic-extended-latest"
    "https://ftp.afrinic.net/pub/stats/afrinic/delegated-afrinic-extended-latest"
)

say() { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!!\033[0m %s\n' "$*" >&2; }

mkdir -p "$DATA_DIR" "$DL_DIR"

got=0
for url in "${BASES[@]}"; do
    name=$(basename "$url")
    say "Fetching $name"
    if curl -fsSL --retry 2 --max-time 180 -o "$DL_DIR/$name.part" "$url"; then
        mv "$DL_DIR/$name.part" "$DL_DIR/$name"
        got=$((got + 1))
    else
        warn "could not fetch $name — continuing with the rest"
        rm -f "$DL_DIR/$name.part"
    fi
done
[ "$got" -gt 0 ] || {
    warn "no registry files fetched; leaving any existing table in place"
    exit 1
}

say "Building $OUT"
python3 - "$DL_DIR" "$OUT" <<'PY'
import pathlib
import sys

src = pathlib.Path(sys.argv[1])
out = pathlib.Path(sys.argv[2])

rows = []
for path in sorted(src.glob("delegated-*")):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if "|ipv4|" not in line:
                continue
            bits = line.rstrip("\n").split("|")
            # registry|cc|type|start|value|date|status[|opaque-id|...]
            if len(bits) < 7:
                continue
            cc, start, value, status = bits[1].strip().upper(), bits[3], bits[4], bits[6].strip()
            # Skip summary lines and unallocated space; keep assigned/allocated only.
            if not cc or len(cc) != 2 or status not in ("allocated", "assigned"):
                continue
            try:
                octets = [int(p) for p in start.split(".")]
                count = int(value)
            except ValueError:
                continue
            if len(octets) != 4 or count < 1:
                continue
            begin = (octets[0] << 24) | (octets[1] << 16) | (octets[2] << 8) | octets[3]
            rows.append((begin, begin + count - 1, cc))

rows.sort(key=lambda r: r[0])
# Merge adjacent ranges of the same country to shrink the table.
merged = []
for begin, end, cc in rows:
    if merged and merged[-1][2] == cc and begin <= merged[-1][1] + 1:
        if end > merged[-1][1]:
            merged[-1][1] = end
        continue
    merged.append([begin, end, cc])

tmp = out.with_suffix(".tsv.tmp")
with open(tmp, "w", encoding="utf-8") as fh:
    for begin, end, cc in merged:
        fh.write(f"{begin}\t{end}\t{cc}\n")
tmp.replace(out)

countries = len({cc for _, _, cc in merged})
print(f"    {len(merged)} ranges covering {countries} countries")
PY

ls -la "$OUT"
say "Done. The panel picks the new table up automatically (no restart needed)."

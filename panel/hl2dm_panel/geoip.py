"""Offline IPv4 -> country lookup.

Deliberately offline: the panel resolves visitor addresses against a local table instead of
calling a geolocation API, so player IP addresses are never sent to a third party. The table
is built by ``scripts/update-geoip.sh`` from the five Regional Internet Registries' own
``delegated-extended`` statistics files — the same registry data ``whois`` reports, in bulk
form, which is both more accurate for country attribution and vastly faster than one whois
query per visitor. (There is no ``whois`` binary on SteamOS anyway.)

Format of ``data/ip2country.tsv``: ``<start-int>\\t<end-int>\\t<CC>``, sorted by start, one
IPv4 range per line. Absent table => every lookup returns unknown, and the UI says so rather
than guessing.

IPv6 is not covered: HL2DM clients connect over IPv4 in practice, and a v6 address simply
resolves to unknown.
"""

from __future__ import annotations

import bisect
import threading
from array import array

from . import config

TABLE = config.DATA_DIR / "ip2country.tsv"

_lock = threading.Lock()
_starts: array | None = None      # array('L') of range start addresses
_ends: array | None = None        # array('L') of range end addresses (inclusive)
_codes: list[str] = []            # parallel list of ISO-3166 alpha-2 codes
_mtime: float = -1.0

# Only the names worth spelling out; anything else falls back to the bare code, so an
# unrecognised or newly-assigned CC still displays sensibly instead of blank.
COUNTRY_NAMES = {
    "AD": "Andorra", "AE": "United Arab Emirates", "AF": "Afghanistan", "AL": "Albania",
    "AM": "Armenia", "AO": "Angola", "AR": "Argentina", "AT": "Austria", "AU": "Australia",
    "AZ": "Azerbaijan", "BA": "Bosnia and Herzegovina", "BD": "Bangladesh", "BE": "Belgium",
    "BG": "Bulgaria", "BH": "Bahrain", "BO": "Bolivia", "BR": "Brazil", "BY": "Belarus",
    "CA": "Canada", "CH": "Switzerland", "CL": "Chile", "CN": "China", "CO": "Colombia",
    "CR": "Costa Rica", "CU": "Cuba", "CY": "Cyprus", "CZ": "Czechia", "DE": "Germany",
    "DK": "Denmark", "DO": "Dominican Republic", "DZ": "Algeria", "EC": "Ecuador",
    "EE": "Estonia", "EG": "Egypt", "ES": "Spain", "ET": "Ethiopia", "FI": "Finland",
    "FR": "France", "GB": "United Kingdom", "GE": "Georgia", "GH": "Ghana", "GR": "Greece",
    "GT": "Guatemala", "HK": "Hong Kong", "HN": "Honduras", "HR": "Croatia", "HU": "Hungary",
    "ID": "Indonesia", "IE": "Ireland", "IL": "Israel", "IN": "India", "IQ": "Iraq",
    "IR": "Iran", "IS": "Iceland", "IT": "Italy", "JM": "Jamaica", "JO": "Jordan",
    "JP": "Japan", "KE": "Kenya", "KG": "Kyrgyzstan", "KH": "Cambodia", "KR": "South Korea",
    "KW": "Kuwait", "KZ": "Kazakhstan", "LB": "Lebanon", "LK": "Sri Lanka", "LT": "Lithuania",
    "LU": "Luxembourg", "LV": "Latvia", "LY": "Libya", "MA": "Morocco", "MD": "Moldova",
    "ME": "Montenegro", "MK": "North Macedonia", "MN": "Mongolia", "MT": "Malta",
    "MX": "Mexico", "MY": "Malaysia", "NG": "Nigeria", "NI": "Nicaragua", "NL": "Netherlands",
    "NO": "Norway", "NP": "Nepal", "NZ": "New Zealand", "OM": "Oman", "PA": "Panama",
    "PE": "Peru", "PH": "Philippines", "PK": "Pakistan", "PL": "Poland", "PR": "Puerto Rico",
    "PS": "Palestine", "PT": "Portugal", "PY": "Paraguay", "QA": "Qatar", "RO": "Romania",
    "RS": "Serbia", "RU": "Russia", "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore",
    "SI": "Slovenia", "SK": "Slovakia", "SV": "El Salvador", "SY": "Syria", "TH": "Thailand",
    "TN": "Tunisia", "TR": "Türkiye", "TT": "Trinidad and Tobago", "TW": "Taiwan",
    "UA": "Ukraine", "US": "United States", "UY": "Uruguay", "UZ": "Uzbekistan",
    "VE": "Venezuela", "VN": "Vietnam", "ZA": "South Africa", "ZW": "Zimbabwe",
}


def ip_to_int(ip: str) -> int | None:
    parts = str(ip or "").strip().split(".")
    if len(parts) != 4:
        return None
    value = 0
    for part in parts:
        if not part.isdigit():
            return None
        octet = int(part)
        if octet > 255:
            return None
        value = (value << 8) | octet
    return value


def is_private(ip: str) -> bool:
    """RFC1918 / loopback / link-local — a LAN visitor has no meaningful country."""
    n = ip_to_int(ip)
    if n is None:
        return False
    return (
        n >> 24 == 10                      # 10/8
        or n >> 24 == 127                  # 127/8
        or 0xAC100000 <= n <= 0xAC1FFFFF   # 172.16/12
        or n >> 16 == 0xC0A8               # 192.168/16
        or n >> 16 == 0xA9FE               # 169.254/16
    )


def flag(code: str) -> str:
    """Regional-indicator flag emoji for an alpha-2 code — no lookup table needed."""
    code = str(code or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in code)


def country_name(code: str) -> str:
    code = str(code or "").strip().upper()
    return COUNTRY_NAMES.get(code, code)


def available() -> bool:
    return TABLE.is_file()


def _load() -> None:
    """(Re)load the table if it changed. Cheap no-op once warm."""
    global _starts, _ends, _codes, _mtime
    try:
        stat = TABLE.stat()
    except OSError:
        _starts, _ends, _codes, _mtime = None, None, [], -1.0
        return
    if _starts is not None and stat.st_mtime == _mtime:
        return
    starts, ends, codes = array("L"), array("L"), []
    try:
        with open(TABLE, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                bits = line.split("\t")
                if len(bits) < 3:
                    continue
                try:
                    start, end = int(bits[0]), int(bits[1])
                except ValueError:
                    continue
                starts.append(start)
                ends.append(end)
                # intern: thousands of rows share ~250 distinct codes
                codes.append(str(bits[2].strip()).upper())
    except OSError:
        return
    _starts, _ends, _codes, _mtime = starts, ends, codes, stat.st_mtime


def lookup(ip: str) -> str:
    """ISO-3166 alpha-2 for an IPv4 address, or "" when unknown/private/no table."""
    n = ip_to_int(ip)
    if n is None or is_private(ip):
        return ""
    with _lock:
        _load()
        if not _starts:
            return ""
        # Rightmost range whose start <= n, then confirm n falls inside it.
        idx = bisect.bisect_right(_starts, n) - 1
        if 0 <= idx < len(_starts) and n <= _ends[idx]:
            return _codes[idx]
    return ""


def describe(ip: str) -> dict:
    """Everything the UI wants about one address."""
    code = lookup(ip)
    return {
        "ip": ip or "",
        "country": code,
        "country_name": country_name(code) if code else ("LAN" if is_private(ip) else ""),
        "flag": flag(code),
    }


def status() -> dict:
    with _lock:
        _load()
        rows = len(_starts) if _starts else 0
    return {
        "available": available(),
        "ranges": rows,
        "table": str(TABLE),
        "hint": "" if rows else "Run scripts/update-geoip.sh on the server to build the IP→country table.",
    }

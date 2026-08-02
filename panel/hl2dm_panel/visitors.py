"""Who has actually played here — a durable, bot-free visitor roll.

Separate from :mod:`events` on purpose. The event log is a rotating window (4 MiB, then the
older half is dropped), which is right for "what happened last night" but useless for "every
human who has ever visited". This keeps one row per **Steam id** — the stable key, since
players rename themselves — accumulating session count and total time, plus the last address
seen and the country it resolves to.

Only humans ever reach this module: entries come from ``status`` output, where the engine
marks fake clients with the BOT uniqueid, so bots and SourceTV cannot appear here at all.

Addresses stay on this machine. Country comes from the offline table in :mod:`geoip`; no
visitor address is ever sent to a geolocation service.
"""

from __future__ import annotations

import json
import re
import threading
import time

from . import config, geoip

STORE = config.DATA_DIR / "visitors.json"
MAX_NAMES = 8          # aliases remembered per player, newest first
MAX_VISITORS = 5000    # a hard cap so the file cannot grow without bound

_lock = threading.Lock()


def _load_unlocked() -> dict:
    try:
        with open(STORE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_unlocked(data: dict) -> None:
    if len(data) > MAX_VISITORS:  # drop the least recently seen
        keep = sorted(data.items(), key=lambda kv: -float(kv[1].get("last_seen", 0)))[:MAX_VISITORS]
        data = dict(keep)
    # 0600: this file pairs names with IP addresses, so keep it owner-only like config.json.
    config._atomic_write(STORE, json.dumps(data, separators=(",", ":"), default=str), mode=0o600)


def note_join(steamid: str, name: str, ip: str = "", when: float | None = None) -> dict:
    """Record a human connecting. Returns the updated row."""
    steamid = str(steamid or "").strip()
    if not steamid or steamid == "BOT":
        return {}
    now = float(when or time.time())
    with _lock:
        data = _load_unlocked()
        row = data.get(steamid) or {
            "steamid": steamid, "names": [], "ip": "", "country": "",
            "first_seen": now, "last_seen": now, "sessions": 0, "seconds": 0,
        }
        name = str(name or "").strip()
        if name:
            names = [n for n in row.get("names", []) if n != name]
            row["names"] = ([name] + names)[:MAX_NAMES]
        if ip:
            row["ip"] = ip
            code = geoip.lookup(ip)
            if code:
                row["country"] = code
        row["sessions"] = int(row.get("sessions", 0)) + 1
        row["last_seen"] = now
        row["first_seen"] = min(float(row.get("first_seen", now)), now)
        row["_open"] = now  # session start, closed by note_leave
        data[steamid] = row
        _save_unlocked(data)
        return dict(row)


def note_leave(steamid: str, when: float | None = None) -> dict:
    """Close an open session and bank its duration."""
    steamid = str(steamid or "").strip()
    if not steamid:
        return {}
    now = float(when or time.time())
    with _lock:
        data = _load_unlocked()
        row = data.get(steamid)
        if not row:
            return {}
        start = row.pop("_open", None)
        if start is not None and now > float(start):
            row["seconds"] = int(row.get("seconds", 0)) + int(now - float(start))
        row["last_seen"] = now
        data[steamid] = row
        _save_unlocked(data)
        return dict(row)


def close_all(when: float | None = None) -> int:
    """Bank every open session — used when the server restarts or crashes, since the
    matching leave events never arrive."""
    now = float(when or time.time())
    closed = 0
    with _lock:
        data = _load_unlocked()
        for row in data.values():
            start = row.pop("_open", None)
            if start is not None and now > float(start):
                row["seconds"] = int(row.get("seconds", 0)) + int(now - float(start))
                closed += 1
        if closed:
            _save_unlocked(data)
    return closed


LEGACY_PREFIX = "legacy:"

# Historical joins were recorded by name only, and a bug meant bots could be logged as
# players when the RCON roster check failed. Botrix labels its bots with their AI level —
# "Susan (normal)", "James (pro)" — which is a reliable signature for cleaning that history.
# Live tracking no longer needs this: it reads the BOT flag straight from `status`.
_BOT_NAME = re.compile(r"\((?:fool|stupied|normal|smart|pro|random)\)\s*$", re.I)


def looks_like_bot(name: str, cfg: dict | None = None) -> bool:
    name = str(name or "").strip()
    if not name:
        return True
    if _BOT_NAME.search(name):
        return True
    cfg = cfg or config.load()
    return name in {"SourceTV", str(cfg.get("tv_name") or "")}


def backfill_from_events(log=None) -> dict:
    """Seed the store from the event log for players who visited before Steam ids were
    recorded. Those rows carry no address, so no country — but their time is real and worth
    keeping. Keyed ``legacy:<name>`` and folded into the real row if that player returns.

    Idempotent: legacy rows are recomputed from the log each time, never accumulated.
    """
    from . import events as _events

    log = log or _events.LOG
    open_at: dict[str, float] = {}
    totals: dict[str, dict] = {}

    def close(name: str, ts: float) -> None:
        start = open_at.pop(name, None)
        if start is None:
            return
        row = totals.setdefault(name, {"seconds": 0, "sessions": 0, "first": start, "last": ts})
        if ts > start:
            row["seconds"] += int(ts - start)
        row["last"] = max(row["last"], ts)

    cfg = config.load()
    ordered = sorted(log.tail(limit=200000), key=lambda e: e.get("ts", 0))
    for e in ordered:
        kind, ts = e.get("kind"), float(e.get("ts", 0) or 0)
        if kind == "player_join" and not e.get("steamid"):
            name = str(e.get("name") or "").strip()
            if not name or looks_like_bot(name, cfg):
                continue
            if name in open_at:
                close(name, ts)
            open_at[name] = ts
            row = totals.setdefault(name, {"seconds": 0, "sessions": 0, "first": ts, "last": ts})
            row["sessions"] += 1
            row["first"] = min(row["first"], ts)
        elif kind == "player_leave" and not e.get("steamid"):
            name = str(e.get("name") or "").strip()
            if name and not looks_like_bot(name, cfg):
                close(name, ts)
        elif kind in ("server_crash", "server_start"):
            for name in list(open_at):
                close(name, ts)
    for name in list(open_at):
        close(name, open_at[name])  # never-closed session: contributes no time

    with _lock:
        data = _load_unlocked()
        for key in [k for k in data if k.startswith(LEGACY_PREFIX)]:
            del data[key]
        for name, row in totals.items():
            if row["sessions"] <= 0:
                continue
            data[LEGACY_PREFIX + name] = {
                "steamid": "", "names": [name], "ip": "", "country": "",
                "first_seen": row["first"], "last_seen": row["last"],
                "sessions": row["sessions"], "seconds": row["seconds"], "legacy": True,
            }
        _save_unlocked(data)
    return {"legacy_players": len(totals)}


def report(now: float | None = None) -> dict:
    """Everything the Visitors table needs: per-player rows and a by-country rollup.

    Legacy (pre-Steam-id) rows are folded into a real row when the names match, so a player
    who visited before identity tracking and has since returned shows one merged total.
    """
    now = float(now or time.time())
    with _lock:
        data = _load_unlocked()

    # name -> real steamid, for folding legacy rows in
    real_by_name = {}
    for steamid, row in data.items():
        if steamid.startswith(LEGACY_PREFIX):
            continue
        for name in (row.get("names") or []):
            real_by_name.setdefault(str(name).strip().lower(), steamid)
    absorbed: dict[str, dict] = {}
    for key in list(data):
        if not key.startswith(LEGACY_PREFIX):
            continue
        name = key[len(LEGACY_PREFIX):].strip().lower()
        target = real_by_name.get(name)
        if target:
            absorbed[target] = data.pop(key)

    rows = []
    for steamid, row in data.items():
        extra = absorbed.get(steamid)
        if extra:
            row = dict(row)
            row["seconds"] = int(row.get("seconds", 0)) + int(extra.get("seconds", 0))
            row["sessions"] = int(row.get("sessions", 0)) + int(extra.get("sessions", 0))
            row["first_seen"] = min(float(row.get("first_seen", now)), float(extra.get("first_seen", now)))
        seconds = int(row.get("seconds", 0))
        open_since = row.get("_open")
        online = open_since is not None
        if online:  # count the session in progress
            seconds += max(0, int(now - float(open_since)))
        code = str(row.get("country") or "")
        names = list(row.get("names") or [])
        legacy = bool(row.get("legacy"))
        rows.append({
            "steamid": "" if legacy else steamid,
            "name": names[0] if names else "(unknown)",
            "aliases": names[1:],
            "ip": str(row.get("ip") or ""),
            "country": code,
            "country_name": geoip.country_name(code) if code else "",
            "flag": geoip.flag(code),
            "sessions": int(row.get("sessions", 0)),
            "seconds": seconds,
            "first_seen": int(float(row.get("first_seen", 0))),
            "last_seen": int(float(row.get("last_seen", 0))),
            "online": online,
            "legacy": legacy,
            "profile": "" if legacy else _profile_url(steamid),
        })
    rows.sort(key=lambda r: (-r["seconds"], -r["last_seen"]))

    countries: dict[str, dict] = {}
    for r in rows:
        code = r["country"] or "??"
        bucket = countries.setdefault(code, {
            "country": r["country"], "country_name": r["country_name"] or "Unknown",
            "flag": r["flag"], "players": 0, "seconds": 0, "sessions": 0,
        })
        bucket["players"] += 1
        bucket["seconds"] += r["seconds"]
        bucket["sessions"] += r["sessions"]
    ranked = sorted(countries.values(), key=lambda c: (-c["players"], -c["seconds"]))

    return {
        "players": rows,
        "countries": ranked,
        "total_players": len(rows),
        "total_seconds": sum(r["seconds"] for r in rows),
        "total_sessions": sum(r["sessions"] for r in rows),
        "geoip": geoip.status(),
        "store": str(STORE),
    }


def _profile_url(steamid: str) -> str:
    """Steam community link. STEAM_0:Y:Z and [U:1:N] both map to a 64-bit id."""
    sid = str(steamid or "").strip()
    try:
        if sid.upper().startswith("STEAM_"):
            _, y, z = sid.split(":")
            return f"https://steamcommunity.com/profiles/{76561197960265728 + int(z) * 2 + int(y)}"
        if sid.startswith("[U:1:") and sid.endswith("]"):
            return f"https://steamcommunity.com/profiles/{76561197960265728 + int(sid[5:-1])}"
    except (ValueError, IndexError):
        pass
    return ""

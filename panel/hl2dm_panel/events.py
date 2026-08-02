"""Append-only event log and a crash circuit-breaker.

Two jobs, both about leaving the server unattended and finding out afterwards what
happened:

**The log.** One JSON object per line in ``data/events.log``: server starts, crashes,
player joins and leaves, map changes, and the breaker's own decisions. It is written by
the poller, so it survives panel restarts and is readable with ``tail``. Rotated by size
so it cannot fill the disk.

**The breaker.** An unattended server can get stuck in a crash loop: srcds dies, systemd
restarts it (it is launched with -norestart, so systemd owns the restart), the player
reconnects, it dies again. Nothing appears in the console and the server stays *technically*
up, so nothing draws attention to it.

So: if the game server crashes more than ``max_crashes`` times inside ``window_s``, the
breaker records why and surfaces a loud notice in the panel. It does not touch the bot
config — Botrix and hrcbot are stable here, so a crash loop points at something else (a bad
map, a broken plugin) that the operator should look at.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import config

MAX_LOG_BYTES = 4 << 20  # 4 MiB, then rotated to .1


class EventLog:
    """Append-only JSONL event log with size-based rotation."""

    def __init__(self, path: Path | None = None):
        self._lock = threading.Lock()
        self._path = path
        self._recent: deque = deque(maxlen=300)

    @property
    def path(self) -> Path:
        return self._path or (config.DATA_DIR / "events.log")

    def record(self, kind: str, **fields: Any) -> dict:
        event = {"ts": int(time.time()), "kind": kind, **fields}
        line = json.dumps(event, separators=(",", ":"), default=str)
        with self._lock:
            self._recent.append(event)
            try:
                path = self.path
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
                    os.replace(path, path.with_suffix(".log.1"))
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass  # never let logging take the poller down
        return event

    def tail(self, limit: int = 200, kinds: tuple[str, ...] | None = None) -> list[dict]:
        """Most recent events, newest first. Reads the file so it survives a restart."""
        out: list[dict] = []
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                # Files are small enough (rotated at 4 MiB) that reading is fine, and it
                # keeps the parsing honest rather than seeking to a guessed offset.
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            out = list(self._recent)
        if kinds:
            out = [e for e in out if e.get("kind") in kinds]
        return list(reversed(out))[:limit]

    def summary(self, since_hours: float = 24.0) -> dict:
        now = time.time()
        cutoff = now - since_hours * 3600
        events = [e for e in self.tail(limit=50000) if e.get("ts", 0) >= cutoff]
        # Older rows could name a bot as a joining player (the roster check used to fall back
        # to the bot-inclusive A2S list). Drop those so the stats describe actual humans.
        events = [e for e in events if not _is_bot_row(e)]
        joins = [e for e in events if e["kind"] == "player_join"]
        crashes = [e for e in events if e["kind"] == "server_crash"]
        names: dict[str, int] = {}
        for e in joins:
            name = str(e.get("name", "?"))
            names[name] = names.get(name, 0) + 1
        playtime, playtime_total = self._playtime(events, now)
        return {
            "hours": since_hours,
            "crashes": len(crashes),
            "starts": len([e for e in events if e["kind"] == "server_start"]),
            "joins": len(joins),
            "unique_players": len(names),
            "players": sorted(names.items(), key=lambda kv: -kv[1])[:25],
            "playtime": playtime,
            "playtime_total": playtime_total,
            "last_crash": crashes[0] if crashes else None,
            "map_changes": len([e for e in events if e["kind"] == "map_change"]),
        }

    @staticmethod
    def _playtime(events: list[dict], now: float) -> tuple[list[list], int]:
        """Total connected seconds per human player, from paired join/leave events.

        ``changelevel`` keeps players connected, so a map change does *not* end a session.
        A ``server_crash`` or ``server_start`` drops everyone at once and the matching leave
        events are never logged, so any session still open is closed at that moment. Sessions
        still open at the end of the window run up to ``now``. Returns ``([[name, secs], ...]
        sorted longest-first, top 25)`` and the grand total in seconds.
        """
        open_since: dict[str, float] = {}
        total: dict[str, float] = {}

        def close(name: str, ts: float) -> None:
            start = open_since.pop(name, None)
            if start is not None and ts > start:
                total[name] = total.get(name, 0.0) + (ts - start)

        for e in sorted(events, key=lambda e: e.get("ts", 0)):
            kind = e.get("kind")
            ts = float(e.get("ts", 0) or 0)
            if kind == "player_join":
                name = str(e.get("name", "?"))
                if name in open_since:  # a re-join with no logged leave — bank the prior span
                    close(name, ts)
                open_since[name] = ts
            elif kind == "player_leave":
                close(str(e.get("name", "?")), ts)
            elif kind in ("server_crash", "server_start"):
                for name in list(open_since):
                    close(name, ts)
        for name in list(open_since):  # still connected → count up to now
            close(name, now)

        ranked = sorted(total.items(), key=lambda kv: -kv[1])
        return [[name, int(secs)] for name, secs in ranked[:25]], int(sum(total.values()))


def _is_bot_row(event: dict) -> bool:
    """True for a player row that actually names a bot. Only join/leave rows can be wrong."""
    if event.get("kind") not in ("player_join", "player_leave"):
        return False
    from . import visitors  # local import: visitors imports config/geoip, not events

    return visitors.looks_like_bot(event.get("name"))


LOG = EventLog()


class CrashBreaker:
    """Detects a crash loop so the panel can surface it.

    Counts crashes in a sliding window and trips once. It only records and reports — it
    never changes the server config — so acting on a trip is a human decision.
    """

    def __init__(self, max_crashes: int = 3, window_s: float = 600.0):
        self.max_crashes = max_crashes
        self.window_s = window_s
        self._lock = threading.Lock()
        self._crashes: deque = deque(maxlen=50)
        self.tripped_at: float | None = None
        self.reason: str = ""

    def record_crash(self, restarts: int) -> None:
        with self._lock:
            self._crashes.append(time.time())

    def recent_crashes(self) -> int:
        cutoff = time.time() - self.window_s
        with self._lock:
            recent = [t for t in self._crashes if t >= cutoff]
            # Re-arm once the loop has fully subsided (the window emptied), so a *later*
            # crash loop trips and notifies again instead of staying latched forever.
            if not recent and self.tripped_at is not None:
                self.tripped_at = None
                self.reason = ""
            return len(recent)

    def should_trip(self) -> bool:
        # Latches via trip(): True only on the crash that crosses the threshold, so the
        # panel notifies once per loop rather than on every crash while it persists.
        return self.tripped_at is None and self.recent_crashes() >= self.max_crashes

    def trip(self, reason: str) -> dict:
        with self._lock:
            self.tripped_at = time.time()
            self.reason = reason
        return {"tripped_at": self.tripped_at, "reason": reason}

    def reset(self) -> None:
        """Manually clear the counter and un-latch (also happens automatically once the
        crash window goes quiet; see ``recent_crashes``)."""
        with self._lock:
            self._crashes.clear()
            self.tripped_at = None
            self.reason = ""

    def status(self) -> dict:
        return {
            "tripped": self.tripped_at is not None,
            "tripped_at": self.tripped_at,
            "reason": self.reason,
            "recent_crashes": self.recent_crashes(),
            "max_crashes": self.max_crashes,
            "window_minutes": round(self.window_s / 60),
        }


BREAKER = CrashBreaker()

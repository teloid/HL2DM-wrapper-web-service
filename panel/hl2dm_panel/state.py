"""Cached server state + a fan-out hub for Server-Sent Events.

Why a cache instead of querying per request: the server enforces
``sv_max_queries_sec 3`` per source IP (default, kept in the generated server.cfg).
A2S_INFO and A2S_PLAYER each cost a challenge round-trip, so a couple of browser tabs
polling directly would trip the limiter and the panel would show the server as down. So
exactly one background thread polls, everything else reads the snapshot.

SSE rather than WebSockets: the panel only ever needs server→browser push (console
lines, player list, progress). EventSource gives that with automatic reconnect and no
handshake, framing, masking or ping/pong code — all of which would have to be
hand-written against the stdlib. Commands travel the other way as ordinary POSTs.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any

from . import a2s, config, deck, events, fastdl, geoip, messages, rcon, roster, server_ctl, visitors

POLL_INTERVAL = 2.0
RULES_INTERVAL = 60.0
DECK_INTERVAL = 10.0


class Hub:
    """Broadcasts JSON events to every connected SSE client."""

    def __init__(self, max_backlog: int = 200):
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue] = set()
        self._max_backlog = max_backlog

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=self._max_backlog)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event: str, data: Any) -> None:
        payload = (event, data)
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(payload)
            except queue.Full:
                # A browser tab that stopped reading must not block the poller or grow
                # memory without bound: drop its oldest event and move on.
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except (queue.Empty, queue.Full):
                    pass

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._subscribers)


HUB = Hub()


class StateStore:
    """The single source of truth the API reads from."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot: dict = {
            "ts": 0,
            "unit": {"running": False, "active": "unknown"},
            "info": None,
            "players": [],
            "rules": {},
            "deck": {},
            "error": None,
        }
        self._rules_at = 0.0
        self._deck_at = 0.0
        self._rcon: rcon.RconPool | None = None
        self._rcon_init_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tasks: dict[str, dict] = {}
        self._known_players: set[str] = set()
        # Humans currently connected, keyed by Steam id (the stable identity — players
        # rename themselves mid-session). Populated only from `status`; see _track_players.
        self._known_humans: dict[str, dict] = {}
        self._a2s_names: set[str] = set()

    # ------------------------------------------------------------------- rcon

    def rcon_pool(self) -> rcon.RconPool:
        # Guarded: the poller thread and any number of HTTP request threads all call this,
        # and an unlocked check-then-assign would hand out two pools, each with its own
        # socket and lock — which defeats the serialisation the pool exists to provide.
        with self._rcon_init_lock:
            if self._rcon is None:
                cfg = config.load()
                self._rcon = rcon.RconPool(
                    server_ctl.detect_server_host(), cfg["game_port"], cfg["rcon_password"]
                )
            return self._rcon

    def refresh_rcon_credentials(self) -> None:
        cfg = config.load()
        if self._rcon is not None:
            self._rcon.update_credentials(
                server_ctl.detect_server_host(), cfg["game_port"], cfg["rcon_password"]
            )

    # ------------------------------------------------------------------ polling

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        # A panel restart loses the in-memory roster, so any session still marked open in the
        # visitor store would otherwise accrue time forever. Bank them before polling starts.
        try:
            visitors.close_all()
        except Exception:
            pass
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(POLL_INTERVAL):
            try:
                self._poll_once()
            except Exception as exc:  # a poller that dies takes the whole UI with it
                with self._lock:
                    self._snapshot["error"] = f"{type(exc).__name__}: {exc}"

    def _poll_once(self) -> None:
        cfg = config.load()
        unit = server_ctl.unit_state()
        info: dict | None = None
        players: list[dict] = []
        error = None

        if unit["running"]:
            # Not 127.0.0.1: srcds answers A2S only on the interface address it bound,
            # even though the UDP socket shows as 0.0.0.0. Loopback queries time out.
            query = a2s.A2S(server_ctl.detect_server_host(), cfg["game_port"], timeout=1.5)
            try:
                info = query.info()
                players = query.players()
            except a2s.A2SError as exc:
                # Normal for the first seconds after start, while the map loads.
                error = str(exc)

        now = time.time()
        rules = None
        if unit["running"] and now - self._rules_at > RULES_INTERVAL:
            try:
                rules = a2s.A2S(server_ctl.detect_server_host(), cfg["game_port"], timeout=2.0).rules()
                self._rules_at = now
            except a2s.A2SError:
                rules = None

        deck_status = None
        if now - self._deck_at > DECK_INTERVAL:
            try:
                deck_status = deck.deck_status()
                self._deck_at = now
            except Exception:
                deck_status = None

        self._track_lifecycle(unit)
        self._track_players(info, players)
        humans = (info or {}).get("humans", 0) if info else 0

        # Both remaining bot engines (Botrix, hrcbot) manage their own quota, so the poller
        # no longer drives a bot supervisor — it just observes.

        # Rotating chat. Posts at most once per configured interval and only with humans
        # present, so it never wakes an idle server just to talk to nobody.
        if unit["running"] and info is not None and humans > 0:
            try:
                posted = messages.POSTER.post(self.rcon_pool(), humans)
                if posted and posted.get("said"):
                    events.LOG.record("message_posted", text=posted["said"][0], humans=humans)
            except Exception:
                pass

        with self._lock:
            prev = dict(self._snapshot)
            self._snapshot.update(
                {
                    "ts": int(now),
                    "unit": unit,
                    "info": info,
                    "players": players,
                    "error": error,
                }
            )
            if rules is not None:
                self._snapshot["rules"] = rules
            if deck_status is not None:
                self._snapshot["deck"] = deck_status
            snapshot = dict(self._snapshot)

        # Only push when something a human would notice actually changed, so an idle
        # panel is quiet instead of emitting an event every two seconds.
        if _materially_different(prev, snapshot):
            HUB.publish("state", public_snapshot(snapshot))

    # ------------------------------------------------------- lifecycle / players

    def _track_lifecycle(self, unit: dict) -> None:
        """Log starts, crashes and map changes; trip the breaker on a crash loop.

        A crash is detected from systemd's NRestarts rather than from the log, because
        srcds is launched with -norestart: the engine dies, systemd counts it and restarts
        it, and nothing appears in the console at all.
        """
        prev = self._snapshot.get("unit", {})
        prev_restarts = prev.get("restarts")

        if prev_restarts is not None and unit.get("restarts", 0) > prev_restarts:
            events.BREAKER.record_crash(unit["restarts"])
            snap_info = self._snapshot.get("info") or {}
            events.LOG.record(
                "server_crash",
                restarts_total=unit["restarts"],
                map=snap_info.get("map"),
                humans=snap_info.get("humans"),
                bots=snap_info.get("bots"),
                recent_crashes=events.BREAKER.recent_crashes(),
            )
            # Everyone was dropped, and their leave events will never arrive: bank the open
            # sessions now so the visitor totals stay honest instead of running forever.
            for steamid in list(self._known_humans):
                events.LOG.record(
                    "player_leave", name=self._known_humans[steamid].get("name", ""),
                    steamid=steamid, reason="server_crash",
                )
            self._known_humans = {}
            self._known_players = set()
            visitors.close_all()
            if events.BREAKER.should_trip():
                # A crash loop is worth surfacing loudly, but the panel no longer force-
                # disables bots — Botrix/hrcbot are stable, and the operator decides. trip()
                # latches so this notifies once per loop, not on every crash within it.
                n = events.BREAKER.recent_crashes()
                events.BREAKER.trip(f"crashed {n} times within the crash window")
                events.LOG.record("breaker_tripped", recent_crashes=n)
                HUB.publish("notice", {"level": "error",
                            "text": f"server crashed {n} times recently — check the console"})

        if prev.get("pid") in (None, 0) and unit.get("pid"):
            events.LOG.record("server_start", pid=unit["pid"], restarts_total=unit.get("restarts", 0))

    def _track_players(self, info: dict | None, players: list[dict]) -> None:
        """Log human joins and leaves, and keep the visitor roll up to date.

        Humans are identified **only** from ``status`` over RCON, which is the sole place the
        engine flags fake clients (BOT uniqueid) and reveals a real player's Steam id and
        address. The A2S list is used purely to notice that *something* changed, never as a
        source of names: it cannot tell a bot from a human, so trusting it — even as a
        fallback when RCON is briefly unavailable, which is exactly what happens during a map
        change — is what previously logged bots as visiting players.
        """
        prev_info = self._snapshot.get("info") or {}
        if info and prev_info.get("map") and info.get("map") != prev_info.get("map"):
            events.LOG.record("map_change", **{"from": prev_info.get("map"), "to": info.get("map")})

        a2s_names = {p["name"] for p in players if str(p.get("name") or "").strip()}
        humans_now = int((info or {}).get("humans", 0) or 0)
        known = self._known_humans

        # Skip the RCON round-trip entirely on a bot-only server: `humans` is
        # players-minus-bots from A2S, so 0 with nobody tracked means there is no human to
        # find. Bots churn constantly (the quota adds and kicks them), and asking `status`
        # on every churn flooded the game console — and with it journald, which is what
        # destroyed the logs needed to diagnose a crash.
        if humans_now <= 0 and not known:
            self._a2s_names = a2s_names
            return
        # Once there is (or was) a human, re-read status when the picture may have changed.
        if a2s_names == getattr(self, "_a2s_names", set()) and humans_now == len(known):
            return
        self._a2s_names = a2s_names

        classified = roster.classify_players(self.rcon_pool())
        if not classified["ok"]:
            return  # RCON unavailable: leave the roster untouched rather than guess

        now = time.time()
        current = {
            row["steamid"]: row
            for row in classified["human_rows"]
            if str(row.get("steamid") or "").strip() and str(row.get("name") or "").strip()
        }
        for steamid, row in sorted(current.items()):
            if steamid in known:
                continue
            ip = row.get("ip") or ""
            where = geoip.describe(ip) if ip else {}
            events.LOG.record(
                "player_join", name=row["name"], steamid=steamid, map=(info or {}).get("map"),
                ip=ip, country=where.get("country", ""),
            )
            visitors.note_join(steamid, row["name"], ip, when=now)
        for steamid in sorted(set(known) - set(current)):
            events.LOG.record("player_leave", name=known[steamid].get("name", ""), steamid=steamid)
            visitors.note_leave(steamid, when=now)
        self._known_humans = current
        self._known_players = {row["name"] for row in current.values()}

    # ------------------------------------------------------------------ snapshot

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._snapshot)

    # ------------------------------------------------- long-running task tracking

    def run_task(self, key: str, label: str, fn, *args, **kwargs) -> dict:
        """Run ``fn`` on a worker thread, reporting progress over SSE.

        Used for nav generation and bz2 packing, which take seconds to minutes and must
        not hold an HTTP request open.
        """
        with self._lock:
            existing = self._tasks.get(key)
            if existing and existing["state"] == "running":
                return existing
            task = {"key": key, "label": label, "state": "running", "started": int(time.time())}
            self._tasks[key] = task

        def worker() -> None:
            result: dict = {}
            try:
                result = fn(*args, **kwargs) or {}
                state = "done"
                message = ""
            except Exception as exc:
                state = "error"
                message = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._tasks[key].update(
                    {"state": state, "message": message, "result": result, "finished": int(time.time())}
                )
                payload = dict(self._tasks[key])
            HUB.publish("task", payload)

        threading.Thread(target=worker, name=f"task:{key}", daemon=True).start()
        HUB.publish("task", dict(task))
        return task

    def tasks(self) -> list[dict]:
        with self._lock:
            return sorted(self._tasks.values(), key=lambda t: -t["started"])[:20]


def _materially_different(a: dict, b: dict) -> bool:
    def key(snap: dict) -> tuple:
        info = snap.get("info") or {}
        return (
            snap.get("unit", {}).get("active"),
            snap.get("unit", {}).get("pid"),
            info.get("map"),
            info.get("players"),
            info.get("bots"),
            info.get("name"),
            tuple(sorted((p["name"], p["score"]) for p in snap.get("players", []))),
            bool(snap.get("error")),
        )

    return key(a) != key(b)


def public_snapshot(snapshot: dict | None = None) -> dict:
    """The snapshot as the browser sees it, with derived fields the UI wants."""
    snap = snapshot or STORE.snapshot()
    cfg = config.load()
    info = snap.get("info") or {}
    return {
        "ts": snap.get("ts", 0),
        "unit": snap.get("unit", {}),
        "online": bool(info),
        "hostname": info.get("name") or cfg["hostname"],
        "map": info.get("map"),
        "players": snap.get("players", []),
        "player_count": info.get("players", 0),
        "max_players": info.get("max_players", cfg["maxplayers"]),
        "bots": info.get("bots", 0),
        "bot_status": snap.get("bots", {}),
        "humans": info.get("humans", 0),
        "vac": info.get("vac", 0),
        "sourcetv": {
            "enabled": bool(cfg["tv_enable"]),
            "port": info.get("spectator_port") or cfg["tv_port"],
            "name": info.get("spectator_name") or cfg["tv_name"],
        },
        "public": bool(cfg["public"]),
        "connect": {
            "game": f"{cfg['public_host']}:{cfg['game_port']}",
            "tv": f"{cfg['public_host']}:{cfg['tv_port']}",
        },
        "deck": snap.get("deck", {}),
        "fastdl": fastdl.STATS.snapshot(),
        "error": snap.get("error"),
        "tasks": STORE.tasks(),
        "subscribers": HUB.count,
    }


STORE = StateStore()


# ------------------------------------------------------------- console streaming


class ConsoleTail:
    """Follows the game server's journald output and republishes it as SSE.

    journald is used rather than a log file because it rotates itself, survives service
    restarts, and needs no extra plumbing — the unit runs srcds under ``script(1)``, so
    the pty's output lands in the journal already.
    """

    def __init__(self, hub: Hub):
        self._hub = hub
        self._proc = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._backlog: list[str] = []
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="console-tail", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._proc = server_ctl.journal_follow()
                assert self._proc.stdout is not None
                for line in self._proc.stdout:
                    if self._stop.is_set():
                        break
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    with self._lock:
                        self._backlog.append(line)
                        del self._backlog[:-500]
                    self._hub.publish("console", {"line": line})
            except Exception:
                pass
            finally:
                if self._proc is not None:
                    try:
                        self._proc.terminate()
                    except Exception:
                        pass
                    self._proc = None
            # journalctl -f exits if the journal is rotated out from under it; just
            # re-attach after a pause rather than losing the console for good.
            if self._stop.wait(3.0):
                break

    def backlog(self, lines: int = 200) -> list[str]:
        with self._lock:
            return self._backlog[-lines:]

    def stop(self) -> None:
        self._stop.set()


CONSOLE = ConsoleTail(HUB)


def sse_format(event: str, data: Any) -> bytes:
    body = json.dumps(data, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n".encode("utf-8")

"""The panel's HTTP API and static file server.

Security posture, which drives a lot of the detail below:

* This port is **not** meant to be port-forwarded. It binds every interface so the
  owner can reach it over LAN or the existing ZeroTier link, and the only thing
  deliberately exposed to the internet is the FastDL port. The UI says so out loud.
* Even so, it assumes it might be reachable: password login (scrypt), signed HttpOnly
  SameSite=Strict session cookies, per-IP login throttling, a required custom header on
  every mutating request, and no directory listings.
* There is no TLS. A real certificate needs port 80 or DNS control plus a renewal
  daemon, and a self-signed one trains you to click through warnings. Over LAN or
  ZeroTier the traffic is already on a trusted path; that trade-off is stated in the UI
  rather than hidden.
"""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import queue
import secrets
import threading
import time
import urllib.parse
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import (botrix, commands, config, deck, events, hrcbot, maps, messages, roster,
               server_ctl, state, visitors)
from .rcon import RconAuthError, RconError

STATIC_DIR = Path(__file__).parent / "static"
SESSION_TTL = 14 * 24 * 3600
COOKIE = "hl2dm_sid"
# Mutating requests must carry this header. Browsers will not add it cross-origin
# without a successful CORS preflight, which we never grant.
CSRF_HEADER = "X-Panel-Request"

MAX_JSON_BODY = 1 << 20
MAX_CHUNK_BODY = 32 << 20


class LoginThrottle:
    """Exponential-ish backoff per client IP, so the login form is not brute-forceable."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    def blocked_for(self, ip: str) -> float:
        now = time.time()
        with self._lock:
            attempts = [t for t in self._fails.get(ip, []) if now - t < 900]
            self._fails[ip] = attempts
        if len(attempts) < 5:
            return 0.0
        wait = min(300.0, 2.0 ** (len(attempts) - 4))
        elapsed = now - attempts[-1]
        return max(0.0, wait - elapsed)

    def record_failure(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(time.time())

    def clear(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


THROTTLE = LoginThrottle()


# ---------------------------------------------------------------------- sessions


def _sign(payload: bytes) -> str:
    secret = config.get("panel_secret").encode()
    mac = hmac.new(secret, payload, sha256).digest()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=") + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")


def _b64pad(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def make_session() -> str:
    payload = json.dumps({"iat": int(time.time()), "n": secrets.token_hex(8)}, separators=(",", ":")).encode()
    return _sign(payload)


def valid_session(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    body, _, mac = token.rpartition(".")
    try:
        payload = _b64pad(body)
        given = _b64pad(mac)
    except Exception:
        return False
    secret = config.get("panel_secret").encode()
    expected = hmac.new(secret, payload, sha256).digest()
    if not hmac.compare_digest(given, expected):
        return False
    try:
        data = json.loads(payload)
    except ValueError:
        return False
    return time.time() - float(data.get("iat", 0)) < SESSION_TTL


# ----------------------------------------------------------------------- handler


class PanelHandler(BaseHTTPRequestHandler):
    server_version = "hl2dm-panel/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ plumbing

    def log_message(self, fmt: str, *args) -> None:
        # journald already records the unit; per-request logging is noise.
        pass

    def _cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        out = {}
        for part in raw.split(";"):
            key, _, value = part.strip().partition("=")
            if key:
                out[key] = value
        return out

    def _authed(self) -> bool:
        return valid_session(self._cookies().get(COOKIE))

    def _needs_password(self) -> bool:
        return not config.get("panel_password_hash")

    def _json(self, obj, status: HTTPStatus = HTTPStatus.OK, extra_headers: dict | None = None) -> None:
        body = json.dumps(obj, separators=(",", ":"), default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        self._json({"ok": False, "error": message}, status)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON_BODY:
            raise ValueError("request body too large")
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _drain_body(self) -> None:
        """Consume an unread body so HTTP/1.1 keep-alive stays in sync."""
        length = int(self.headers.get("Content-Length") or 0)
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1 << 20, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    # -------------------------------------------------------------------- routes

    def do_GET(self) -> None:
        path, query = self._split()
        if path.startswith("/api/"):
            return self._api_get(path, query)
        return self._static(path)

    def do_POST(self) -> None:
        path, query = self._split()
        if not path.startswith("/api/"):
            self._drain_body()
            return self._fail("not found", HTTPStatus.NOT_FOUND)
        return self._api_post(path, query)

    def do_PUT(self) -> None:
        path, query = self._split()
        if path != "/api/maps/upload/chunk":
            self._drain_body()
            return self._fail("not found", HTTPStatus.NOT_FOUND)
        return self._upload_chunk(query)

    def do_DELETE(self) -> None:
        path, _ = self._split()
        if not self._guard_mutating():
            return
        if path.startswith("/api/maps/"):
            name = urllib.parse.unquote(path[len("/api/maps/") :])
            try:
                return self._json({"ok": True, **maps.delete_map(name)})
            except maps.MapError as exc:
                return self._fail(str(exc))
        return self._fail("not found", HTTPStatus.NOT_FOUND)

    def _split(self) -> tuple[str, dict]:
        parsed = urllib.parse.urlsplit(self.path)
        return parsed.path, urllib.parse.parse_qs(parsed.query)

    # ---------------------------------------------------------------- guards

    def _guard_authed(self) -> bool:
        if self._authed():
            return True
        self._fail("not authenticated", HTTPStatus.UNAUTHORIZED)
        return False

    def _guard_mutating(self) -> bool:
        """Auth + CSRF for anything that changes state."""
        if not self._authed():
            self._drain_body()
            self._fail("not authenticated", HTTPStatus.UNAUTHORIZED)
            return False
        if not self.headers.get(CSRF_HEADER):
            self._drain_body()
            self._fail(f"missing {CSRF_HEADER} header", HTTPStatus.FORBIDDEN)
            return False
        return True

    # ------------------------------------------------------------------ GET api

    def _api_get(self, path: str, query: dict) -> None:
        if path == "/api/session":
            return self._json(
                {
                    "ok": True,
                    "authed": self._authed(),
                    "needs_setup": self._needs_password(),
                    "hostname": config.get("hostname"),
                }
            )

        if not self._guard_authed():
            return

        if path == "/api/state":
            return self._json({"ok": True, **state.public_snapshot()})
        if path == "/api/config":
            return self._json({"ok": True, "config": _safe_config()})
        if path == "/api/maps":
            # The *effective* cycle, not the raw config: an empty config means "all
            # installed maps", and returning [] would make the UI claim the rotation is
            # empty while every map is in fact in it.
            return self._json(
                {
                    "ok": True,
                    "maps": maps.inventory(),
                    "mapcycle": server_ctl.effective_mapcycle(),
                    "mapcycle_is_default": not (config.get("mapcycle") or []),
                }
            )
        if path == "/api/console":
            lines = int((query.get("lines") or ["200"])[0])
            return self._json({"ok": True, "lines": state.CONSOLE.backlog(min(500, max(1, lines)))})
        # "state" is always included: every consumer wants to know whether the server is
        # up, and leaving it out of one stream makes that view silently go stale.
        if path == "/api/console/stream":
            return self._sse(events=("state", "console"))
        if path == "/api/events":
            return self._sse(events=("state", "task", "console", "nav-progress"))
        if path == "/api/deck":
            return self._json({"ok": True, "deck": deck.deck_status(), "inhibited": server_ctl.sleep_inhibited()})
        if path == "/api/maps/upload/offset":
            name = (query.get("name") or [""])[0]
            try:
                return self._json({"ok": True, "offset": maps.upload_offset(name)})
            except maps.MapError as exc:
                return self._fail(str(exc))
        if path == "/api/commands":
            return self._json({"ok": True, **commands.payload()})
        if path == "/api/bots":
            return self._json({"ok": True, **_bots_payload()})
        if path == "/api/messages":
            return self._json(
                {
                    "ok": True,
                    "status": messages.POSTER.status(),
                    "messages": messages.POSTER.messages(),
                    "defaults": messages.DEFAULT_MESSAGES,
                }
            )
        if path == "/api/diag":
            return self._json({"ok": True, **_diagnostics()})
        if path == "/api/visitors":
            # Every human who has ever played here, with the country their address resolves
            # to offline. Bots can never appear: rows only come from `status`, which flags
            # fake clients as BOT.
            return self._json({"ok": True, **visitors.report()})
        if path == "/api/history":
            # The overnight record: who joined, when it crashed, what the breaker did.
            try:
                limit = min(1000, max(1, int((query.get("limit") or ["200"])[0])))
                hours = min(720.0, max(0.5, float((query.get("hours") or ["24"])[0])))
            except ValueError:
                return self._fail("bad limit/hours")
            kinds = tuple(k for k in (query.get("kind") or []) if k)
            return self._json(
                {
                    "ok": True,
                    "summary": events.LOG.summary(hours),
                    "events": events.LOG.tail(limit, kinds or None),
                    "breaker": events.BREAKER.status(),
                    "log_path": str(events.LOG.path),
                }
            )
        return self._fail("not found", HTTPStatus.NOT_FOUND)

    # ----------------------------------------------------------------- POST api

    def _api_post(self, path: str, query: dict) -> None:
        # --- unauthenticated endpoints -------------------------------------
        if path == "/api/login":
            return self._login()
        if path == "/api/setup":
            return self._setup()
        if path == "/api/logout":
            self._drain_body()
            return self._json(
                {"ok": True},
                extra_headers={"Set-Cookie": f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"},
            )

        if not self._guard_mutating():
            return

        try:
            body = self._read_json()
        except ValueError as exc:
            return self._fail(str(exc))

        # --- server lifecycle ----------------------------------------------
        lifecycle = {
            "/api/server/start": server_ctl.start,
            "/api/server/stop": server_ctl.stop,
            "/api/server/restart": server_ctl.restart,
            "/api/server/toggle": server_ctl.toggle,
        }
        if path in lifecycle:
            try:
                return self._json({"ok": True, "unit": lifecycle[path]()})
            except server_ctl.UnitError as exc:
                # Surface the failure instead of reporting a cheerful success.
                return self._fail(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)
        if path == "/api/server/enable":
            try:
                return self._json({"ok": True, "unit": server_ctl.enable(on=bool(body.get("enabled", True)))})
            except server_ctl.UnitError as exc:
                return self._fail(str(exc), HTTPStatus.INTERNAL_SERVER_ERROR)

        # --- rcon -----------------------------------------------------------
        if path == "/api/rcon":
            command = str(body.get("cmd", "")).strip()
            if not command:
                return self._fail("empty command")
            try:
                output = state.STORE.rcon_pool().command(command)
            except RconAuthError as exc:
                return self._fail(f"RCON auth failed: {exc}", HTTPStatus.FORBIDDEN)
            except RconError as exc:
                return self._fail(f"RCON: {exc}", HTTPStatus.SERVICE_UNAVAILABLE)
            return self._json({"ok": True, "output": output})

        # --- config ---------------------------------------------------------
        if path == "/api/config":
            updates = dict(body.get("config") or {})
            password = updates.pop("panel_password", None)
            # SECRET_KEYS are stripped from reads, but they also must never be *writable*
            # over the API: setting panel_secret would forge-enable every existing session
            # cookie, and setting panel_password_hash directly would bypass the password
            # policy entirely. Use the panel_password field for that.
            forbidden = SECRET_KEYS & set(updates)
            if forbidden:
                return self._fail(f"these settings cannot be set through the API: {sorted(forbidden)}")
            # Engine mode and bot engine must agree: Botrix only runs 64-bit, and the other
            # three bot engines are 32-bit plugins. Couple them so the picker cannot leave
            # an impossible combination (e.g. Botrix on the 32-bit engine, which won't load).
            if "bot_engine" in updates and "engine_mode" not in updates:
                updates["engine_mode"] = "64" if updates["bot_engine"] == "botrix" else "32"
            before = dict(config.load())
            try:
                if password:
                    config.set_panel_password(str(password))
                if updates:
                    config.save(updates)
            except (KeyError, ValueError) as exc:
                return self._fail(str(exc))
            after = config.load()
            changed_keys = [key for key in updates if before.get(key) != after.get(key)]
            needs_restart = sorted(key for key in changed_keys if key in RESTART_ONLY)
            needs_panel_restart = sorted(key for key in changed_keys if key in PANEL_RESTART_ONLY)
            state.STORE.refresh_rcon_credentials()
            # Regenerate the files srcds reads so a restart picks the changes up, and
            # apply what can be applied live.
            server_ctl.render_server_cfg()
            server_ctl.write_launch_args()
            # "Inhibit Deck sleep while hosting" was stored but never acted on, so turning it
            # off left the inhibitor running. Apply it now — but only while the server is up,
            # since with it down the inhibitor should not be held at all.
            if "inhibit_sleep" in changed_keys:
                server_ctl.set_sleep_inhibit(
                    bool(after.get("inhibit_sleep")) and state.STORE.snapshot()["unit"].get("running", False)
                )
            applied = _apply_live(body.get("apply_live", True))
            return self._json(
                {
                    "ok": True,
                    "config": _safe_config(),
                    "applied_live": applied,
                    "needs_restart": needs_restart,
                    "needs_panel_restart": needs_panel_restart,
                }
            )

        # --- maps ------------------------------------------------------------
        if path == "/api/maps/upload/begin":
            try:
                return self._json(
                    {
                        "ok": True,
                        **maps.upload_begin(
                            str(body.get("name", "")),
                            int(body.get("size", 0)),
                            bool(body.get("overwrite", False)),
                            bool(body.get("resume", True)),
                        ),
                    }
                )
            except maps.MapError as exc:
                return self._fail(str(exc))
        if path == "/api/maps/upload/finish":
            try:
                result = maps.upload_finish(
                    str(body.get("name", "")),
                    int(body["size"]) if body.get("size") is not None else None,
                )
            except maps.MapError as exc:
                return self._fail(str(exc))
            if body.get("add_to_cycle"):
                _add_to_cycle(result["name"])
            return self._json({"ok": True, **result})
        if path == "/api/maps/upload/abort":
            try:
                return self._json({"ok": True, **maps.upload_abort(str(body.get("name", "")))})
            except maps.MapError as exc:
                return self._fail(str(exc))

        if path == "/api/maps/changelevel":
            try:
                name = maps.validate_name(str(body.get("name", "")))
            except maps.MapError as exc:
                return self._fail(str(exc))
            if not maps.bsp_path(name).exists():
                return self._fail(f"{name} is not installed")
            try:
                output = state.STORE.rcon_pool().command(f"changelevel {name}")
            except RconError as exc:
                return self._fail(f"RCON: {exc}", HTTPStatus.SERVICE_UNAVAILABLE)
            return self._json({"ok": True, "output": output, "map": name})

        if path == "/api/maps/compress":
            name = body.get("name")
            if name:
                maps.queue_bz2(str(name))
                return self._json({"ok": True, "queued": [str(name)]})
            return self._json({"ok": True, "queued": maps.compress_all_missing()})

        if path == "/api/mapcycle":
            requested = body.get("maps") or []
            installed = {entry["name"] for entry in maps.inventory()}
            cycle = [m for m in (str(x) for x in requested) if m in installed]
            if not cycle:
                return self._fail("mapcycle must contain at least one installed map")
            config.save({"mapcycle": cycle})
            server_ctl.render_mapcycle()
            return self._json({"ok": True, "mapcycle": cycle})

        # --- bots -------------------------------------------------------------
        if path == "/api/bots/hrcbot":
            # hrcbot is a Valve server plugin: the engine only loads those at boot ("cannot
            # load a plugin while running a map"), so turning it on is a restart, while its
            # cvars apply immediately.
            info = hrcbot.installed()
            if not info["installed"]:
                return self._fail(
                    "hrcbot is not installed. Run scripts/install-hrcbot.sh on the Deck.",
                    HTTPStatus.CONFLICT,
                )
            updates = {
                key: body[key]
                for key in ("hrcbot_preferred_count", "hrcbot_handicap", "hrcbot_freeze_if_empty")
                if key in body
            }
            if updates:
                try:
                    config.save(updates)
                except (KeyError, ValueError) as exc:
                    return self._fail(str(exc))
            cfg = config.load()
            needs_restart = []
            if "autoload" in body:
                try:
                    result = hrcbot.set_autoload(bool(body["autoload"]))
                except RuntimeError as exc:
                    return self._fail(str(exc))
                needs_restart.append("hrcbot autoload")
                events.LOG.record("hrcbot_autoload", **result)
            applied = hrcbot.apply_live(
                state.STORE.rcon_pool(),
                {
                    "preferred_count": cfg["hrcbot_preferred_count"],
                    "handicap": cfg["hrcbot_handicap"],
                    "freeze_if_empty": 1 if cfg["hrcbot_freeze_if_empty"] else 0,
                },
            )
            return self._json(
                {"ok": True, "applied_live": applied, "needs_restart": needs_restart, **_bots_payload()}
            )

        if path == "/api/bots/hrcbot/add":
            return self._json({"ok": True, **hrcbot.add_bot(state.STORE.rcon_pool(), int(body.get("count", 1))), **_bots_payload()})

        if path == "/api/bots/hrcbot/drain":
            return self._json({"ok": True, **hrcbot.kick_bots(state.STORE.rcon_pool()), **_bots_payload()})

        # --- botrix (64-bit engine) ------------------------------------------
        if path == "/api/bots/botrix":
            info = botrix.installed()
            if not info["installed"]:
                return self._fail(
                    "Botrix is not installed. Run scripts/install-botrix.sh on the Deck.",
                    HTTPStatus.CONFLICT,
                )
            updates = {}
            for key in ("botrix_quota", "botrix_intel_min", "botrix_intel_max",
                        "botrix_team", "botrix_analyze_map_change"):
                if key in body:
                    updates[key] = body[key]
            # Selecting Botrix implies the 64-bit engine; set both so the two never disagree.
            switching = body.get("select_engine") is True
            if switching:
                updates["bot_engine"] = "botrix"
                updates["engine_mode"] = "64"
            if updates:
                try:
                    config.save(updates)
                except (KeyError, ValueError) as exc:
                    return self._fail(str(exc))
            server_ctl.render_server_cfg()
            server_ctl.write_launch_args()  # re-parks/loads plugin VDFs for the mode
            # If Botrix is the live engine now, push settings without a restart.
            applied = []
            snap = state.STORE.snapshot()
            if snap["unit"].get("running") and config.get("engine_mode") == "64" \
                    and config.get("bot_engine") == "botrix":
                applied = botrix.apply_live(state.STORE.rcon_pool())
            needs_restart = ["engine switch to 64-bit + Botrix"] if switching else []
            return self._json({"ok": True, "applied_live": applied,
                               "needs_restart": needs_restart, **_bots_payload()})

        if path == "/api/bots/botrix/add":
            try:
                r = botrix.add_bot(
                    state.STORE.rcon_pool(),
                    level=str(body.get("level", "random")),
                    team=str(body.get("team", "")),
                    name=str(body.get("name", "")),
                    count=int(body.get("count", 1)),
                )
            except (ValueError, TypeError) as exc:
                return self._fail(str(exc))
            return self._json({"ok": True, **r, **_bots_payload()})

        if path == "/api/bots/botrix/kick":
            r = botrix.kick(state.STORE.rcon_pool(), str(body.get("name", "")), int(body.get("count", 1)))
            return self._json({"ok": True, **r, **_bots_payload()})

        if path == "/api/bots/botrix/drain":
            return self._json({"ok": True, **botrix.drain(state.STORE.rcon_pool()), **_bots_payload()})

        if path == "/api/bots/botrix/analyze":
            return self._json({"ok": True, **botrix.analyze_now(state.STORE.rcon_pool())})

        # --- messages ---------------------------------------------------------
        if path == "/api/messages":
            updates = {
                key: body[key]
                for key in (
                    "messages_enabled",
                    "message_interval_min",
                    "message_languages",
                    "message_order",
                    "messages",
                    "motd",
                )
                if key in body
            }
            if updates:
                try:
                    config.save(updates)
                except (KeyError, ValueError) as exc:
                    return self._fail(str(exc))
            messages.render_motd()
            return self._json(
                {"ok": True, "status": messages.POSTER.status(), "messages": messages.POSTER.messages()}
            )

        if path == "/api/messages/say":
            text = body.get("text")
            try:
                result = messages.POSTER.post_now(state.STORE.rcon_pool(), str(text) if text else None)
            except RconError as exc:
                return self._fail(f"RCON: {exc}", HTTPStatus.SERVICE_UNAVAILABLE)
            return self._json({"ok": True, **result})

        # --- deck -------------------------------------------------------------
        if path == "/api/deck/brightness":
            try:
                return self._json({"ok": True, "brightness": deck.set_brightness(float(body.get("percent", 50)))})
            except (RuntimeError, ValueError) as exc:
                return self._fail(str(exc))
        if path == "/api/deck/display":
            on = bool(body.get("on", True))
            return self._json({"ok": True, "display": deck.display_on() if on else deck.display_off()})
        if path == "/api/deck/inhibit":
            return self._json({"ok": True, "inhibited": server_ctl.set_sleep_inhibit(bool(body.get("on", True)))})

        return self._fail("not found", HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------- auth

    def _login(self) -> None:
        ip = self.client_address[0]
        wait = THROTTLE.blocked_for(ip)
        if wait > 0:
            self._drain_body()
            return self._fail(f"too many attempts, retry in {int(wait) + 1}s", HTTPStatus.TOO_MANY_REQUESTS)
        try:
            body = self._read_json()
        except ValueError as exc:
            return self._fail(str(exc))
        stored = config.get("panel_password_hash")
        if not stored:
            return self._fail("panel has no password yet; run setup", HTTPStatus.CONFLICT)
        if not config.verify_password(str(body.get("password", "")), stored):
            THROTTLE.record_failure(ip)
            # Constant-ish delay to blunt timing and rate of guessing.
            time.sleep(0.5)
            return self._fail("wrong password", HTTPStatus.UNAUTHORIZED)
        THROTTLE.clear(ip)
        cookie = f"{COOKIE}={make_session()}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        return self._json({"ok": True}, extra_headers={"Set-Cookie": cookie})

    def _setup(self) -> None:
        if not self._needs_password():
            self._drain_body()
            return self._fail("already configured", HTTPStatus.CONFLICT)
        try:
            body = self._read_json()
        except ValueError as exc:
            return self._fail(str(exc))
        try:
            config.set_panel_password(str(body.get("password", "")))
        except ValueError as exc:
            return self._fail(str(exc))
        cookie = f"{COOKIE}={make_session()}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict"
        return self._json({"ok": True}, extra_headers={"Set-Cookie": cookie})

    # ----------------------------------------------------------------- uploads

    def _upload_chunk(self, query: dict) -> None:
        if not self._guard_mutating():
            return
        name = (query.get("name") or [""])[0]
        try:
            offset = int((query.get("offset") or ["0"])[0])
        except ValueError:
            self._drain_body()
            return self._fail("bad offset")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return self._fail("empty chunk")
        if length > MAX_CHUNK_BODY:
            self._drain_body()
            return self._fail("chunk too large")
        try:
            result = maps.upload_chunk(name, offset, self.rfile, length)
        except maps.MapError as exc:
            self._drain_body()
            return self._fail(str(exc), HTTPStatus.CONFLICT)
        return self._json({"ok": True, **result})

    # --------------------------------------------------------------------- SSE

    def _sse(self, events: tuple[str, ...]) -> None:
        q = state.HUB.subscribe()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        # No Content-Length is possible on an open-ended stream, so the response is
        # delimited by connection close. EventSource reconnects on its own.
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(state.sse_format("state", state.public_snapshot()))
            # Deliberately no console backlog here. EventSource reconnects by itself, and
            # replaying the buffer on each reconnect appended the same ~120 lines again
            # every time. The client fetches history once from /api/console instead.
            self.wfile.flush()
            last_ping = time.time()
            while True:
                try:
                    event, data = q.get(timeout=1.0)
                except queue.Empty:
                    event = None
                if event is not None and event in events:
                    self.wfile.write(state.sse_format(event, data))
                    self.wfile.flush()
                if time.time() - last_ping > 15:
                    # Comment frame: keeps proxies and phone radios from timing out.
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            state.HUB.unsubscribe(q)

    # ------------------------------------------------------------------ static

    def _static(self, path: str) -> None:
        if path in ("/", ""):
            path = "/index.html"
        rel = path.lstrip("/")
        if ".." in rel.split("/"):
            return self._plain(HTTPStatus.NOT_FOUND, b"not found")
        target = (STATIC_DIR / rel).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            return self._plain(HTTPStatus.NOT_FOUND, b"not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _plain(self, status: HTTPStatus, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ----------------------------------------------------------------------- helpers

SECRET_KEYS = {"panel_password_hash", "panel_secret"}


def _safe_config() -> dict:
    """Config for the browser. The panel password hash and cookie key never leave."""
    cfg = dict(config.load())
    for key in SECRET_KEYS:
        cfg.pop(key, None)
    cfg["has_panel_password"] = bool(config.get("panel_password_hash"))
    return cfg


def _add_to_cycle(name: str) -> list[str]:
    cycle = list(config.get("mapcycle") or [])
    if not cycle:
        cycle = sorted(entry["name"] for entry in maps.inventory())
    elif name not in cycle:
        cycle.append(name)
    config.save({"mapcycle": cycle})
    server_ctl.render_mapcycle()
    return cycle


def _bots_payload() -> dict:
    """Unified bot state for the UI: which engine is in charge, and its details."""
    snapshot = state.STORE.snapshot()
    info = snapshot.get("info") or {}
    humans = info.get("humans", 0)
    cfg = config.load()
    engine = str(cfg.get("bot_engine", "botrix"))
    pool = state.STORE.rcon_pool() if snapshot.get("unit", {}).get("running") else None
    return {
        "engine": engine,
        "live_bots": info.get("bots"),
        "humans": humans,
        "hrcbot": hrcbot.status(pool),
        "botrix": botrix.status(pool),
        "engine_mode": cfg.get("engine_mode", "64"),
        "config": {
            key: cfg[key]
            for key in (
                "bot_engine",
                "engine_mode",
                "botrix_quota",
                "botrix_intel_min",
                "botrix_intel_max",
                "botrix_team",
                "botrix_analyze_map_change",
                "hrcbot_preferred_count",
                "hrcbot_handicap",
                "hrcbot_freeze_if_empty",
            )
        },
    }


# Settings that only take effect when srcds is restarted, either because the engine reads
# them from the command line (ports, maxplayers, tv_enable — tv_enable set after the map
# loads silently does nothing) or because changing them live is unsafe (mp_teamplay
# segfaults the server when bots are connected).
RESTART_ONLY = {
    "game_port",
    "tv_port",
    "maxplayers",
    "public",
    "tv_enable",
    "mp_teamplay",
    "gslt",
    "sv_region",
    # VAC has no cvar — it is implied by the -insecure launch flag, so it can only change
    # by restarting srcds with new launch arguments.
    "vac_secure",
    # Switching the engine binary (and which plugin/bot stack loads) is inherently a
    # restart — the plugins load at engine init, not mid-map.
    "engine_mode",
    "bot_engine",
}

# These change the PANEL's own listeners, not the game server's. Both HTTP servers are
# created once in __main__.serve, so telling the operator to "restart the server" would
# send them to the wrong button and the setting would appear not to work.
PANEL_RESTART_ONLY = {
    "panel_port",
    "panel_bind",
    "fastdl_port",
    "fastdl_bind",
    "fastdl_enabled",
}

# Cvars the panel can push to a running server without a restart. Anything not here
# (ports, maxplayers, tv_enable) genuinely needs the process restarted.
LIVE_CVARS = {
    "hostname": "hostname",
    "sv_contact": "sv_contact",
    "sv_password": "sv_password",
    "mp_timelimit": "mp_timelimit",
    "mp_fraglimit": "mp_fraglimit",
    "sv_gravity": "sv_gravity",
    "mp_falldamage": "mp_falldamage",
    "mp_weaponstay": "mp_weaponstay",
    "mp_flashlight": "mp_flashlight",
    "mp_footsteps": "mp_footsteps",
    "mp_friendlyfire": "mp_friendlyfire",
    "mp_forcerespawn": "mp_forcerespawn",
    "sv_hl2mp_weapon_respawn_time": "sv_hl2mp_weapon_respawn_time",
    "sv_hl2mp_item_respawn_time": "sv_hl2mp_item_respawn_time",
    "sv_alltalk": "sv_alltalk",
    "net_maxfilesize": "net_maxfilesize",
}


def _apply_live(enabled: bool) -> list[str]:
    if not enabled or not state.STORE.snapshot()["unit"].get("running"):
        return []
    cfg = config.load()
    applied = []
    pool = state.STORE.rcon_pool()
    for key, cvar in LIVE_CVARS.items():
        value = cfg[key]
        try:
            pool.command(f'{cvar} "{value}"' if isinstance(value, str) else f"{cvar} {value}")
            applied.append(cvar)
        except RconError:
            break
    try:
        url = f"http://{cfg['public_host']}:{cfg['fastdl_port']}/hl2mp" if cfg["fastdl_enabled"] and cfg["public_host"] else ""
        pool.command(f'sv_downloadurl "{url}"')
        applied.append("sv_downloadurl")
    except RconError:
        pass
    return applied


def _diagnostics() -> dict:
    """Self-check surfaced in the UI, so misconfiguration is visible not mysterious."""
    cfg = config.load()
    checks = []

    def check(name: str, ok: bool, detail: str = "", hint: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "hint": hint})

    unit = server_ctl.unit_state()
    check("Game server unit", unit["running"], f"{unit['active']}/{unit['sub']}", "Start it from the dashboard.")
    # srcds_run is launched with -norestart so systemd owns restarts and this number is
    # real. A climbing count is the signal of a crash loop.
    check(
        "Crash-free",
        unit["restarts"] == 0,
        f"{unit['restarts']} restart(s) since the unit was started",
        "Check the console for the cause.",
    )
    check(
        "Autostart on boot",
        unit["enabled"] == "enabled",
        unit["enabled"],
        "Enable it so the server survives a reboot.",
    )
    # The inhibitor is only supposed to be held while hosting, so a stopped server having no
    # idle lock is correct, not a fault — flagging it there would train the operator to ignore
    # this list. It is also worth saying when a lock is held with nothing running.
    inhibited = server_ctl.sleep_inhibited()
    if unit["running"]:
        check(
            "Sleep inhibit", inhibited or not cfg.get("inhibit_sleep"),
            "held" if inhibited else "off by choice" if not cfg.get("inhibit_sleep") else "not held",
            "Without it the Deck may suspend and drop players.",
        )
    else:
        check(
            "Sleep inhibit", not inhibited,
            "released (server stopped)" if not inhibited else "still held with the server stopped",
            "A leftover idle lock stops the Deck blanking, locking or suspending.",
        )
    inv = maps.inventory()
    check("Maps installed", bool(inv), f"{len(inv)} maps")
    engine = cfg.get("bot_engine", "botrix")
    if engine == "botrix":
        bx = botrix.installed()
        check("Botrix installed", bx["installed"], f"{bx['waypoint_count']} waypoint graphs",
              "Run scripts/install-botrix.sh on the server.")
        check("Engine mode", cfg.get("engine_mode") == "64", cfg.get("engine_mode", "?") + "-bit",
              "Botrix needs the 64-bit engine — restart after selecting it.")
    elif engine == "hrcbot":
        hr = hrcbot.installed()
        check("hrcbot installed", hr["installed"], "", "Run scripts/install-hrcbot.sh on the server.")
    check(
        "FastDL bz2 packs",
        all(entry["has_bz2"] and not entry["bz2_stale"] for entry in inv) if inv else True,
        "",
        "Maps > Rebuild download packs.",
    )
    if cfg["public"]:
        check(
            "GSLT token",
            bool(cfg["gslt"]),
            "set" if cfg["gslt"] else "missing",
            "Without a token the server runs unlisted. Create one at "
            "https://steamcommunity.com/dev/managegameservers (App ID 320).",
        )
    # Informational, not a failure: running LAN-only is a legitimate choice, and flagging
    # it red would train the operator to ignore the check list.
    check(
        "Visibility",
        True,
        "public (sv_lan 0)" if cfg["public"] else "LAN / ZeroTier only (sv_lan 1)",
    )
    check("Backlight control", deck.brightness().get("writable", False), "", "Permissions on the backlight changed.")
    return {"checks": checks, "server_dir": str(config.SERVER_DIR), "panel_dir": str(config.PANEL_DIR)}


# ------------------------------------------------------------------------- serve


def serve_forever(bind: str, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((bind, port), PanelHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="panel-http", daemon=True).start()
    return httpd

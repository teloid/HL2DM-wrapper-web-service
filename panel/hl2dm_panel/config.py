"""Panel configuration: one JSON file, atomic writes, typed accessors.

Everything the panel and the generated server.cfg need lives here, so the web UI can
change settings without anyone hand-editing files on the Deck. Secrets (the panel
login password) are stored as an scrypt hash; the RCON password and the GSLT token
have to be stored in the clear because srcds needs them verbatim — the file is
chmod 600 for that reason.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any

# Where things live on the Deck. Overridable for local testing.
HOME = Path(os.environ.get("HL2DM_HOME", Path.home()))
SERVER_DIR = Path(os.environ.get("HL2DM_SERVER_DIR", HOME / "hl2dm-server"))
PANEL_DIR = Path(os.environ.get("HL2DM_PANEL_DIR", HOME / "hl2dm-panel"))

GAME_DIR = SERVER_DIR / "hl2mp"
CFG_DIR = GAME_DIR / "cfg"
MAPS_DIR = GAME_DIR / "maps"
ADDONS_DIR = GAME_DIR / "addons"
DATA_DIR = PANEL_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "panel.db"

DEFAULTS: dict[str, Any] = {
    # --- identity -----------------------------------------------------------
    # Set these in the panel (Settings). public_host must be your server's public DNS
    # name or IP for the connect strings and FastDL URL to be correct.
    "hostname": "HL2DM Server",
    "public_host": "",
    "sv_contact": "",
    "motd": "Welcome. Custom maps download automatically.",
    # --- messages ------------------------------------------------------------
    # Rotating chat lines, posted only while at least one human is connected.
    "messages_enabled": True,
    "message_interval_min": 12,
    "message_languages": "both",  # both | en | ru
    "message_order": "sequential",  # sequential | random
    "messages": [],  # empty => messages.DEFAULT_MESSAGES (bilingual EN/RU)
    # --- networking ---------------------------------------------------------
    "game_port": 27015,
    "tv_port": 27020,
    "fastdl_port": 27080,
    "panel_port": 27100,
    "panel_bind": "0.0.0.0",  # LAN + ZeroTier; do NOT port-forward this
    "fastdl_bind": "0.0.0.0",  # must be reachable from the internet
    # --- gameplay -----------------------------------------------------------
    "maxplayers": 16,
    "public": False,  # False => sv_lan 1 (hidden, VAC off); True => sv_lan 0
    "gslt": "",  # Game Server Login Token, required for a listed public server
    "sv_region": 3,  # 3 = Europe
    # VAC. There is no cvar for this: secure mode follows sv_lan, and the only way to run a
    # public server with VAC off is the -insecure command-line flag. Off is a legitimate
    # choice for a private-ish server with custom content; it just means no VAC bans.
    "vac_secure": True,
    "sv_password": "",
    "mp_timelimit": 20,
    "mp_fraglimit": 0,
    # Team deathmatch (Rebels vs Combine) rather than free-for-all. A taste setting: Botrix
    # bots play fine either way (set botrix_team to assign them, or leave them unassigned).
    # Set to 0 for a free-for-all server.
    "mp_teamplay": 1,
    "sv_gravity": 600,
    "mp_falldamage": 0,
    "mp_weaponstay": 0,
    "mp_flashlight": 1,
    "mp_footsteps": 1,
    "mp_friendlyfire": 0,
    "mp_forcerespawn": 1,
    "sv_hl2mp_weapon_respawn_time": 20,
    "sv_hl2mp_item_respawn_time": 30,
    "sv_alltalk": 1,
    "extra_cvars": "",  # free-text block appended to server.cfg
    # --- secrets ------------------------------------------------------------
    "rcon_password": "",  # generated on first run
    "panel_password_hash": "",  # scrypt; empty => first-run setup screen
    "panel_secret": "",  # HMAC key for session cookies
    # --- sourcetv -----------------------------------------------------------
    "tv_enable": True,
    "tv_name": "HL2DM-TV",
    "tv_title": "HL2DM SourceTV",
    "tv_delay": 0,
    "tv_maxclients": 6,
    "tv_password": "",
    "tv_autorecord": False,
    # --- bots ---------------------------------------------------------------
    # Which bot system is in charge:
    #   "botrix" Botrix via the 64-bit engine — HL2DM-specific, per-bot AI levels,
    #            auto-waypoints custom maps. Forces engine_mode "64". (Default.)
    #   "hrcbot" Hurricane Bot — a 2013 Valve server plugin, 32-bit, that needs no per-map
    #            authoring: it derives its own navigation at runtime, so it works on any map.
    #   "off"    no bots at all
    "bot_engine": "botrix",
    # Which engine binary to run. "32" = the stock srcds_linux (hrcbot works here). "64" =
    # the ctypes launcher (panel/bin/srcds-run-64), required for Botrix. 32-bit plugins do
    # not load in 64-bit and vice versa, so the panel couples this to bot_engine.
    "engine_mode": "64",
    # Botrix (engine_mode "64"). AI levels: fool stupied normal smart pro (+ random).
    "botrix_quota": 6,  # target total players (bots + humans); 0 disables
    "botrix_intel_min": "normal",
    "botrix_intel_max": "pro",
    "botrix_team": "unassigned",  # unassigned combines rebels
    "botrix_analyze_map_change": 2000,  # max waypoints to auto-analyze on an unwaypointed map; 0 = off
    # hrcbot (engine_mode "32"). Its own cvars, applied live; enabling the plugin needs a restart.
    "hrcbot_preferred_count": 4,
    "hrcbot_handicap": 5,  # 0..10-ish; higher is easier on the humans
    "hrcbot_freeze_if_empty": True,  # stop simulating bots when nobody is watching
    # --- maps / fastdl ------------------------------------------------------
    "mapcycle": [],  # empty => auto-generate from installed maps
    "fastdl_enabled": True,
    "auto_bz2": True,  # keep a .bsp.bz2 next to each map for faster client downloads
    "net_maxfilesize": 64,  # MB; raises the legacy in-game transfer cap
    # --- deck ---------------------------------------------------------------
    "inhibit_sleep": True,
    "screen_off_when_idle": False,
}

_lock = threading.RLock()
_cache: dict[str, Any] | None = None
# mtime of the file the cache was built from. The CLI (`set-password`, `render-cfg`) and
# the panel service are separate processes writing the same file, so a purely in-memory
# cache would let the long-lived service serve stale settings indefinitely.
_cache_mtime: float | None = None


def _config_mtime() -> float | None:
    try:
        return CONFIG_PATH.stat().st_mtime_ns / 1e9
    except OSError:
        return None


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Write via temp file + rename so a crash never leaves a half-written config.

    The temp name carries the pid and a random suffix: two threads rendering the same file
    at once (a settings POST and the poller, say) would otherwise share one ``.tmp`` path
    and interleave their writes before either rename.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load(force: bool = False) -> dict[str, Any]:
    global _cache, _cache_mtime
    with _lock:
        if _cache is not None and not force and _config_mtime() == _cache_mtime:
            return _cache
        data = dict(DEFAULTS)
        if CONFIG_PATH.exists():
            try:
                data.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                # A corrupt config must not brick the panel: fall back to defaults and
                # keep the bad file around under .bad for inspection.
                try:
                    CONFIG_PATH.replace(CONFIG_PATH.with_suffix(".json.bad"))
                except OSError:
                    pass
        dirty = False
        if not data["rcon_password"]:
            data["rcon_password"] = secrets.token_hex(12)
            dirty = True
        if not data["panel_secret"]:
            data["panel_secret"] = secrets.token_hex(32)
            dirty = True
        _cache = data
        _cache_mtime = _config_mtime()
        if dirty:
            _save_locked(data)
        return data


def _save_locked(data: dict[str, Any]) -> None:
    global _cache, _cache_mtime
    _atomic_write(CONFIG_PATH, json.dumps(data, indent=2, sort_keys=True) + "\n")
    _cache = data
    _cache_mtime = _config_mtime()


def save(updates: dict[str, Any]) -> dict[str, Any]:
    """Merge ``updates`` into the config and persist. Unknown keys are rejected."""
    with _lock:
        data = load()
        unknown = set(updates) - set(DEFAULTS)
        if unknown:
            raise KeyError(f"unknown config keys: {sorted(unknown)}")
        # Coerce everything into a copy first. Mutating the live cache as we go would leave
        # half the update applied in memory if a later value failed to coerce — and the
        # file on disk would then disagree with what the panel thinks is configured.
        merged = dict(data)
        for key, value in updates.items():
            merged[key] = _coerce(key, value)
        data.clear()
        data.update(merged)
        _save_locked(data)
        return data


def _coerce(key: str, value: Any) -> Any:
    """Keep JSON from the browser from turning ints into strings and back."""
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes")
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        if value in ("", None):
            return default
        return int(value)
    if isinstance(default, list):
        if isinstance(value, str):
            # Accept either newlines or commas — a textarea and a comma-separated field
            # should behave the same.
            items = [chunk.strip() for chunk in value.replace(",", "\n").splitlines()]
            items = [chunk for chunk in items if chunk]
        else:
            items = list(value)
        # A list whose default holds ints (bot_difficulty_spread) must stay ints, or the
        # round-robin lookup starts indexing with strings.
        if default and all(isinstance(item, int) for item in default):
            out = []
            for item in items:
                try:
                    out.append(int(item))
                except (TypeError, ValueError):
                    continue
            return out
        return items
    if isinstance(default, str):
        return "" if value is None else str(value)
    return value


def get(key: str) -> Any:
    return load()[key]


# ------------------------------------------------------------------ passwords

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, dk_b64 = stored.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt = base64.b64decode(salt_b64)
    expected = base64.b64decode(dk_b64)
    got = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return hmac.compare_digest(got, expected)


def set_panel_password(password: str) -> None:
    if len(password) < 6:
        raise ValueError("password must be at least 6 characters")
    save({"panel_password_hash": hash_password(password)})

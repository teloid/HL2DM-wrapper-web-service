"""Botrix control — the bot engine the owner chose, running on the 64-bit server.

Botrix (github.com/borzh/botrix) is a Valve *server plugin* purpose-built for HL2DM. It
both (a) drives bots with a per-bot AI level and (b) can auto-generate a waypoint graph for
a map it has never seen. Everything here was established against a live 64-bit boot on the
hardware (2026-07-28):

* **It requires the 64-bit engine.** The only prebuilt Linux `botrix.so` is x86-64, and it
  links the unsuffixed `libtier0.so`, so bin/linux64 needs `libtier0.so` -> `libtier0_srv.so`
  and `libvstdlib.so` -> `libvstdlib_srv.so` symlinks (install-botrix.sh makes them). Under
  the 32-bit server it cannot load. So choosing Botrix implies engine_mode "64".

* **All its commands work over RCON**, because Botrix treats the server console as fully
  authorised — including the waypoint editor. Verified: `botrix bot add pro`, `botrix config
  bot quota`, `botrix config bot intelligence` all worked live.

* **AI levels, verbatim** (the binary really does spell it "stupied"):
  `fool < stupied < normal < smart < pro`, plus `random`. `botrix bot add <level>` adds one
  at that level; `botrix config bot intelligence <min> <max>` makes auto-spawned bots a
  random spread across a range — which is the "some dumb, some lethal" mix the owner wanted.
  With `name_with_intelligence on` the level shows in the bot's name (e.g. "Betty (pro)").

* **No persistence of quota/intelligence in config.ini** — they are runtime state, so the
  panel re-applies them from the generated server.cfg on every map load and live via RCON.

* **Custom maps:** `botrix config waypoint analyze map-change <n>` auto-analyzes an
  unwaypointed map on load (seeded from spawn entities). The shipped waypoints cover the 8
  stock maps but can be slightly off (spawn-without-nearby-waypoint warnings on dm_runoff),
  which analyze also repairs. `botrix waypoint save` persists a generated graph.

* Botrix bots run fine on an empty server, so there is no zero-when-empty guard — but a
  non-zero quota keeps the server awake, so the hibernation-vs-seeding tradeoff still
  applies: a quota above 0 means it never hibernates.
"""

from __future__ import annotations

import re

from . import config
from .rcon import RconError

ADDONS = config.GAME_DIR / "addons"
PLUGIN_SO = ADDONS / "botrix.so"
PLUGIN_VDF = ADDONS / "botrix.vdf"
BOTRIX_DIR = ADDONS / "botrix"
WAYPOINT_DIR = BOTRIX_DIR / "waypoints"
CONFIG_INI = BOTRIX_DIR / "config.ini"

# The AI levels Botrix accepts, weakest to strongest. Order matters for the UI and for
# validating a range. "stupied" is Botrix's own spelling — do not "correct" it.
INTELLIGENCE = ["fool", "stupied", "normal", "smart", "pro"]
INTELLIGENCE_SET = set(INTELLIGENCE) | {"random"}
TEAMS = ["unassigned", "combines", "rebels"]

_STATUS_BOT = re.compile(r'^#\s*\d+\s+"(?P<name>.*)"\s+BOT')


def valid_level(level: str) -> str:
    level = str(level or "").strip().lower()
    if level not in INTELLIGENCE_SET:
        raise ValueError(f"unknown AI level {level!r}; use one of {INTELLIGENCE + ['random']}")
    return level


# ----------------------------------------------------------------- installation


def installed() -> dict:
    ways = sorted(p.stem for p in WAYPOINT_DIR.glob("*.way")) if WAYPOINT_DIR.is_dir() else []
    version = ""
    # botrix.so embeds a build date; cheap to skip, so just report presence.
    return {
        "installed": PLUGIN_SO.exists() and CONFIG_INI.exists(),
        "plugin_so": PLUGIN_SO.exists(),
        "vdf": PLUGIN_VDF.exists(),
        "config_ini": CONFIG_INI.exists(),
        "waypoint_maps": ways,
        "waypoint_count": len(ways),
    }


def waypoint_status() -> dict:
    installed_maps = sorted(p.stem for p in config.MAPS_DIR.glob("*.bsp"))
    have = {p.stem for p in WAYPOINT_DIR.glob("*.way")} if WAYPOINT_DIR.is_dir() else set()
    return {
        "maps": {name: (name in have) for name in installed_maps},
        "missing": [name for name in installed_maps if name not in have],
    }


# -------------------------------------------------------------- config for boot

def cfg_lines(cfg: dict | None = None) -> list[str]:
    """Botrix commands appended to the generated server.cfg (re-applied each map load).

    quota/intelligence/team/analyze are runtime-only in Botrix, so this is how they persist.
    """
    cfg = cfg or config.load()
    intel_min = _clamp_level(cfg.get("botrix_intel_min", "normal"))
    intel_max = _clamp_level(cfg.get("botrix_intel_max", "pro"))
    # keep min <= max by list order
    if INTELLIGENCE.index(intel_min) > INTELLIGENCE.index(intel_max):
        intel_min, intel_max = intel_max, intel_min
    quota = max(0, int(cfg.get("botrix_quota", 6)))
    team = str(cfg.get("botrix_team", "unassigned"))
    if team not in TEAMS:
        team = "unassigned"
    analyze = int(cfg.get("botrix_analyze_map_change", 2000))

    lines = [
        f"botrix config bot intelligence {intel_min} {intel_max}",
        f'botrix config bot team {team}',
        # analyze on map change so an unwaypointed custom map still gets bots.
        f"botrix config waypoint analyze map-change {analyze if analyze > 0 else -1}",
        "botrix config waypoint save on",
        # quota last: it triggers the spawn once everything else is set.
        f"botrix config bot quota {quota}",
    ]
    return lines


def _clamp_level(level: str) -> str:
    level = str(level or "").strip().lower()
    return level if level in INTELLIGENCE else "normal"


# ----------------------------------------------------------------- live control


def apply_live(rcon_pool, cfg: dict | None = None) -> list[str]:
    """Push quota/intelligence/team to the running server. Takes effect immediately."""
    applied = []
    try:
        for line in cfg_lines(cfg):
            rcon_pool.command(line)
            applied.append(line.replace("botrix config ", ""))
    except RconError:
        pass
    return applied


def add_bot(rcon_pool, level: str = "random", team: str = "", name: str = "", count: int = 1) -> dict:
    """Add bots at a specific AI level. `botrix bot add (intelligence) (team) (name)`."""
    level = valid_level(level)
    count = max(1, min(16, int(count)))
    parts = ["botrix", "bot", "add", level]
    if team and team in TEAMS:
        parts.append(team)
    if name and count == 1:
        parts.append(re.sub(r"[^A-Za-z0-9_.\- ]", "", name)[:24])
    cmd = " ".join(parts)
    added = 0
    errors = []
    for _ in range(count):
        try:
            out = rcon_pool.command(cmd)
            if "no bot" in out.lower() or "cannot" in out.lower() or "error" in out.lower():
                errors.append(out.strip()[:120])
                break
            added += 1
        except RconError as exc:
            errors.append(str(exc))
            break
    return {"added": added, "level": level, "errors": errors}


def kick(rcon_pool, name: str = "", count: int = 1) -> dict:
    """Kick a named bot, or `count` random ones."""
    try:
        if name:
            rcon_pool.command(f"botrix bot kick {re.sub(r'[^A-Za-z0-9_.\\- ]', '', name)[:24]}")
            return {"kicked": name}
        for _ in range(max(1, min(16, int(count)))):
            rcon_pool.command("botrix bot kick")
        return {"kicked": count}
    except RconError as exc:
        return {"error": str(exc)}


def drain(rcon_pool) -> dict:
    """Remove all bots: set quota 0, then kick until empty."""
    try:
        rcon_pool.command("botrix config bot quota 0")
        for _ in range(16):
            rcon_pool.command("botrix bot kick")
        return {"ok": True}
    except RconError as exc:
        return {"ok": False, "error": str(exc)}


def analyze_now(rcon_pool) -> dict:
    """Kick off a waypoint analysis of the current map (time-consuming, then save)."""
    try:
        rcon_pool.command("botrix waypoint analyze toggle")
        return {"ok": True, "note": "analysis started; it auto-saves on completion"}
    except RconError as exc:
        return {"ok": False, "error": str(exc)}


def plugin_loaded(rcon_pool) -> bool | None:
    try:
        out = rcon_pool.command("plugin_print")
    except RconError:
        return None
    return "botrix" in out.lower()


def status(rcon_pool=None) -> dict:
    info = installed()
    cfg = config.load()
    out = {
        **info,
        "waypoints": waypoint_status(),
        "levels": INTELLIGENCE,
        "teams": TEAMS,
        "config": {
            "quota": cfg.get("botrix_quota", 6),
            "intel_min": cfg.get("botrix_intel_min", "normal"),
            "intel_max": cfg.get("botrix_intel_max", "pro"),
            "team": cfg.get("botrix_team", "unassigned"),
            "analyze_map_change": cfg.get("botrix_analyze_map_change", 2000),
        },
        "loaded": None,
    }
    if rcon_pool is not None and info["installed"]:
        out["loaded"] = plugin_loaded(rcon_pool)
    return out

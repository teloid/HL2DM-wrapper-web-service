"""Hurricane Bot (hrcbot) control — the bots that need no per-map authoring.

Hurrikhan's hrcbot 1.3.4 was last released in **May 2013** and still loads on this 2026
build. Everything here was established against the running server:

* It is a **Valve server plugin**, not a Metamod plugin: ``addons/hrcbot_server_plugin.so``
  plus ``addons/hrcbot_server_plugin.vdf``. 32-bit ELF, which suits the 32-bit srcds.
* It asks for ``ISERVERPLUGINCALLBACKS002`` and the engine still exports 001/002/003, so the
  age of the interface is not a problem.
* ``plugin_load`` refuses "while running a map", so it can only be loaded from the VDF at
  boot. Enabling or disabling it therefore needs a server restart — which is why this module
  toggles the VDF file rather than issuing commands.
* It coexists with Metamod:Source and RCBot2 in the same server, but two bot systems adding
  bots at once fight over the slots, so the panel keeps one engine in charge at a time.

**Why it works on any map, which the other two cannot do:** it derives its own navigation
data at runtime and writes it to ``addons/hrcbot_server_plugin/<map>-<n>.hrcbot``. Proven by
loading halls3, for which the release ships no data, and watching it produce
``halls3-715.hrcbot`` (169 KB) unprompted. Those files are worth backing up — the author's
own IMPORTANT.TXT says "KEEP your .hrcbot files. They are a critical part of the AI."

Bot names come from ``hrcbot_names.txt`` (58 Greek gods) and show up as ``[HRC]Ares``.
"""

from __future__ import annotations

import re

from . import config
from .rcon import RconError

ADDONS = config.GAME_DIR / "addons"
PLUGIN_SO = ADDONS / "hrcbot_server_plugin.so"
PLUGIN_VDF = ADDONS / "hrcbot_server_plugin.vdf"
PLUGIN_VDF_OFF = ADDONS / "hrcbot_server_plugin.vdf.off"
DATA_DIR = ADDONS / "hrcbot_server_plugin"
NAMES_FILE = DATA_DIR / "hrcbot_names.txt"

VDF_BODY = '"Plugin"\n{\n\t"file" "addons/hrcbot_server_plugin"\n}\n'

# Cvars the panel drives. hrcbot has many more (see its README) — these are the ones that
# decide how many bots there are and how hard they hit.
LIVE_CVARS = {
    "hrcbot_enabled": "enabled",
    "hrcbot_autobalancebots": "autobalance",
    "hrcbot_minplayers": "min_players",
    "hrcbot_maxplayers": "max_players",
    "hrcbot_preferredcount": "preferred_count",
    "hrcbot_handicap": "handicap",
    "hrcbot_freezeifnoplayers": "freeze_if_empty",
    "hrcbot_spawnprotectionseconds": "spawn_protection_s",
}

_MAP_DATA = re.compile(r"^(?P<map>.+)-(?P<n>\d+)\.hrcbot$")


def installed() -> dict:
    """Is the plugin present, and is it set to autoload?"""
    data_files = sorted(DATA_DIR.glob("*.hrcbot")) if DATA_DIR.is_dir() else []
    # The number in <map>-<n>.hrcbot identifies the map *version*, so a map that has changed
    # since 2013 ends up with two files (dm_lockdown has both the shipped -10781 and our
    # engine's -10860). Collapse them per map and report the newest, otherwise the UI lists
    # the same map twice with different sizes and looks broken.
    by_map: dict[str, dict] = {}
    for path in data_files:
        m = _MAP_DATA.match(path.name)
        if not m:
            continue
        stat = path.stat()
        name = m.group("map")
        prev = by_map.get(name)
        if prev is None or stat.st_mtime > prev["mtime"]:
            by_map[name] = {"map": name, "size": stat.st_size, "mtime": stat.st_mtime,
                            "versions": (prev or {}).get("versions", 0) + 1}
        else:
            prev["versions"] = prev.get("versions", 1) + 1
    learned = [{k: v for k, v in e.items() if k != "mtime"} for e in by_map.values()]
    names = 0
    if NAMES_FILE.exists():
        try:
            names = len([l for l in NAMES_FILE.read_text(errors="replace").splitlines() if l.strip()])
        except OSError:
            names = 0
    return {
        "installed": PLUGIN_SO.exists(),
        "autoload": PLUGIN_VDF.exists(),
        "names": names,
        "learned_maps": sorted(learned, key=lambda e: e["map"]),
        "learned_count": len(learned),
        # hrcbot writes navigation data itself, so unlike RCBot2 there is never a list of
        # "maps that need work" — anything it has not seen yet it works out on arrival.
        "self_navigating": True,
    }


def set_autoload(on: bool) -> dict:
    """Enable or disable the plugin for the next server start.

    Done by moving the VDF: the engine only loads server plugins at boot ("cannot load a
    plugin while running a map"), so there is no live equivalent.
    """
    if not PLUGIN_SO.exists():
        raise RuntimeError("hrcbot is not installed — run scripts/install-hrcbot.sh")
    if on:
        if not PLUGIN_VDF.exists():
            config._atomic_write(PLUGIN_VDF, VDF_BODY, mode=0o644)
        PLUGIN_VDF_OFF.unlink(missing_ok=True)
    else:
        if PLUGIN_VDF.exists():
            PLUGIN_VDF.replace(PLUGIN_VDF_OFF)
    return {"autoload": PLUGIN_VDF.exists(), "needs_restart": True}


def loaded(rcon_pool) -> bool | None:
    """Is it live right now? None when RCON is unavailable."""
    try:
        out = rcon_pool.command("plugin_print")
    except RconError:
        return None
    return "hurricane bot" in out.lower()


def read_live(rcon_pool) -> dict:
    """Current values of the cvars the panel manages."""
    out: dict = {}
    for cvar, key in LIVE_CVARS.items():
        try:
            reply = rcon_pool.command(cvar)
        except RconError:
            return out
        m = re.search(r'"%s"\s*=\s*"([^"]*)"' % re.escape(cvar), reply)
        if m:
            raw = m.group(1)
            try:
                out[key] = int(float(raw))
            except ValueError:
                out[key] = raw
    return out


def apply_live(rcon_pool, settings: dict) -> list[str]:
    """Push settings to the running server. All of these take effect immediately."""
    applied = []
    reverse = {v: k for k, v in LIVE_CVARS.items()}
    for key, value in settings.items():
        cvar = reverse.get(key)
        if not cvar or value is None:
            continue
        try:
            rcon_pool.command(f"{cvar} {int(value)}")
            applied.append(cvar)
        except (RconError, TypeError, ValueError):
            continue
    return applied


def add_bot(rcon_pool, count: int = 1) -> dict:
    """Add bots by hand. Requires autobalance off, per hrcbot's own README."""
    count = max(1, min(16, int(count)))
    try:
        rcon_pool.command("hrcbot_autobalancebots 0")
        for _ in range(count):
            rcon_pool.command("hrcbot_add")
    except RconError as exc:
        return {"added": 0, "error": str(exc)}
    return {"added": count, "autobalance": 0}


def kick_bots(rcon_pool, count: int | None = None) -> dict:
    """Remove bots. Without a count, drop the quota to zero and clear them out."""
    try:
        if count is None:
            rcon_pool.command("hrcbot_autobalancebots 0")
            rcon_pool.command("hrcbot_preferredcount 0")
            rcon_pool.command("hrcbot_minplayers 0")
            for _ in range(16):
                rcon_pool.command("hrcbot_kick")
            return {"drained": True}
        for _ in range(max(1, min(16, int(count)))):
            rcon_pool.command("hrcbot_kick")
        return {"kicked": count}
    except RconError as exc:
        return {"error": str(exc)}


def status(rcon_pool=None) -> dict:
    info = installed()
    out = {**info, "live": {}, "loaded": None}
    if rcon_pool is not None and info["installed"]:
        out["loaded"] = loaded(rcon_pool)
        if out["loaded"]:
            out["live"] = read_live(rcon_pool)
    return out

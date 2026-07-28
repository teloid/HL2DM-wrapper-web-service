"""Split the live player list into humans, bots and SourceTV — engine-agnostic.

A2S cannot tell a bot from a human (its player list has no bot flag, and its "bots" count
includes SourceTV). Only the server's own ``status`` output distinguishes them, via the
BOT uniqueid. Whatever bot system is loaded (Botrix, hrcbot), its fake clients show up as
BOT here, so this one parser serves them all — and keeps the activity log from recording
bots as joining players.
"""

from __future__ import annotations

import re

from . import config
from .rcon import RconError

# "#  <id> "<name>" <uniqueid> ..." — BOT for fake clients, a Steam id for humans.
_STATUS_LINE = re.compile(r'^#\s*\d+\s+"(?P<name>.*)"\s+(?P<uid>BOT|\[?U:[^\]]*\]?|STEAM_\S+)')


def classify_players(rcon_pool, cfg: dict | None = None) -> dict:
    cfg = cfg or config.load()
    tv_names = {"SourceTV", str(cfg.get("tv_name") or "")}
    out: dict = {"humans": [], "bots": [], "tv": [], "ok": False}
    try:
        text = rcon_pool.command("status")
    except RconError:
        return out
    out["ok"] = True
    for line in text.splitlines():
        m = _STATUS_LINE.match(line.strip())
        if not m:
            continue
        name = m.group("name")
        if m.group("uid") == "BOT":
            (out["tv"] if name in tv_names else out["bots"]).append(name)
        elif name.strip():
            out["humans"].append(name)
    return out

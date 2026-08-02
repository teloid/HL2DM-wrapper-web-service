"""Split the live player list into humans, bots and SourceTV — engine-agnostic.

A2S cannot tell a bot from a human (its player list has no bot flag, and its "bots" count
includes SourceTV). Only the server's own ``status`` output distinguishes them, via the
BOT uniqueid. Whatever bot system is loaded (Botrix, hrcbot), its fake clients show up as
BOT here, so this one parser serves them all — and keeps the activity log from recording
bots as joining players.

``status`` is also the only place the engine reveals a human's **Steam id and address**, so
this is where visitor identity comes from: the Steam id is the stable key (players rename
themselves), and the address is what resolves to a country offline via :mod:`geoip`.
"""

from __future__ import annotations

import re

from . import config
from .rcon import RconError

# "#  <id> "<name>" <uniqueid> ..." — BOT for fake clients, a Steam id for humans.
_STATUS_LINE = re.compile(r'^#\s*\d+\s+"(?P<name>.*)"\s+(?P<uid>BOT|\[?U:[^\]]*\]?|STEAM_\S+)')
# The trailing "adr" column: an IPv4, optionally with the client's port. Anchored to the end
# of the line so a ping/loss number can never be mistaken for an address.
_ADDR = re.compile(r"(?P<ip>\d{1,3}(?:\.\d{1,3}){3})(?::\d+)?\s*$")


def classify_players(rcon_pool, cfg: dict | None = None) -> dict:
    """Parse ``status``.

    ``humans`` stays a list of names for the callers that only care about presence;
    ``human_rows`` carries the full record (name, steamid, ip) for the visitor log.
    """
    cfg = cfg or config.load()
    tv_names = {"SourceTV", str(cfg.get("tv_name") or "")}
    out: dict = {"humans": [], "human_rows": [], "bots": [], "tv": [], "ok": False}
    try:
        text = rcon_pool.command("status")
    except RconError:
        return out
    out["ok"] = True
    for line in text.splitlines():
        line = line.strip()
        m = _STATUS_LINE.match(line)
        if not m:
            continue
        name = m.group("name")
        uid = m.group("uid")
        if uid == "BOT":
            (out["tv"] if name in tv_names else out["bots"]).append(name)
        elif name.strip():
            addr = _ADDR.search(line[m.end():])
            out["humans"].append(name)
            out["human_rows"].append({
                "name": name,
                "steamid": uid,
                "ip": addr.group("ip") if addr else "",
            })
    return out

"""Curated console command reference for the panel's Console tab.

Every entry was checked against this build's own ``cvarlist`` (1828 convars/concommands
pulled over RCON), so nothing here is copied from a wiki page for a different Source game.
Commands that are commonly suggested for Source servers but do **not** exist in HL2DM are
listed in ``ABSENT`` so the UI can explain the omission instead of silently lacking them.

Field meanings:
    cmd      what to type
    args     argument hint, "" for none
    help     one line, written for someone who is not a Source engine developer
    cheat    needs sv_cheats 1 (so it will be refused on a normal public server)
    danger   changes the game for everyone / disconnects people
"""

from __future__ import annotations

CATEGORIES: list[dict] = [
    {
        "id": "inspect",
        "title": "Look at the server",
        "hint": "Read-only. Safe to run at any time.",
        "commands": [
            {"cmd": "status", "args": "", "help": "Players, their SteamIDs, ping, and the current map. The one command to know."},
            {"cmd": "stats", "args": "", "help": "CPU, framerate, bandwidth in/out, uptime, and total connects."},
            {"cmd": "users", "args": "", "help": "Shorter player list: slot numbers and names only."},
            {"cmd": "version", "args": "", "help": "Build number and network protocol version."},
            {"cmd": "cvarlist", "args": "[partial]", "help": "Every cvar and command this build has. Long — pass a fragment to filter."},
            {"cmd": "find", "args": "<text>", "help": "Search cvar and command names and descriptions."},
            {"cmd": "net_status", "args": "", "help": "Network sockets, current bandwidth, and the ports in use."},
            {"cmd": "nav_check_file_consistency", "args": "", "help": "Which maps are missing a .nav file. Bots cannot run on those."},
        ],
    },
    {
        "id": "players",
        "title": "Players and moderation",
        "hint": "Bans are stored in memory until you write them to disk.",
        "commands": [
            {"cmd": "kick", "args": "<name>", "help": "Disconnect a player by name.", "danger": True},
            {"cmd": "kickid", "args": "<userid|steamid> [reason]", "help": "Disconnect by the userid from status. Safer than by name when names contain odd characters.", "danger": True},
            {"cmd": "banid", "args": "<minutes> <userid|steamid> [kick]", "help": "Ban a SteamID. 0 minutes means permanent. Add 'kick' to remove them now.", "danger": True},
            {"cmd": "banip", "args": "<minutes> <ip>", "help": "Ban an IP address. 0 minutes means permanent.", "danger": True},
            {"cmd": "listid", "args": "", "help": "Show the SteamID ban list."},
            {"cmd": "listip", "args": "", "help": "Show the IP ban list."},
            {"cmd": "removeid", "args": "<steamid>", "help": "Lift a SteamID ban."},
            {"cmd": "removeip", "args": "<ip>", "help": "Lift an IP ban."},
            {"cmd": "writeid", "args": "", "help": "Save SteamID bans to banned_user.cfg so they survive a restart."},
            {"cmd": "writeip", "args": "", "help": "Save IP bans to banned_ip.cfg so they survive a restart."},
            {"cmd": "say", "args": "<message>", "help": "Send a message to everyone as the server."},
        ],
    },
    {
        "id": "maps",
        "title": "Maps and rotation",
        "commands": [
            {"cmd": "changelevel", "args": "<map>", "help": "Switch map now. Everyone reloads.", "danger": True},
            {"cmd": "maps", "args": "*", "help": "Maps the engine knows about. Cached at boot, so a freshly uploaded map may not be listed even though it works."},
            {"cmd": "nextlevel", "args": "<map>", "help": "Force the next map in rotation without changing now."},
            {"cmd": "mp_timelimit", "args": "<minutes>", "help": "Minutes per map. 0 disables the timer."},
            {"cmd": "mp_fraglimit", "args": "<kills>", "help": "End the map when someone reaches this many kills. 0 disables."},
            {"cmd": "mp_restartgame", "args": "<seconds>", "help": "Restart the round after a countdown.", "danger": True},
        ],
    },
    {
        "id": "gameplay",
        "title": "Gameplay rules",
        "hint": "All of these apply immediately and are replicated to clients.",
        "commands": [
            {"cmd": "mp_teamplay", "args": "0|1", "help": "0 = free-for-all, 1 = Rebels vs Combine. Only takes effect on the next map load, and bots require 1."},
            {"cmd": "mp_friendlyfire", "args": "0|1", "help": "Whether teammates can hurt each other."},
            {"cmd": "mp_forcerespawn", "args": "0|1", "help": "Respawn players automatically instead of waiting for a click."},
            {"cmd": "mp_falldamage", "args": "0|1", "help": "1 = damage proportional to fall distance."},
            {"cmd": "mp_flashlight", "args": "0|1", "help": "Allow players to use the flashlight."},
            {"cmd": "mp_weaponstay", "args": "0|1", "help": "1 = picked-up weapons stay in place for others."},
            {"cmd": "mp_footsteps", "args": "0|1", "help": "Audible footsteps."},
            {"cmd": "sv_gravity", "args": "<n>", "help": "600 is default. 200 is moon jumping; 800 feels heavy."},
            {"cmd": "sv_maxspeed", "args": "<n>", "help": "Movement speed cap. 320 is default."},
            {"cmd": "sv_airaccelerate", "args": "<n>", "help": "Air control. Raise it for bunny-hop style movement."},
            {"cmd": "sv_hl2mp_weapon_respawn_time", "args": "<seconds>", "help": "How long until a taken weapon reappears."},
            {"cmd": "sv_hl2mp_item_respawn_time", "args": "<seconds>", "help": "How long until health and ammo reappear."},
            {"cmd": "sv_alltalk", "args": "0|1|2", "help": "0 = team-only voice, 1 = everyone hears everyone, 2 = dead included."},
            {"cmd": "mp_allowNPCs", "args": "0|1", "help": "Allow NPCs placed by the map to spawn."},
        ],
    },
    {
        "id": "bots",
        "title": "Bots (Botrix)",
        "hint": "Botrix commands, which all work over RCON. The panel drives these for you on the "
                "Bots tab — shown here for one-off tweaks. AI levels: fool stupied normal smart pro.",
        "commands": [
            {"cmd": "botrix bot add", "args": "[level] [team] [name]", "help": "Add one bot at an AI level (fool/stupied/normal/smart/pro/random), optional team and name."},
            {"cmd": "botrix bot kick", "args": "[name]", "help": "Kick a named bot, or a random one if no name given."},
            {"cmd": "botrix config bot quota", "args": "<n>", "help": "Keep this many players total (bots + humans). 0 disables. 'n-m' = m bots per n players."},
            {"cmd": "botrix config bot intelligence", "args": "<min> [max]", "help": "AI range for auto-spawned bots — set fool..pro for a real mix of skill levels."},
            {"cmd": "botrix config bot team", "args": "unassigned|combines|rebels", "help": "Default team bots join."},
            {"cmd": "botrix config waypoint analyze map-change", "args": "<n>", "help": "Auto-generate up to n waypoints on an unwaypointed map at load. -1 disables."},
            {"cmd": "botrix waypoint analyze toggle", "args": "", "help": "Analyze the current map now (builds a waypoint graph). Time-consuming; auto-saves.", "danger": True},
            {"cmd": "botrix version", "args": "", "help": "Show the loaded Botrix version."},
            {"cmd": "meta list", "args": "", "help": "(Not Botrix, but handy.) List loaded server plugins — confirm Botrix is up."},
        ],
    },
    {
        "id": "sourcetv",
        "title": "SourceTV",
        "commands": [
            {"cmd": "tv_status", "args": "", "help": "Whether the broadcast is live and how many spectators are watching."},
            {"cmd": "tv_clients", "args": "", "help": "List connected SourceTV spectators."},
            {"cmd": "tv_record", "args": "<name>", "help": "Start recording a demo on the server."},
            {"cmd": "tv_stoprecord", "args": "", "help": "Stop recording."},
            {"cmd": "tv_msg", "args": "<message>", "help": "Message shown only to spectators."},
            {"cmd": "tv_delay", "args": "<seconds>", "help": "Broadcast delay. 0 is live; 30-90 stops spectators being used to cheat."},
            {"cmd": "tv_transmitall", "args": "0|1", "help": "1 lets spectators free-roam the whole map instead of following one player."},
        ],
    },
    {
        "id": "downloads",
        "title": "Downloads and custom content",
        "commands": [
            {"cmd": "sv_downloadurl", "args": "<url>", "help": "Where clients fetch missing maps. Points at the panel's FastDL server."},
            {"cmd": "sv_allowdownload", "args": "0|1", "help": "Let clients download missing files at all."},
            {"cmd": "net_maxfilesize", "args": "<MB>", "help": "Largest file a client will accept over the slow in-game transfer. Most HL2DM maps exceed the default of 16."},
            {"cmd": "sv_pure", "args": "0|1|2", "help": "File verification strictness. 0 for a server running community maps."},
        ],
    },
    {
        "id": "admin",
        "title": "Server administration",
        "commands": [
            {"cmd": "exec", "args": "<file.cfg>", "help": "Run a config file from hl2mp/cfg/."},
            {"cmd": "sv_password", "args": "<password>", "help": "Require a password to join. Empty string removes it."},
            {"cmd": "sv_visiblemaxplayers", "args": "<n>", "help": "The slot count shown in the server browser, independent of the real one."},
            {"cmd": "sv_region", "args": "0-7|255", "help": "Region reported to the master server. 3 = Europe, 255 = unlisted."},
            {"cmd": "sv_pausable", "args": "0|1", "help": "Allow the game to be paused."},
            {"cmd": "logaddress_add", "args": "<ip:port>", "help": "Stream the game log to a UDP listener — the hook for external stats."},
            {"cmd": "quit", "args": "", "help": "Shut the server down. systemd will restart it.", "danger": True},
        ],
    },
    {
        "id": "cheats",
        "title": "Cheats and debugging",
        "hint": "All of these need sv_cheats 1, which is off on a public server. Handy on an empty one.",
        "commands": [
            {"cmd": "sv_cheats", "args": "0|1", "help": "Unlock the cheat-flagged commands below.", "danger": True},
            {"cmd": "give", "args": "<entity>", "help": "Give a weapon or item, e.g. give weapon_rpg.", "cheat": True},
            {"cmd": "noclip", "args": "", "help": "Fly through walls.", "cheat": True},
            {"cmd": "god", "args": "", "help": "Invulnerability.", "cheat": True},
            {"cmd": "buddha", "args": "", "help": "Take damage but never drop below 1 health.", "cheat": True},
            {"cmd": "ent_create", "args": "<classname>", "help": "Spawn an entity where you are looking.", "cheat": True},
            {"cmd": "physcannon_mega_enabled", "args": "0|1", "help": "Super gravity gun.", "cheat": True},
            {"cmd": "host_timescale", "args": "<n>", "help": "Speed up or slow down time. 1 is normal.", "cheat": True},
        ],
    },
]

# Frequently recommended elsewhere, genuinely absent here. Checked against cvarlist.
ABSENT: list[dict] = [
    {"cmd": "bot_add / bot_quota", "why": "The CS/TF2 spelling. This server's bots are Botrix — use 'botrix bot add'."},
    {"cmd": "sv_downloadfilter", "why": "CS:GO/TF2 only. Not in Source 2013 Multiplayer."},
    {"cmd": "sv_hibernate_when_empty", "why": "Not in this engine. Hibernation happens automatically and is not tunable."},
    {"cmd": "sv_unlag", "why": "CS lineage only."},
    {"cmd": "mp_logdetail", "why": "CS lineage only. Use log on / sv_logfile."},
    {"cmd": "setmaster / heartbeat", "why": "Removed from Source 2013. Listing is controlled by sv_lan and sv_setsteamaccount."},
    {"cmd": "sv_consistency", "why": "Present but the engine itself reports it as 'Legacy variable with no effect'."},
    {"cmd": "impulse 101", "why": "Not registered in HL2DM. Use give <entity> instead."},
]


def payload() -> dict:
    """Shape the Console tab consumes."""
    return {
        "categories": CATEGORIES,
        "absent": ABSENT,
        "count": sum(len(c["commands"]) for c in CATEGORIES),
    }


def flat() -> list[dict]:
    """All commands with their category, for autocomplete."""
    out = []
    for cat in CATEGORIES:
        for entry in cat["commands"]:
            out.append({**entry, "category": cat["id"], "category_title": cat["title"]})
    return out

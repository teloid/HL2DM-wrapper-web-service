"""Start/stop/observe srcds, and render server.cfg + launch arguments from config.

Two facts from the hardware drive this design:

* srcds_run hangs forever if it has no controlling terminal, so it is launched under
  ``script(1)``, which allocates a pty. That was verified on the Deck: under a pty it
  reaches "Server is hibernating" and assigns a Steam ID; without one it stops after
  Steam init.
* Because ``script`` runs in the foreground and re-emits the child's output on stdout,
  systemd can supervise the process directly (Type=simple, Restart=always) and
  journald captures the console. That is strictly better than the old
  Type=oneshot + detached tmux arrangement, where systemd had nothing to watch.

Console *input* goes over RCON rather than the process's stdin: RCON is already needed
by the panel, works from anywhere, and does not depend on keeping a pty writer alive.
"""

from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path

from . import config

UNIT = "hl2dm.service"
PANEL_UNIT = "hl2dm-panel.service"
INHIBIT_UNIT = "hl2dm-inhibit.service"


def detect_server_host() -> str:
    """The address the panel should use to reach srcds's RCON port.

    srcds binds RCON (TCP) to the machine's primary interface address, so 127.0.0.1 gets
    ECONNREFUSED even though the panel is on the same box. Rather than force the issue
    with -ip 0.0.0.0 (which makes the server advertise 0.0.0.0 as its SourceTV address),
    work out the primary address the same way the engine does — the source address the
    kernel would pick for outbound traffic. No packet is actually sent.
    """
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))  # TEST-NET-1: reserved, never routed
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# --------------------------------------------------------------------- systemd


def _systemctl(*args: str, check: bool = False, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def unit_state(unit: str = UNIT) -> dict:
    """Machine-readable unit state in one call."""
    props = [
        "ActiveState",
        "SubState",
        "Result",
        "ExecMainPID",
        "ExecMainStartTimestamp",
        "NRestarts",
        "UnitFileState",
    ]
    # --timestamp=unix renders timestamps as "@<epoch>". systemd's default format
    # ("Mon 2026-07-27 22:53:15 IST") is not parseable by Date.parse in a browser, which
    # silently turned the dashboard's uptime into a dash.
    res = _systemctl("show", unit, "--timestamp=unix", "--property=" + ",".join(props))
    out: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key] = value

    started_raw = out.get("ExecMainStartTimestamp", "")
    started_epoch = 0
    if started_raw.startswith("@"):
        try:
            started_epoch = int(float(started_raw[1:]))
        except ValueError:
            started_epoch = 0
    return {
        "unit": unit,
        "active": out.get("ActiveState", "unknown"),
        "sub": out.get("SubState", ""),
        "result": out.get("Result", ""),
        "pid": int(out.get("ExecMainPID") or 0),
        "started_at": started_epoch or out.get("ExecMainStartTimestamp", ""),
        "started_epoch": started_epoch,
        "restarts": int(out.get("NRestarts") or 0),
        # `enabled` is systemd's own UnitFileState string ("enabled", "disabled",
        # "static", "masked") because it is worth showing verbatim. `autostart` is the
        # boolean a checkbox should bind to — leaving callers to compare the string
        # against `true` is a trap, and one that silently made the UI's autostart toggle
        # always read as off.
        "enabled": out.get("UnitFileState", ""),
        "autostart": out.get("UnitFileState", "") == "enabled",
        "running": out.get("ActiveState") == "active",
    }


class UnitError(Exception):
    """systemctl refused. Carries stderr so the panel can show why."""


def _run_unit_action(action: str, unit: str) -> dict:
    """Run a systemctl verb and *check* it worked.

    Discarding the exit status meant the API answered 200 {"ok": true} even when
    systemctl had failed outright — the UI would show a cheerful toast and the server
    would stay down.
    """
    res = _systemctl(action, unit)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip().splitlines()
        raise UnitError(
            f"systemctl {action} {unit} failed (exit {res.returncode}): "
            + (detail[-1] if detail else "no output")
        )
    return unit_state(unit)


def start(unit: str = UNIT) -> dict:
    write_launch_args()
    render_server_cfg()
    state = _run_unit_action("start", unit)
    if unit == UNIT:
        # systemd pulls the inhibitor in with the server (WantedBy=hl2dm.service), so honour
        # the operator's choice here rather than letting it hold a lock they turned off.
        _systemctl("start" if config.get("inhibit_sleep") else "stop", INHIBIT_UNIT)
    return state


def stop(unit: str = UNIT) -> dict:
    state = _run_unit_action("stop", unit)
    if unit == UNIT:
        # Release the idle inhibitor immediately. PartOf= propagates this anyway, but being
        # explicit means a stopped server can never leave the Deck unable to sleep or lock.
        _systemctl("stop", INHIBIT_UNIT)
    return state


def restart(unit: str = UNIT) -> dict:
    write_launch_args()
    render_server_cfg()
    return _run_unit_action("restart", unit)


def toggle(unit: str = UNIT) -> dict:
    return stop(unit) if unit_state(unit)["running"] else start(unit)


def enable(unit: str = UNIT, on: bool = True) -> dict:
    return _run_unit_action("enable" if on else "disable", unit)


def journal_tail(lines: int = 200, unit: str = UNIT) -> str:
    res = subprocess.run(
        ["journalctl", "--user", "-u", unit, "-n", str(lines), "-o", "cat", "--no-pager"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    return res.stdout


def journal_follow(unit: str = UNIT) -> subprocess.Popen:
    """Long-lived `journalctl -f` process; the caller streams its stdout."""
    return subprocess.Popen(
        ["journalctl", "--user", "-u", unit, "-n", "50", "-o", "cat", "-f"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1,
    )


# ------------------------------------------------------------- launch arguments


def build_launch_args(cfg: dict | None = None) -> list[str]:
    """Command-line arguments for srcds_run.

    Only things that *must* be on the command line go here. tv_enable is the classic
    example: setting it in server.cfg after the map has loaded does nothing, so
    SourceTV silently never starts. Everything tunable at runtime belongs in
    server.cfg instead, so the panel can change it without a restart.
    """
    cfg = cfg or config.load()
    args = [
        "-game",
        "hl2mp",
        "-console",
        # No -condebug: it mirrors the console into hl2mp/console.log, which nothing
        # rotates and which grows forever. journald already has the whole console (the
        # unit runs srcds under a pty) and rotates itself.
        #
        # -norestart hands restart duty to systemd. srcds_run defaults to RESTART=yes and
        # loops forever on crash, which means systemd never sees the failure: NRestarts
        # stayed 0 through a genuine crash loop during development, and the unit's
        # StartLimitBurst backstop never engaged. With -norestart (and no -debug)
        # srcds_run *execs* the engine, so the process tree is script -> srcds_linux,
        # signals are transparent, and crashes are visible and rate-limited.
        # (-notrap only disables the signal trap and does NOT stop the loop — tested.)
        "-norestart",
        "-port",
        str(cfg["game_port"]),
        "+maxplayers",
        str(cfg["maxplayers"]),
        # mp_teamplay has to be set BEFORE the first map loads. The gamerules object is
        # created during map load and reads it once; setting it later from server.cfg
        # leaves the running map in free-for-all, where every bot join fails with
        # "invalid team index" and retries forever. Verified: identical config flooded the
        # log until a changelevel, then went quiet.
        "+mp_teamplay",
        str(cfg["mp_teamplay"]),
        "+map",
        first_map(cfg),
    ]
    if cfg["tv_enable"]:
        args += ["+tv_enable", "1", "+tv_port", str(cfg["tv_port"])]
    else:
        args += ["+tv_enable", "0"]
    # sv_lan must be on the command line: a value in server.cfg loses to the command line,
    # so "go public" is a restart, not a live cvar change.
    args += ["+sv_lan", "0" if cfg["public"] else "1"]
    # VAC has no cvar. Secure mode is implied by sv_lan 0, and -insecure is the only way
    # to run a listed server with it off.
    if cfg["public"] and not cfg["vac_secure"]:
        args += ["-insecure"]
    return args


def write_launch_args(cfg: dict | None = None) -> Path:
    cfg = cfg or config.load()
    path = config.DATA_DIR / "launch.args"
    text = " ".join(shlex.quote(a) for a in build_launch_args(cfg)) + "\n"
    config._atomic_write(path, text, mode=0o644)
    # hl2dm-run reads this to choose the 32-bit srcds_run vs the 64-bit ctypes launcher.
    config._atomic_write(config.DATA_DIR / "engine.mode", str(cfg.get("engine_mode", "32")) + "\n", mode=0o644)
    sync_plugins(cfg)
    return path


# A server plugin loads from a .vdf in hl2mp/addons/. A wrong-arch plugin logs a dlopen
# error every boot, so the panel keeps exactly the right VDF present for the engine mode:
# 64-bit => Botrix; 32-bit => hrcbot. Everything else is parked as "<name>.off".


def _park(path):
    if path.exists():
        path.replace(path.with_suffix(path.suffix + ".off"))


def _unpark(path):
    off = path.with_suffix(path.suffix + ".off")
    if off.exists() and not path.exists():
        off.replace(path)


def sync_plugins(cfg: dict | None = None) -> dict:
    """Make the active plugin VDFs match the engine mode + chosen bot engine."""
    cfg = cfg or config.load()
    addons = config.GAME_DIR / "addons"
    mode = str(cfg.get("engine_mode", "64"))
    engine = cfg.get("bot_engine")
    want = set()
    if mode == "64":
        if engine == "botrix":
            want.add("botrix.vdf")
    else:
        if engine == "hrcbot":
            want.add("hrcbot_server_plugin.vdf")
    active = {}
    for name in ("botrix.vdf", "hrcbot_server_plugin.vdf"):
        p = addons / name
        if name in want:
            _unpark(p)
            active[name] = p.exists()
        else:
            _park(p)
    return active


def first_map(cfg: dict | None = None) -> str:
    cfg = cfg or config.load()
    cycle = cfg.get("mapcycle") or []
    if cycle:
        return cycle[0]
    installed = sorted(p.stem for p in config.MAPS_DIR.glob("*.bsp"))
    return installed[0] if installed else "dm_lockdown"


# ------------------------------------------------------------------ server.cfg

# server.cfg is fully generated. A hand-edited file and a web UI that also writes it
# would fight each other, so the panel owns the file and exposes an "extra cvars"
# free-text box for anything it does not model.
CFG_HEADER = """// ############################################################################
// #  GENERATED by the HL2DM panel - do not edit by hand.                     #
// #  Changes here are overwritten on every start/restart.                    #
// #  Use the panel's "Extra cvars" box for anything not covered by the UI.   #
// ############################################################################
"""


def render_server_cfg(cfg: dict | None = None) -> Path:
    cfg = cfg or config.load()
    pub = bool(cfg["public"])
    lines: list[str] = [CFG_HEADER]

    def add(section: str, *entries: str) -> None:
        lines.append(f"\n// ---- {section} " + "-" * max(0, 66 - len(section)))
        lines.extend(entries)

    add(
        "identity",
        f'hostname "{_q(cfg["hostname"])}"',
        f'sv_contact "{_q(cfg["sv_contact"])}"',
        f'rcon_password "{_q(cfg["rcon_password"])}"',
        f'sv_password "{_q(cfg["sv_password"])}"',
    )

    add(
        "visibility",
        f"sv_lan {0 if pub else 1}",
        f"sv_region {cfg['sv_region'] if pub else 255}",
        # Only ever authenticate against a real Steam account when actually public;
        # an empty token here would log an error every map change.
        (
            f'sv_setsteamaccount "{_q(cfg["gslt"])}"'
            if pub and cfg["gslt"]
            else "// sv_setsteamaccount  (no GSLT set: server will run unlisted)"
        ),
    )

    add(
        "gameplay",
        f"mp_timelimit {cfg['mp_timelimit']}",
        f"mp_fraglimit {cfg['mp_fraglimit']}",
        # Applied at map load. Changing it live (rather than editing config + restarting)
        # can leave already-connected players on now-invalid teams, so the panel restarts.
        f"mp_teamplay {cfg['mp_teamplay']}",
        f"sv_gravity {cfg['sv_gravity']}",
        f"mp_falldamage {cfg['mp_falldamage']}",
        f"mp_weaponstay {cfg['mp_weaponstay']}",
        f"mp_flashlight {cfg['mp_flashlight']}",
        f"mp_footsteps {cfg['mp_footsteps']}",
        f"mp_friendlyfire {cfg['mp_friendlyfire']}",
        f"mp_forcerespawn {cfg['mp_forcerespawn']}",
        f"sv_hl2mp_weapon_respawn_time {cfg['sv_hl2mp_weapon_respawn_time']}",
        f"sv_hl2mp_item_respawn_time {cfg['sv_hl2mp_item_respawn_time']}",
        f"sv_alltalk {cfg['sv_alltalk']}",
        "sv_voiceenable 1",
        "mp_allowNPCs 1",
        "sv_cheats 0",
    )

    add(
        "downloads (FastDL)",
        "sv_allowdownload 1",
        "sv_allowupload 0",  # clients have no reason to push files at us
        # net_maxfilesize caps the slow in-game UDP fallback. Stock maps here are
        # 13-32 MB, well over the default 16, so raise it for clients that cannot
        # use HTTP for some reason.
        f"net_maxfilesize {cfg['net_maxfilesize']}",
        (
            f'sv_downloadurl "http://{cfg["public_host"]}:{cfg["fastdl_port"]}/hl2mp"'
            if cfg["fastdl_enabled"]
            else 'sv_downloadurl ""'
        ),
        # sv_pure 0: this server intentionally runs community maps and content.
        "sv_pure 0",
    )

    add(
        "rates (internet play)",
        "sv_minrate 30000",
        "sv_maxrate 0",  # 0 = unlimited; clients pick
        "sv_minupdaterate 33",
        "sv_maxupdaterate 66",
        "sv_mincmdrate 33",
        "sv_maxcmdrate 66",
        "sv_client_min_interp_ratio 1",
        "sv_client_max_interp_ratio 2",
        "sv_timeout 65",
    )

    add(
        "abuse limits",
        # A2S reflection/amplification against Source servers is a real problem once
        # the query port is exposed. These are per-IP and global query budgets.
        "sv_max_queries_sec 3",
        "sv_max_queries_sec_global 300",
        "sv_max_queries_window 30",
        "sv_enableoldqueries 0",  # HL1-style queries are only useful to amplifiers
        # RCON brute-force protection. The whitelist keeps the panel (loopback) from
        # ever locking itself out if it retries with a stale password.
        "sv_rcon_minfailures 3",
        "sv_rcon_maxfailures 5",
        "sv_rcon_minfailuretime 30",
        "sv_rcon_banpenalty 60",
        # srcds binds the RCON *TCP* socket to the primary interface address, not to
        # 0.0.0.0 like the UDP game socket, so the panel's connection arrives from the
        # Deck's LAN address rather than from loopback. Whitelisting that address stops
        # the panel from ever locking itself out with a stale password. (Passing
        # -ip 0.0.0.0 would make loopback work, but it also makes the server advertise
        # 0.0.0.0 as its SourceTV address, which breaks spectating.)
        f'sv_rcon_whitelist_address "{detect_server_host()}"',
        "sv_rcon_log 1",
        "sv_logbans 1",
    )

    add(
        "sourcetv",
        f'tv_name "{_q(cfg["tv_name"])}"',
        f'tv_title "{_q(cfg["tv_title"])}"',
        f"tv_delay {cfg['tv_delay']}",
        f"tv_maxclients {cfg['tv_maxclients']}",
        f'tv_password "{_q(cfg["tv_password"])}"',
        f"tv_autorecord {1 if cfg['tv_autorecord'] else 0}",
        "tv_transmitall 1",  # let spectators free-roam the whole map
        "tv_snapshotrate 32",
    )

    # Bot config depends on the engine. Botrix (64-bit) gets a command block persisted here
    # (it has no config-file persistence for quota/intelligence). hrcbot is a plugin
    # configured live by the panel and needs nothing in server.cfg. "off" gets nothing.
    if str(cfg.get("engine_mode", "64")) == "64" and cfg.get("bot_engine") == "botrix":
        try:
            from . import botrix

            add("botrix bots", *botrix.cfg_lines(cfg))
        except Exception:
            add("botrix bots", "// botrix module unavailable")

    add("mapcycle", 'mapcyclefile "mapcycle.txt"')

    add("logging", "sv_logfile 1", "sv_logecho 1", "log on")

    if cfg["extra_cvars"].strip():
        add("extra cvars (from the panel)", cfg["extra_cvars"].strip())

    lines.append("")
    text = "\n".join(lines)
    config._atomic_write(config.CFG_DIR / "server.cfg", text, mode=0o644)
    render_mapcycle(cfg)
    # The MOTD is read from cfg/motd.txt at map load, so regenerate it here — that way the
    # quote of the day rotates whenever the config is written.
    try:
        from . import messages

        messages.render_motd(cfg)
    except Exception:
        pass  # a broken MOTD must never stop the server from starting
    return config.CFG_DIR / "server.cfg"


def effective_mapcycle(cfg: dict | None = None) -> list[str]:
    """The rotation the server will actually use.

    An empty configured cycle means "everything installed" — that is what gets written to
    cfg/mapcycle.txt — so callers must not present an empty config as an empty rotation.
    """
    cfg = cfg or config.load()
    configured = list(cfg.get("mapcycle") or [])
    if configured:
        return configured
    return sorted(p.stem for p in config.MAPS_DIR.glob("*.bsp"))


def render_mapcycle(cfg: dict | None = None) -> Path:
    """Write cfg/mapcycle.txt.

    The engine looks for this under the *cfg* directory, not the game root — verified
    from the server's own startup log:
      Using map cycle file 'cfg/mapcycle_default.txt'. ('cfg/mapcycle.txt' was not found.)
    """
    cfg = cfg or config.load()
    cycle = effective_mapcycle(cfg)
    path = config.CFG_DIR / "mapcycle.txt"
    config._atomic_write(path, "\n".join(cycle) + "\n", mode=0o644)
    return path


def _q(value: str) -> str:
    """Make a value safe inside a quoted cvar argument."""
    return str(value).replace('"', "").replace("\n", " ").replace("\r", "")


# ------------------------------------------------------------------- inhibitor


def prune_game_logs(keep_days: int = 30) -> list[str]:
    """Delete old Source game logs.

    `log on` + `sv_logfile 1` makes the engine write hl2mp/logs/L<date><n>.log, one file
    per map change, and nothing ever removes them. They are small, but on a server that
    runs for months they accumulate without limit. The console itself lives in journald,
    which rotates on its own, so these files are only kept for future stats work.
    """
    import time as _time

    logs_dir = config.GAME_DIR / "logs"
    if not logs_dir.is_dir():
        return []
    cutoff = _time.time() - keep_days * 86400
    removed = []
    for path in logs_dir.glob("*.log"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path.name)
        except OSError:
            pass
    return removed


def sleep_inhibited() -> bool:
    return unit_state(INHIBIT_UNIT)["running"]


def set_sleep_inhibit(on: bool) -> bool:
    _systemctl("start" if on else "stop", INHIBIT_UNIT)
    time.sleep(0.2)
    return sleep_inhibited()

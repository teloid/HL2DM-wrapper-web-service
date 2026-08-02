"""Entry point: `python3 -m hl2dm_panel`.

Starts three listeners in one process:

* the panel API + UI on ``panel_port`` (LAN / ZeroTier only — do not port-forward);
* the FastDL static server on ``fastdl_port`` (the one port that faces the internet);
* background threads that poll the game server and follow its console.

Also usable as a small CLI so the desktop shortcut and the installer do not need to
duplicate any logic:

    python3 -m hl2dm_panel serve
    python3 -m hl2dm_panel toggle       # start if stopped, stop if running
    python3 -m hl2dm_panel status
    python3 -m hl2dm_panel render-cfg   # regenerate server.cfg + mapcycle + launch args
    python3 -m hl2dm_panel set-password NEWPASS
"""

from __future__ import annotations

import json
import signal
import sys
import threading
import time

from . import app, config, deck, fastdl, maps, server_ctl, state, visitors


def cmd_serve(_args: list[str]) -> int:
    cfg = config.load()
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Keep the files srcds reads in step with the config on every panel start, so a
    # config edited while the server was down is never silently ignored.
    server_ctl.render_server_cfg()
    server_ctl.write_launch_args()
    stale = maps.sweep_stale_uploads()
    if stale:
        print(f"[panel] removed {len(stale)} stale upload(s): {', '.join(stale)}", flush=True)
    old_logs = server_ctl.prune_game_logs()
    if old_logs:
        print(f"[panel] pruned {len(old_logs)} game log(s) older than 30 days", flush=True)
    # Recover playtime for players who visited before Steam ids were logged. Idempotent, so
    # it is safe on every start and keeps the visitor roll consistent with the event log.
    try:
        seeded = visitors.backfill_from_events()
        if seeded.get("legacy_players"):
            print(f"[panel] visitor roll: {seeded['legacy_players']} pre-tracking player(s)", flush=True)
    except Exception as exc:
        print(f"[panel] visitor backfill skipped: {exc}", flush=True)

    state.STORE.start()
    state.CONSOLE.start()

    panel_httpd = app.serve_forever(cfg["panel_bind"], cfg["panel_port"])
    print(
        f"[panel] UI      http://{_display_host(cfg['panel_bind'])}:{cfg['panel_port']}",
        flush=True,
    )

    fastdl_httpd = None
    if cfg["fastdl_enabled"]:
        fastdl_httpd = fastdl.serve_forever(cfg["fastdl_bind"], cfg["fastdl_port"])
        print(
            f"[panel] FastDL  http://{cfg['public_host']}:{cfg['fastdl_port']}/hl2mp"
            f"  (serving {config.GAME_DIR})",
            flush=True,
        )

    if config.get("auto_bz2"):
        queued = maps.compress_all_missing()
        if queued:
            print(f"[panel] packing {len(queued)} map(s) for FastDL in the background", flush=True)

    stop = threading.Event()

    def shutdown(_signum, _frame) -> None:
        print("[panel] shutting down", flush=True)
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        while not stop.wait(1.0):
            pass
    finally:
        state.STORE.stop()
        state.CONSOLE.stop()
        panel_httpd.shutdown()
        if fastdl_httpd is not None:
            fastdl_httpd.shutdown()
    return 0


def _display_host(bind: str) -> str:
    return "<deck-ip>" if bind in ("0.0.0.0", "::") else bind


def cmd_toggle(_args: list[str]) -> int:
    """What the desktop shortcut runs. Reports the outcome as a desktop notification."""
    was_running = server_ctl.unit_state()["running"]
    result = server_ctl.stop() if was_running else server_ctl.start()
    cfg = config.load()
    if was_running:
        deck.notify("HL2DM server stopped", "The server is now offline.")
        print("stopped")
    else:
        # Give srcds a moment to bind so the notification is not a lie.
        deadline = time.time() + 25
        while time.time() < deadline:
            time.sleep(1.5)
            if server_ctl.unit_state()["running"]:
                break
        deck.notify(
            "HL2DM server started",
            f"connect {cfg['public_host']}:{cfg['game_port']}\n"
            f"Panel: http://localhost:{cfg['panel_port']}",
        )
        print("started")
    print(json.dumps(result, indent=2))
    return 0


def cmd_status(_args: list[str]) -> int:
    snap = state.public_snapshot(state.STORE.snapshot())
    unit = server_ctl.unit_state()
    print(json.dumps({"unit": unit, "panel_view": snap}, indent=2, default=str))
    return 0


def cmd_render_cfg(_args: list[str]) -> int:
    cfg_path = server_ctl.render_server_cfg()
    args_path = server_ctl.write_launch_args()
    print(f"wrote {cfg_path}")
    print(f"wrote {config.CFG_DIR / 'mapcycle.txt'}")
    print(f"wrote {args_path}")
    print("launch args:", " ".join(server_ctl.build_launch_args()))
    return 0


def cmd_set_password(args: list[str]) -> int:
    if not args:
        print("usage: set-password <new password>", file=sys.stderr)
        return 2
    config.set_panel_password(args[0])
    print("panel password updated")
    return 0


def cmd_secrets(_args: list[str]) -> int:
    cfg = config.load()
    print(f"rcon_password  {cfg['rcon_password']}")
    print(f"panel password {'set' if cfg['panel_password_hash'] else 'NOT SET (first run will ask)'}")
    return 0


COMMANDS = {
    "serve": cmd_serve,
    "toggle": cmd_toggle,
    "status": cmd_status,
    "render-cfg": cmd_render_cfg,
    "set-password": cmd_set_password,
    "secrets": cmd_secrets,
}


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "serve"
    handler = COMMANDS.get(command)
    if handler is None:
        print(f"unknown command {command!r}", file=sys.stderr)
        print("available:", ", ".join(sorted(COMMANDS)), file=sys.stderr)
        return 2
    return handler(argv[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv))

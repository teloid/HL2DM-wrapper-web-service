"""Steam Deck hardware controls: backlight, display power, sleep inhibit, notifications.

All of this works as the unprivileged ``deck`` user — no sudo anywhere:

* ``/sys/class/backlight/amdgpu_bl0/brightness`` is mode 0664 root:deck and ``deck`` is
  in the ``deck`` group, so a plain file write works. SteamOS sets those permissions
  itself, so it survives OS updates.
* The graphical session is **Wayland** (verified: ``loginctl show-session 5 -p Type`` →
  ``wayland``), so ``xset dpms`` is useless here. ``kscreen-doctor --dpms off`` is the
  working path, and it needs ``WAYLAND_DISPLAY`` pointed at the session's socket
  because a systemd --user service does not inherit it.
* Sleep inhibit is a tiny user unit holding a ``systemd-inhibit`` lock, so the panel can
  toggle it without touching KDE's power settings.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

BACKLIGHT = Path("/sys/class/backlight/amdgpu_bl0")
BRIGHTNESS = BACKLIGHT / "brightness"
MAX_BRIGHTNESS = BACKLIGHT / "max_brightness"

# A systemd --user service starts with almost no session environment. kscreen-doctor
# and notify-send both need to find the session bus and the compositor.
_SESSION_ENV = {
    "WAYLAND_DISPLAY": os.environ.get("WAYLAND_DISPLAY", "wayland-0"),
    "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
    "DISPLAY": os.environ.get("DISPLAY", ":0"),
}


def _env() -> dict:
    env = dict(os.environ)
    env.update(_SESSION_ENV)
    env["DBUS_SESSION_BUS_ADDRESS"] = env.get(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path={_SESSION_ENV['XDG_RUNTIME_DIR']}/bus"
    )
    return env


# ------------------------------------------------------------------- brightness


def brightness() -> dict:
    """Current backlight level, as raw value and percent."""
    try:
        raw = int(BRIGHTNESS.read_text().strip())
        maximum = int(MAX_BRIGHTNESS.read_text().strip())
    except (OSError, ValueError) as exc:
        return {"available": False, "error": str(exc)}
    return {
        "available": True,
        "raw": raw,
        "max": maximum,
        "percent": round(raw / maximum * 100) if maximum else 0,
        "writable": os.access(BRIGHTNESS, os.W_OK),
    }


def set_brightness(percent: float) -> dict:
    """Set the backlight as a percentage of maximum.

    Clamped to 0..100. 0 is the panel's dimmest, which on this hardware is not fully
    off — use ``display_off()`` for a real blank.
    """
    info = brightness()
    if not info["available"]:
        raise RuntimeError("backlight not available: " + info.get("error", "unknown"))
    percent = max(0.0, min(100.0, float(percent)))
    raw = int(round(info["max"] * percent / 100))
    try:
        BRIGHTNESS.write_text(str(raw))
    except OSError as exc:
        raise RuntimeError(f"cannot write brightness (permissions changed?): {exc}") from exc
    return brightness()


# ---------------------------------------------------------------- display power


def _kscreen(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["kscreen-doctor", *args],
        capture_output=True,
        text=True,
        env=_env(),
        timeout=15,
    )


def display_off() -> dict:
    """Blank the screen for real. The server keeps running; only the panel sleeps."""
    res = _kscreen("--dpms", "off")
    return {"ok": res.returncode == 0, "output": (res.stdout + res.stderr).strip()[:400]}


def display_on() -> dict:
    res = _kscreen("--dpms", "on")
    return {"ok": res.returncode == 0, "output": (res.stdout + res.stderr).strip()[:400]}


def display_state() -> dict:
    """Best-effort read of the output state. kscreen-doctor has no dpms *query*, so
    this reports whether the output is enabled plus the current backlight level."""
    res = _kscreen("-o")
    enabled = "enabled" in res.stdout
    return {"enabled": enabled, "brightness": brightness()}


# ------------------------------------------------------------------ notification


def notify(title: str, body: str = "", urgency: str = "normal") -> bool:
    """Desktop notification, used by the desktop shortcut to report what it did."""
    try:
        res = subprocess.run(
            [
                "notify-send",
                "-a",
                "HL2DM Server",
                "-u",
                urgency,
                "-i",
                "applications-games",
                title,
                body,
            ],
            capture_output=True,
            env=_env(),
            timeout=10,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ------------------------------------------------------------------- system info


def deck_status() -> dict:
    """Temperature, load, memory, uptime and network — the "is the Deck OK" panel."""
    out: dict = {"brightness": brightness()}
    try:
        out["loadavg"] = [round(v, 2) for v in os.getloadavg()]
    except OSError:
        out["loadavg"] = None
    try:
        with open("/proc/uptime") as fh:
            out["uptime_s"] = int(float(fh.read().split()[0]))
    except OSError:
        out["uptime_s"] = None
    out["mem"] = _meminfo()
    out["temps"] = _temps()
    out["net"] = _net()
    out["disk"] = _disk()
    return out


def _meminfo() -> dict:
    fields = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    fields[key] = int(rest.split()[0]) * 1024
    except OSError:
        return {}
    total = fields.get("MemTotal", 0)
    avail = fields.get("MemAvailable", 0)
    return {"total": total, "available": avail, "used_percent": round((total - avail) / total * 100) if total else 0}


def _temps() -> dict:
    """APU temperature, so a 24/7 server is visibly not cooking the Deck."""
    temps = {}
    for zone in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            name = (zone / "name").read_text().strip()
        except OSError:
            continue
        if name not in ("k10temp", "amdgpu", "steamdeck_hwmon"):
            continue
        for inp in sorted(zone.glob("temp*_input")):
            try:
                temps[f"{name}:{inp.stem}"] = round(int(inp.read_text().strip()) / 1000, 1)
            except (OSError, ValueError):
                pass
    return temps


def _net() -> dict:
    """Which interface is carrying traffic — WiFi vs the USB-C dock's ethernet."""
    out = {}
    for iface in sorted(Path("/sys/class/net").iterdir()):
        name = iface.name
        if name == "lo":
            continue
        try:
            operstate = (iface / "operstate").read_text().strip()
        except OSError:
            continue
        if operstate != "up":
            continue
        entry = {"state": operstate}
        try:
            entry["speed_mbit"] = int((iface / "speed").read_text().strip())
        except (OSError, ValueError):
            pass
        out[name] = entry
    return out


def _disk() -> dict:
    try:
        stat = os.statvfs(str(Path.home()))
    except OSError:
        return {}
    total = stat.f_blocks * stat.f_frsize
    free = stat.f_bavail * stat.f_frsize
    return {"total": total, "free": free, "used_percent": round((total - free) / total * 100) if total else 0}

"""Map inventory, uploads, and bz2 packing for FastDL.

Design decision, verified on the real server rather than assumed:

* Extra maps live in exactly ONE place: ``hl2mp/maps/``. There is no second "extra
  maps" folder to keep in sync, and the FastDL HTTP server serves that same directory
  directly, so a map exists once on disk and is both playable and downloadable.
* ``hl2mp/custom/<addon>/maps/`` also works (the engine mounts every subfolder of
  custom/ as a search path at boot) but it buys nothing here and needs a restart to be
  picked up, so the panel does not use it.
* A .bsp dropped into maps/ is immediately playable with ``changelevel`` — no restart.
  Only the engine's own ``maps *`` listing is cached from boot, which does not matter
  because the panel lists maps by scanning the directory itself.

bz2: the engine's HTTP downloader asks for ``<sv_downloadurl>/maps/<name>.bsp.bz2``
before falling back to the plain ``.bsp``. Stock maps here are 13-32 MB and compress
well, so the panel keeps a .bsp.bz2 beside each map. Compression happens once, in a
background thread, and is skipped if an up-to-date .bz2 already exists.
"""

from __future__ import annotations

import bz2
import os
import re
import shutil
import struct
import threading
import time
from pathlib import Path

from . import config

# A map name has to survive being pasted into a console command and a URL path.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}$")
BSP_MAGIC = b"VBSP"
# Every stock HL2DM map on this install is BSP version 20 (checked: dm_lockdown,
# dm_overwatch, halls3). 19 is the older Source 2006/2007 format the engine also reads.
# Anything else — a CS:GO v21, a Portal 2 v21+ — loads as a black screen or not at all, so
# it is better rejected at upload than debugged later.
BSP_VERSIONS = {19, 20}
UPLOAD_SUFFIX = ".part"

_bz2_lock = threading.Lock()
_bz2_queue: set[str] = set()
_bz2_pending: list[str] = []
_bz2_state: dict[str, bool] = {"running": False}


class MapError(Exception):
    pass


def validate_name(name: str) -> str:
    """Normalise and hard-validate a map name. Rejects path traversal outright."""
    name = (name or "").strip()
    if name.lower().endswith(".bsp"):
        name = name[:-4]
    if not SAFE_NAME.match(name) or ".." in name:
        raise MapError(f"unsafe map name: {name!r}")
    return name


def bsp_path(name: str) -> Path:
    return config.MAPS_DIR / (validate_name(name) + ".bsp")


def bz2_path(name: str) -> Path:
    return config.MAPS_DIR / (validate_name(name) + ".bsp.bz2")


# ------------------------------------------------------------------- inventory


def inventory() -> list[dict]:
    """Every installed map with the facts the UI needs, cheapest-first."""
    config.MAPS_DIR.mkdir(parents=True, exist_ok=True)
    cfg = config.load()
    # An empty configured cycle means "cycle through everything installed" — that is what
    # render_mapcycle() writes — so report every map as in-cycle rather than none.
    configured = cfg.get("mapcycle") or []
    cycle = set(configured)
    cycle_is_all = not configured
    # A map is "bot-ready" if Botrix has a waypoint graph for it (.way). Botrix also
    # auto-generates one on load for maps it lacks, so this is advisory, not a blocker.
    wp_dir = config.GAME_DIR / "addons" / "botrix" / "waypoints"
    waypointed = {p.stem for p in wp_dir.glob("*.way")} if wp_dir.is_dir() else set()
    out = []
    for bsp in sorted(config.MAPS_DIR.glob("*.bsp")):
        name = bsp.stem
        try:
            validate_name(name)
        except MapError:
            continue  # a weirdly-named file on disk should not break the listing
        stat = bsp.stat()
        packed = bz2_path(name)
        out.append(
            {
                "name": name,
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
                "has_bz2": packed.exists(),
                "bz2_size": packed.stat().st_size if packed.exists() else 0,
                "bz2_stale": packed.exists() and packed.stat().st_mtime < stat.st_mtime,
                "bz2_pending": name in _bz2_queue,
                "in_cycle": cycle_is_all or name in cycle,
                "stock": name in STOCK_MAPS,
                "has_waypoints": name in waypointed,
            }
        )
    return out


STOCK_MAPS = {
    "dm_lockdown",
    "dm_overwatch",
    "dm_powerhouse",
    "dm_resistance",
    "dm_runoff",
    "dm_steamlab",
    "dm_underpass",
    "halls3",
}


def delete_map(name: str) -> dict:
    """Remove a map and its derived files. Stock maps are protected."""
    name = validate_name(name)
    if name in STOCK_MAPS:
        raise MapError(f"{name} ships with the game and cannot be deleted here")
    removed = []
    for path in (bsp_path(name), bz2_path(name)):
        if path.exists():
            path.unlink()
            removed.append(path.name)
    if not removed:
        raise MapError(f"{name} is not installed")
    # Drop it from the cycle too, otherwise the server tries to load a missing map.
    cfg = config.load()
    cycle = [m for m in (cfg.get("mapcycle") or []) if m != name]
    if cycle != (cfg.get("mapcycle") or []):
        config.save({"mapcycle": cycle})
    # Updating config.json is not enough: the engine reads cfg/mapcycle.txt, so without
    # rewriting that file the deleted map stays in the rotation and the server fails to
    # load it at the next map change.
    from . import server_ctl

    server_ctl.render_mapcycle()
    return {"removed": removed}


# --------------------------------------------------------------------- uploads

# Maps run to tens of megabytes, so the browser sends the file in slices to a plain
# PUT endpoint and the panel appends each slice to a .part file. That keeps memory flat,
# survives a dropped connection (the client can ask how many bytes landed and resume),
# and avoids multipart parsing entirely — which matters because Python 3.13 removed the
# cgi module that used to do it.


def upload_target(name: str) -> Path:
    return config.MAPS_DIR / (validate_name(name) + ".bsp" + UPLOAD_SUFFIX)


def upload_offset(name: str) -> int:
    part = upload_target(name)
    return part.stat().st_size if part.exists() else 0


def upload_begin(name: str, total_size: int, overwrite: bool = False, resume: bool = True) -> dict:
    """Start (or resume) an upload and report the byte offset to continue from.

    Resuming is the whole point of the .part file: truncating it here unconditionally meant
    a reloaded page or a re-dragged file always started from zero, so a 200 MB map that
    failed at 90% had to be sent again in full. Pass ``resume=False`` to force a fresh
    start.
    """
    name = validate_name(name)
    final = bsp_path(name)
    if final.exists() and not overwrite:
        raise MapError(f"{name} already exists")
    free = shutil.disk_usage(config.MAPS_DIR).free
    part = upload_target(name)
    existing = part.stat().st_size if part.exists() else 0
    if total_size + (256 << 20) > free + existing:
        raise MapError(f"not enough free space ({free >> 20} MB left)")
    part.parent.mkdir(parents=True, exist_ok=True)
    if resume and 0 < existing <= total_size:
        return {"name": name, "offset": existing, "resumed": True}
    part.write_bytes(b"")
    return {"name": name, "offset": 0, "resumed": False}


def upload_chunk(name: str, offset: int, stream, length: int) -> dict:
    """Append ``length`` bytes read from ``stream`` at ``offset``.

    ``offset`` is checked against the file's real size so a retried or out-of-order
    slice can never interleave and silently corrupt the map.
    """
    name = validate_name(name)
    part = upload_target(name)
    if not part.exists():
        raise MapError("upload was not started (or has expired)")
    have = part.stat().st_size
    if offset != have:
        # Idempotent retry of an already-stored slice: accept and discard.
        if offset < have and offset + length <= have:
            _drain(stream, length)
            return {"offset": have, "duplicate": True}
        raise MapError(f"offset mismatch: server has {have}, client sent {offset}")
    remaining = length
    with open(part, "ab") as fh:
        while remaining > 0:
            chunk = stream.read(min(1 << 20, remaining))
            if not chunk:
                break
            fh.write(chunk)
            remaining -= len(chunk)
    return {"offset": part.stat().st_size}


def _drain(stream, length: int) -> None:
    remaining = length
    while remaining > 0:
        chunk = stream.read(min(1 << 20, remaining))
        if not chunk:
            return
        remaining -= len(chunk)


def upload_finish(name: str, expected_size: int | None = None) -> dict:
    """Validate the completed upload and move it into place."""
    name = validate_name(name)
    part = upload_target(name)
    if not part.exists():
        raise MapError("upload was not started")
    size = part.stat().st_size
    if expected_size is not None and size != expected_size:
        part.unlink()
        raise MapError(f"size mismatch: got {size}, expected {expected_size}")
    with open(part, "rb") as fh:
        head = fh.read(8)
    if head[:4] != BSP_MAGIC:
        part.unlink()
        raise MapError("not a Source .bsp file (missing VBSP header)")
    version = struct.unpack("<i", head[4:8])[0] if len(head) >= 8 else 0
    if version not in BSP_VERSIONS:
        part.unlink()
        raise MapError(
            f"BSP version {version} is not loadable by HL2DM (needs "
            f"{' or '.join(str(v) for v in sorted(BSP_VERSIONS))}). "
            "This map was probably built for a different Source game."
        )
    final = bsp_path(name)
    os.replace(part, final)
    os.chmod(final, 0o644)
    if config.get("auto_bz2"):
        queue_bz2(name)
    return {"name": name, "size": size, "bsp_version": version}


def upload_abort(name: str) -> dict:
    part = upload_target(name)
    if part.exists():
        part.unlink()
    return {"aborted": validate_name(name)}


def sweep_stale_uploads(max_age_hours: float = 24.0) -> list[str]:
    """Delete abandoned .part files so a failed upload cannot eat the disk forever."""
    cutoff = time.time() - max_age_hours * 3600
    killed = []
    for part in config.MAPS_DIR.glob("*" + UPLOAD_SUFFIX):
        try:
            if part.stat().st_mtime < cutoff:
                part.unlink()
                killed.append(part.name)
        except OSError:
            pass
    return killed


# ----------------------------------------------------------------- bz2 for fastdl


def queue_bz2(name: str) -> None:
    """Queue a map for bz2 packing.

    Compression is serialised through a single worker. Level-9 bz2 on a 32 MB map is
    seconds of solid CPU, and the previous one-thread-per-map version meant
    ``compress_all_missing()`` started eight of them at once — on a Deck that is also
    running a game server, which is exactly when it would be noticed.
    """
    name = validate_name(name)
    with _bz2_lock:
        if name in _bz2_queue:
            return
        _bz2_queue.add(name)
        _bz2_pending.append(name)
        already_running = _bz2_state["running"]
        _bz2_state["running"] = True
    if not already_running:
        threading.Thread(target=_compress_worker, name="bz2", daemon=True).start()


def _compress_worker() -> None:
    while True:
        with _bz2_lock:
            if not _bz2_pending:
                _bz2_state["running"] = False
                return
            name = _bz2_pending.pop(0)
        try:
            compress(name)
        except Exception:
            pass
        finally:
            with _bz2_lock:
                _bz2_queue.discard(name)


def compress(name: str) -> dict:
    """Write <name>.bsp.bz2 next to the map. Streams, so memory stays flat."""
    name = validate_name(name)
    src = bsp_path(name)
    if not src.exists():
        raise MapError(f"{name} is not installed")
    dst = bz2_path(name)
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return {"name": name, "skipped": True, "size": dst.stat().st_size}
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    started = time.time()
    # Level 9 costs a little CPU once and saves bandwidth on every client download.
    compressor = bz2.BZ2Compressor(9)
    with open(src, "rb") as fin, open(tmp, "wb") as fout:
        while True:
            chunk = fin.read(4 << 20)
            if not chunk:
                break
            fout.write(compressor.compress(chunk))
        fout.write(compressor.flush())
    os.replace(tmp, dst)
    os.chmod(dst, 0o644)
    return {
        "name": name,
        "size": dst.stat().st_size,
        "ratio": round(dst.stat().st_size / max(1, src.stat().st_size), 3),
        "seconds": round(time.time() - started, 1),
    }


def compress_all_missing() -> list[str]:
    queued = []
    for entry in inventory():
        if not entry["has_bz2"] or entry["bz2_stale"]:
            queue_bz2(entry["name"])
            queued.append(entry["name"])
    return queued

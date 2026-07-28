"""FastDL: the one HTTP service that is deliberately exposed to the internet.

It serves the game directory read-only so clients missing a custom map can pull it over
HTTP instead of the engine's slow UDP fallback. ``sv_downloadurl`` points at
``http://<host>:<port>/hl2mp``, and paths below that mirror the game directory — so a
client needing ``maps/dm_foo.bsp`` fetches ``/hl2mp/maps/dm_foo.bsp``. That means the
served directory *is* ``hl2mp/``: one copy of every map on disk, no sync step.

Because this port faces the internet it is written defensively rather than with
SimpleHTTPRequestHandler, which does directory listings and resolves paths in ways that
are easy to get subtly wrong:

* only GET and HEAD;
* only the subdirectories a client can legitimately need;
* only known content extensions — never .cfg, .so, .vdf, .txt, .log or anything else
  that could leak the RCON password or a plugin config;
* every resolved path re-checked to be inside the game dir after symlink resolution;
* no directory listings anywhere.
"""

from __future__ import annotations

import os
import posixpath
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config

# Only these top-level game subdirectories are reachable. maps/ is the point of the
# whole thing; the others exist because a custom map can reference custom content.
ALLOWED_ROOTS = ("maps", "materials", "models", "sound", "particles", "resource/overviews")

# Extension allow-list. Note .bz2 is handled by stripping it and re-checking the stem,
# so maps/foo.bsp.bz2 is allowed but cfg/server.cfg.bz2 would not be.
ALLOWED_EXTS = {
    ".bsp",
    ".nav",
    ".ain",
    ".vmt",
    ".vtf",
    ".mdl",
    ".vvd",
    ".vtx",
    ".phy",
    ".ani",
    ".wav",
    ".mp3",
    ".pcf",
    ".vbsp",
    ".png",
    ".jpg",
}

CONTENT_TYPES = {
    ".bz2": "application/x-bzip2",
    ".bsp": "application/octet-stream",
    ".png": "image/png",
    ".jpg": "image/jpeg",
}

CHUNK = 1 << 18  # 256 KiB: big enough to keep the disk busy, small enough to stay cheap

# ThreadingHTTPServer spawns a thread per connection with no upper bound, which on an
# internet-facing port is a free denial-of-service: a few hundred slow connections would
# exhaust memory on a Deck that is also running a game server. A home uplink cannot
# usefully serve more than a handful of 20 MB maps at once anyway, so cap it and answer
# 503 beyond that rather than falling over.
MAX_CONCURRENT = 12
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)


class Stats:
    """Download counters, surfaced in the panel so the owner can see FastDL working."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.bytes_sent = 0
        self.hits: dict[str, int] = {}
        self.denied = 0
        self.recent: list[dict] = []

    def record(self, path: str, sent: int, client: str, status: int) -> None:
        with self._lock:
            self.requests += 1
            self.bytes_sent += sent
            self.hits[path] = self.hits.get(path, 0) + 1
            self.recent.append(
                {"path": path, "bytes": sent, "client": client, "status": status, "ts": int(time.time())}
            )
            del self.recent[:-100]

    def record_denied(self) -> None:
        with self._lock:
            self.denied += 1

    def snapshot(self) -> dict:
        with self._lock:
            top = sorted(self.hits.items(), key=lambda kv: -kv[1])[:15]
            return {
                "requests": self.requests,
                "bytes_sent": self.bytes_sent,
                "denied": self.denied,
                "top": [{"path": p, "count": c} for p, c in top],
                "recent": list(reversed(self.recent[-25:])),
            }


STATS = Stats()


def _resolve(url_path: str) -> Path | None:
    """Map a URL path to a real file, or None if it is not allowed.

    Returns None rather than raising so every rejection reason produces the same
    404 — a probe should not be able to tell "denied" from "absent".
    """
    path = urllib.parse.unquote(url_path.split("?", 1)[0].split("#", 1)[0])
    # Reject control characters, NUL above all. unquote turns %00 into a real NUL, which
    # normpath and the extension allow-list both happily carry through — and then open()
    # raises ValueError, so a probe gets a 500 traceback instead of a 404. Backslashes go
    # too: they are not path separators here, so a name containing one is never legitimate.
    if any(ch in path for ch in ("\x00", "\\")) or any(ord(ch) < 0x20 for ch in path):
        return None
    # Collapse . and .. segments before any filesystem contact.
    path = posixpath.normpath(path)
    if not path.startswith("/hl2mp/"):
        return None
    rel = path[len("/hl2mp/") :]
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    if not any(rel == root or rel.startswith(root + "/") for root in ALLOWED_ROOTS):
        return None

    stem = rel[:-4] if rel.endswith(".bz2") else rel
    if os.path.splitext(stem)[1].lower() not in ALLOWED_EXTS:
        return None

    game_dir = config.GAME_DIR.resolve()
    try:
        target = (game_dir / rel).resolve()
    except OSError:
        return None
    # Re-check containment *after* resolution so a symlink cannot escape the game dir.
    if not target.is_relative_to(game_dir):
        return None
    if not target.is_file():
        return None
    return target


class FastDLHandler(BaseHTTPRequestHandler):
    server_version = "hl2dm-fastdl/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Without a socket timeout, a client that opens a connection and never finishes sending
    # its request line ties up a thread forever. On an internet-facing port that is a
    # trivial denial of service: a few hundred idle sockets and the Deck is out of threads.
    # BaseHTTPRequestHandler honours this when it sets up rfile/wfile.
    timeout = 30

    # ------------------------------------------------------------------ methods

    def do_GET(self) -> None:
        self._guarded(body=True)

    def do_HEAD(self) -> None:
        self._guarded(body=False)

    def _guarded(self, body: bool) -> None:
        if not _slots.acquire(blocking=False):
            STATS.record_denied()
            self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True
            return
        try:
            self._serve(body=body)
        finally:
            _slots.release()

    def _serve(self, body: bool) -> None:
        if self.path in ("/", "/index.html"):
            return self._status_page(body)

        target = _resolve(self.path)
        if target is None:
            STATS.record_denied()
            return self._error(HTTPStatus.NOT_FOUND, body)

        try:
            size = target.stat().st_size
        except OSError:
            return self._error(HTTPStatus.NOT_FOUND, body)

        start, end = 0, size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header:
            parsed = _parse_range(range_header, size)
            if parsed is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        ext = os.path.splitext(target.name)[1].lower()
        self.send_response(status)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", self.date_time_string(int(target.stat().st_mtime)))
        self.send_header("Cache-Control", "public, max-age=86400")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        sent = 0
        if body:
            try:
                with open(target, "rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(CHUNK, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                        sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                # A client that changes its mind mid-download is completely normal.
                pass
        STATS.record(self.path, sent, self.client_address[0], int(status))

    # ------------------------------------------------------------------ helpers

    def _status_page(self, body: bool) -> None:
        cfg = config.load()
        count = len(list(config.MAPS_DIR.glob("*.bsp")))
        text = (
            f"{cfg['hostname']} - FastDL\n"
            f"{count} maps available\n"
            f"sv_downloadurl http://{cfg['public_host']}:{cfg['fastdl_port']}/hl2mp\n"
        ).encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        if body:
            self.wfile.write(text)

    def _error(self, status: HTTPStatus, body: bool) -> None:
        payload = b"not found\n"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if body:
            self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:
        # Counted in STATS instead; an internet-facing port would otherwise flood
        # journald with scanner noise.
        pass


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """Single-range only — that is all the engine and every browser actually send."""
    if not header.startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    first, _, last = spec.partition("-")
    try:
        if not first:
            if not last:
                return None
            length = int(last)
            if length <= 0:
                return None
            return max(0, size - length), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start > end or start >= size:
        return None
    return start, min(end, size - 1)


class _FastDLServer(ThreadingHTTPServer):
    daemon_threads = True
    # Keep the accept backlog modest: this port is public and a huge queue only helps a
    # flood look successful for longer.
    request_queue_size = 32

    def handle_error(self, request, client_address) -> None:
        # A dropped mid-download connection is routine here; do not spew tracebacks into
        # journald for it.
        pass


def serve_forever(bind: str, port: int) -> ThreadingHTTPServer:
    httpd = _FastDLServer((bind, port), FastDLHandler)
    thread = threading.Thread(target=httpd.serve_forever, name="fastdl", daemon=True)
    thread.start()
    return httpd

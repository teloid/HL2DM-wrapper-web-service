"""Source RCON client — pure stdlib, no dependencies.

Protocol (Valve "Source RCON"), all little-endian:

    int32 size      # byte count of everything AFTER this field
    int32 id        # caller-chosen request id, echoed back
    int32 type      # see below
    ascii body      # NUL-terminated
    byte  0x00      # second terminator (the empty "string2" field)

    type: 3 = SERVERDATA_AUTH            (client -> server, body = password)
          2 = SERVERDATA_EXECCOMMAND     (client -> server, body = command)
          2 = SERVERDATA_AUTH_RESPONSE   (server -> client, id == -1 means BAD PASSWORD)
          0 = SERVERDATA_RESPONSE_VALUE  (server -> client, command output)

Two quirks this implementation handles, both of which bite naive clients:

1. After an AUTH packet, srcds sends an *empty* SERVERDATA_RESPONSE_VALUE (type 0)
   immediately before the real SERVERDATA_AUTH_RESPONSE (type 2). Reading only one
   packet makes auth look like it failed.

2. Responses longer than 4096 bytes are split across several type-0 packets with no
   "last packet" marker. The standard workaround: right after the real command, send
   a second EXECCOMMAND with an empty body and a different id. srcds answers that one
   with a known sentinel, so everything received before the sentinel belongs to the
   real command. (Some engine builds answer an empty command with a fixed
   "Unknown command" style body; we key off the *id*, not the body, so it is robust.)
"""

from __future__ import annotations

import errno
import socket
import struct
import threading

SERVERDATA_RESPONSE_VALUE = 0
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_AUTH = 3

_HEADER = struct.Struct("<iii")
MAX_BODY = 4096


class RconError(Exception):
    """Any RCON failure the caller can act on."""


class RconAuthError(RconError):
    """Wrong rcon_password, or the server banned us for failed attempts."""


class Rcon:
    """One short-lived, synchronous RCON connection.

    Not thread-safe on its own; ``RconPool`` below serialises access.

    Typical use::

        with Rcon("127.0.0.1", 27015, "secret") as r:
            print(r.command("status"))
    """

    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0):
        self.host = host
        self.port = port
        self.password = password
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._id = 0

    # ---------------------------------------------------------------- lifecycle

    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), self.timeout)
        except OSError as exc:
            raise RconError(f"cannot reach {self.host}:{self.port}: {exc}") from exc
        sock.settimeout(self.timeout)
        # Command/response is request-reply; Nagle only adds latency here.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        try:
            self._authenticate()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "Rcon":
        self.connect()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # ------------------------------------------------------------------ public

    def command(self, cmd: str) -> str:
        """Run one console command and return its (possibly multi-packet) output."""
        if self._sock is None:
            self.connect()
        req_id = self._next_id()
        sentinel_id = self._next_id()
        self._send(req_id, SERVERDATA_EXECCOMMAND, cmd)
        # Empty follow-up command: its reply marks the end of the real reply.
        self._send(sentinel_id, SERVERDATA_EXECCOMMAND, "")

        chunks: list[str] = []
        while True:
            pkt_id, pkt_type, body = self._recv()
            if pkt_id == sentinel_id:
                break
            if pkt_id == -1:
                raise RconAuthError("server dropped us to unauthenticated state")
            if pkt_type != SERVERDATA_RESPONSE_VALUE:
                # Nothing else is expected mid-command; ignore rather than abort.
                continue
            chunks.append(body)
        return "".join(chunks)

    # ----------------------------------------------------------------- internal

    def _next_id(self) -> int:
        self._id = (self._id + 1) & 0x7FFFFFFF
        return self._id

    def _authenticate(self) -> None:
        auth_id = self._next_id()
        self._send(auth_id, SERVERDATA_AUTH, self.password)
        # Quirk 1: skip the empty type-0 packet(s) until the real AUTH_RESPONSE.
        for _ in range(4):
            pkt_id, pkt_type, _body = self._recv()
            if pkt_type == SERVERDATA_RESPONSE_VALUE:
                continue
            if pkt_type == SERVERDATA_AUTH_RESPONSE:
                if pkt_id == -1:
                    raise RconAuthError("rcon_password rejected")
                if pkt_id != auth_id:
                    raise RconError(f"auth id mismatch: sent {auth_id}, got {pkt_id}")
                return
        raise RconError("no SERVERDATA_AUTH_RESPONSE from server")

    def _send(self, pkt_id: int, pkt_type: int, body: str) -> None:
        assert self._sock is not None
        raw = body.encode("utf-8", "replace")
        if len(raw) > MAX_BODY:
            raise RconError(f"command too long ({len(raw)} > {MAX_BODY} bytes)")
        payload = _HEADER.pack(len(raw) + 10, pkt_id, pkt_type) + raw + b"\x00\x00"
        try:
            self._sock.sendall(payload)
        except OSError as exc:
            self.close()
            raise RconError(f"send failed: {exc}") from exc

    def _recv(self) -> tuple[int, int, str]:
        size_bytes = self._recv_exactly(4)
        (size,) = struct.unpack("<i", size_bytes)
        if not 10 <= size <= MAX_BODY + 16:
            raise RconError(f"implausible packet size {size}")
        rest = self._recv_exactly(size)
        pkt_id, pkt_type = struct.unpack("<ii", rest[:8])
        # rest[-2:] is the double NUL terminator.
        body = rest[8:-2].decode("utf-8", "replace")
        return pkt_id, pkt_type, body

    def _recv_exactly(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self._sock.recv(n - len(buf))
            except socket.timeout as exc:
                raise RconError("timed out waiting for server") from exc
            except OSError as exc:
                if exc.errno == errno.ECONNRESET:
                    raise RconError("server closed the connection (banned?)") from exc
                raise RconError(f"recv failed: {exc}") from exc
            if not chunk:
                raise RconError("server closed the connection")
            buf += chunk
        return bytes(buf)


class RconPool:
    """Keeps one authenticated connection alive and reconnects on failure.

    srcds tolerates a long-lived RCON connection, and reconnecting per command is
    both slow and risky: repeated auth attempts can trip sv_rcon_maxfailures and
    get the panel's own IP banned. So: hold the socket, serialise with a lock, and
    retry once on a transport error (which is what a server restart looks like).
    """

    def __init__(self, host: str, port: int, password: str, timeout: float = 5.0):
        self._lock = threading.Lock()
        self._rcon = Rcon(host, port, password, timeout)

    def update_credentials(self, host: str, port: int, password: str) -> None:
        with self._lock:
            self._rcon.close()
            self._rcon.host, self._rcon.port = host, port
            self._rcon.password = password

    # Commands whose effect is visible to players, so re-running one after a timeout is
    # worse than reporting the failure: a retried `changelevel` reloads the map twice and
    # a retried `say` posts the message twice.
    _UNSAFE_TO_RETRY = ("changelevel", "map ", "say", "kick", "ban", "quit", "restart", "botrix bot add")

    def command(self, cmd: str) -> str:
        with self._lock:
            try:
                return self._rcon.command(cmd)
            except RconAuthError:
                raise  # a bad password will not fix itself; do not retry and risk a ban
            except RconError:
                # The connection is dead either way, so drop it. Whether to replay the
                # command depends on whether doing it twice would be noticed.
                self._rcon.close()
                lowered = cmd.strip().lower()
                if any(lowered.startswith(prefix) for prefix in self._UNSAFE_TO_RETRY):
                    raise
                return self._rcon.command(cmd)

    def close(self) -> None:
        with self._lock:
            self._rcon.close()

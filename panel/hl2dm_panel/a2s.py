"""A2S server-query client (UDP) — pure stdlib.

Used instead of RCON wherever possible: it is read-only, cheap, and works even when
the RCON password is wrong. A2S gives us hostname/map/playercount plus the player
list with scores and connect times, which is everything the dashboard needs.

Wire format, all little-endian, single-packet case:

    int32  -1  (0xFFFFFFFF)   "this is a whole packet"
    byte   header             request or response kind
    ...    payload

Split (multi-packet) responses, which A2S_RULES routinely needs:

    int32  -2  (0xFFFFFFFE)
    int32  id                 MSB set => payload is bz2-compressed
    byte   total              number of packets
    byte   number             0-based index of this packet
    int16  splitsize
    [if compressed and number == 0]  int32 decompressed_size, int32 crc32
    ...    payload fragment

The 2020 anti-reflection change: servers answer a bare A2S_INFO/PLAYER/RULES with
S2C_CHALLENGE (0x41) + int32 challenge, which must be echoed in a resent request.
A2S_INFO appends the challenge to the "Source Engine Query" payload; A2S_PLAYER and
A2S_RULES carry it in place of their initial -1 challenge field.
"""

from __future__ import annotations

import bz2
import socket
import struct
import zlib

# -1 and -2 as little-endian int32. -1 is palindromic, -2 is not: the split marker on
# the wire is FE FF FF FF, and writing it the other way round silently breaks A2S_RULES
# (the only query here whose reply is routinely large enough to be split).
WHOLE = b"\xff\xff\xff\xff"
SPLIT = b"\xfe\xff\xff\xff"

A2S_INFO = 0x54
A2S_PLAYER = 0x55
A2S_RULES = 0x56
S2A_INFO = 0x49
S2A_PLAYER = 0x44
S2A_RULES = 0x45
S2C_CHALLENGE = 0x41

INFO_PAYLOAD = b"Source Engine Query\x00"


class A2SError(Exception):
    pass


class _Reader:
    """Little-endian cursor over a response body."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def _take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise A2SError("truncated A2S response")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def byte(self) -> int:
        return self._take(1)[0]

    def short(self) -> int:
        return struct.unpack("<h", self._take(2))[0]

    def long(self) -> int:
        return struct.unpack("<i", self._take(4))[0]

    def float(self) -> float:
        return struct.unpack("<f", self._take(4))[0]

    def string(self) -> str:
        end = self.data.find(b"\x00", self.pos)
        if end < 0:
            raise A2SError("unterminated string in A2S response")
        raw = self.data[self.pos : end]
        self.pos = end + 1
        return raw.decode("utf-8", "replace")

    def remaining(self) -> int:
        return len(self.data) - self.pos


class A2S:
    """Query one server endpoint. Cheap to construct; one UDP socket per call."""

    def __init__(self, host: str, port: int, timeout: float = 2.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    # ------------------------------------------------------------------ public

    def info(self) -> dict:
        body = self._request(bytes([A2S_INFO]) + INFO_PAYLOAD, A2S_INFO)
        r = _Reader(body)
        header = r.byte()
        if header != S2A_INFO:
            raise A2SError(f"expected S2A_INFO 0x49, got 0x{header:02x}")
        out = {
            "protocol": r.byte(),
            "name": r.string(),
            "map": r.string(),
            "folder": r.string(),
            "game": r.string(),
            "appid": r.short(),
            "players": r.byte(),
            "max_players": r.byte(),
            "bots": r.byte(),
            "server_type": chr(r.byte()),
            "environment": chr(r.byte()),
            "visibility": r.byte(),  # 0 public, 1 password-protected
            "vac": r.byte(),  # 0 insecure, 1 secured
            "version": r.string(),
        }
        # Extra Data Flag byte and its optional fields.
        if r.remaining() >= 1:
            edf = r.byte()
            if edf & 0x80:
                out["game_port"] = r.short()
            if edf & 0x10:
                out["steam_id"] = struct.unpack("<Q", r._take(8))[0]
            if edf & 0x40:
                out["spectator_port"] = r.short()
                out["spectator_name"] = r.string()
            if edf & 0x20:
                out["keywords"] = r.string()
            if edf & 0x01:
                out["game_id"] = struct.unpack("<Q", r._take(8))[0]
        # Reported humans include SourceTV and any bots; keep the raw numbers and a
        # derived human count the UI can trust.
        out["humans"] = max(0, out["players"] - out["bots"])
        return out

    def players(self) -> list[dict]:
        body = self._request(bytes([A2S_PLAYER]) + WHOLE, A2S_PLAYER)
        r = _Reader(body)
        header = r.byte()
        if header != S2A_PLAYER:
            raise A2SError(f"expected S2A_PLAYER 0x44, got 0x{header:02x}")
        count = r.byte()
        out = []
        for _ in range(count):
            try:
                out.append(
                    {
                        "index": r.byte(),
                        "name": r.string(),
                        "score": r.long(),
                        "duration": round(r.float(), 1),
                    }
                )
            except A2SError:
                break  # some servers overstate the count; return what parsed cleanly
        return out

    def rules(self) -> dict[str, str]:
        body = self._request(bytes([A2S_RULES]) + WHOLE, A2S_RULES)
        r = _Reader(body)
        header = r.byte()
        if header != S2A_RULES:
            raise A2SError(f"expected S2A_RULES 0x45, got 0x{header:02x}")
        count = r.short()
        out: dict[str, str] = {}
        for _ in range(count):
            try:
                key = r.string()
                out[key] = r.string()
            except A2SError:
                break
        return out

    def ping_ms(self) -> float:
        import time

        start = time.perf_counter()
        self.info()
        return round((time.perf_counter() - start) * 1000, 1)

    # ----------------------------------------------------------------- internal

    def _request(self, payload: bytes, kind: int) -> bytes:
        """Send, handle the challenge round-trip, return the reassembled body."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(self.timeout)
            try:
                sock.connect((self.host, self.port))
            except OSError as exc:
                raise A2SError(f"cannot reach {self.host}:{self.port}: {exc}") from exc

            body = self._exchange(sock, payload)
            if body and body[0] == S2C_CHALLENGE:
                challenge = body[1:5]
                if kind == A2S_INFO:
                    retry = bytes([A2S_INFO]) + INFO_PAYLOAD + challenge
                else:
                    retry = bytes([kind]) + challenge
                body = self._exchange(sock, retry)
                if body and body[0] == S2C_CHALLENGE:
                    raise A2SError("server kept asking for a challenge")
            return body

    def _exchange(self, sock: socket.socket, payload: bytes) -> bytes:
        try:
            sock.send(WHOLE + payload)
        except OSError as exc:
            raise A2SError(f"send failed: {exc}") from exc
        return self._read_response(sock)

    def _read_response(self, sock: socket.socket) -> bytes:
        fragments: dict[int, bytes] = {}
        total = 1
        compressed = False
        decompressed_size = 0
        crc = 0

        while True:
            try:
                packet = sock.recv(65535)
            except socket.timeout as exc:
                raise A2SError("no reply (blocked port, or query rate limited)") from exc
            if len(packet) < 5:
                raise A2SError("runt UDP packet")

            if packet[:4] == WHOLE:
                return packet[4:]

            if packet[:4] != SPLIT:
                raise A2SError(f"unknown A2S packet prefix {packet[:4]!r}")

            split_id, total, number, _splitsize = struct.unpack("<iBBh", packet[4:12])
            offset = 12
            if split_id & 0x80000000:
                compressed = True
                if number == 0:
                    decompressed_size, crc = struct.unpack("<ii", packet[offset : offset + 8])
                    offset += 8
            fragments[number] = packet[offset:]
            if len(fragments) >= total:
                break

        joined = b"".join(fragments[i] for i in sorted(fragments))
        if compressed:
            try:
                joined = bz2.decompress(joined)
            except OSError as exc:
                raise A2SError(f"bz2 decompress failed: {exc}") from exc
            if decompressed_size and len(joined) != decompressed_size:
                raise A2SError("decompressed size mismatch")
            if crc and zlib.crc32(joined) != (crc & 0xFFFFFFFF):
                raise A2SError("CRC mismatch on compressed A2S response")
        if joined[:4] == WHOLE:
            joined = joined[4:]
        return joined

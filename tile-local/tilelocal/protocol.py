"""The Tile Bluetooth protocol, with no Bluetooth in it.

A port of the reverse-engineered protocol in node-tile (https://github.com/lesleyxyz/node-tile,
ISC licence, by Lesley De Keyser). Keeping it free of any Bluetooth library means the same
code can sit behind bleak on a laptop now, and behind something else on Android later, and
it can be tested against a fake Tile.

A session talks over two GATT characteristics on the Tile's 0xFEED service: it writes
commands to one and gets responses as notifications on the other. Hand it a coroutine that
writes bytes, and call `feed()` with every notification.

The exchange, in order:

1. **Before authentication**, packets are "connectionless": a zero byte, a random 4-byte
   client id, the command and its data. This is enough to read the Tile's id, firmware,
   model and hardware, so you can tell which Tile you are talking to without any key.
2. **Authentication** sends a random 14-byte challenge (rand A) and opens a channel. The
   Tile answers with a channel id and some channel data. The session key is an HMAC of
   those under the Tile's auth key, which only the Tile and Tile's servers know.
3. **On the channel**, every packet is the channel id, the command and its data, then the
   first 4 bytes of an HMAC over a counter and the packet. The Tile then says which
   features it supports, and the session runs the housekeeping the official app does
   before it rings.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import struct
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

# GATT layout.
FEED_SERVICE = "0000feed-0000-1000-8000-00805f9b34fb"  # an activated Tile
FEEC_SERVICE = "0000feec-0000-1000-8000-00805f9b34fb"  # a Tile waiting to be activated
MEP_COMMAND_CHAR = "9d410018-35d6-f4dd-ba60-e7bd8dc491c0"
MEP_RESPONSE_CHAR = "9d410019-35d6-f4dd-ba60-e7bd8dc491c0"

# Commands the client sends (the first byte after the header).
CMD_OPEN_CHANNEL = 16
CMD_READY = 18
CMD_TDI = 19  # Tile data information: id, firmware, model, hardware
CMD_AUTHENTICATE = 20
CMD_TDT = 4  # button ("double tap") configuration
CMD_SONG = 5
CMD_PPM = 6
CMD_ADV_INT = 7
CMD_TKA = 8  # keep-alive
CMD_TDG = 10  # diagnostics
CMD_TCU = 12  # connection parameters
CMD_TIME = 13
CMD_TFC = 15
CMD_TRM = 24  # RSSI monitoring

PRE_AUTH_COMMANDS = {CMD_OPEN_CHANNEL, CMD_TDI, CMD_AUTHENTICATE, 21}

# Responses the Tile sends.
RSP_READY = 1
RSP_TDT = 6
RSP_SONG = 7
RSP_ADV_INT = 9
RSP_TKA = 10
RSP_TDG = 12
RSP_TCU = 14
RSP_TFC = 17
RSP_OPEN_CHANNEL = 18
RSP_CLOSE_CHANNEL = 19
RSP_TDI = 20
RSP_AUTHENTICATE = 21
RSP_TRM = 25

CLOSE_REASONS = {
    0: "no error",
    1: "MIC failure (the Tile rejected our packet signature: wrong auth key?)",
    2: "keep-alive missing",
    3: "broadcast MIC failure",
}

# Seconds between the Unix epoch and the Tile epoch, 2016-01-01.
TILE_EPOCH = 1451606400


class Feature:
    """Bits in the feature list the Tile sends once the channel is open: (byte, bit)."""

    TOFU = (0, 0)
    TDT = (0, 2)
    SONG = (0, 3)
    PPM = (0, 4)
    ADV_INT = (0, 5)
    TKA = (1, 1)
    TDG = (1, 2)
    TCU = (1, 4)
    TIME = (1, 5)
    TMA = (1, 7)
    TFC = (2, 0)
    TPFS = (2, 1)
    TRM = (2, 5)
    TSD = (3, 1)  # the play command takes a duration in seconds


class Volume:
    HIGH = bytes([1, 3])
    MED = bytes([1, 2])
    LOW = bytes([1, 1])


# Connection parameters node-tile asks for (min/max interval, latency, timeout), little-endian.
LOW_DUTY_TCU = struct.pack("<hhhh", 288, 304, 4, 600)


class TileError(Exception):
    pass


def hmac32(key: bytes, *parts: bytes) -> bytes:
    """HMAC-SHA256 over the parts joined, zero-padded or cut to exactly 32 bytes.

    The padding to 32 is how the official app does it (node-tile's Buffer.concat(list, 32)),
    and it matters: hashing the parts unpadded gives a different answer.
    """
    message = b"".join(parts)[:32].ljust(32, b"\x00")
    return hmac.new(key, message, hashlib.sha256).digest()


@dataclass
class TileInfo:
    tile_id: str | None = None
    firmware: str | None = None
    model: str | None = None
    hardware: str | None = None


Writer = Callable[[bytes], Awaitable[None]]


class TileSession:
    def __init__(
        self,
        write: Writer,
        *,
        random_bytes: Callable[[int], bytes] = os.urandom,
        clock: Callable[[], float] = time.time,
        timeout: float = 5.0,
    ):
        self._write = write
        self._random = random_bytes
        self._clock = clock
        self.timeout = timeout

        self.client_id = self._random(4)
        self.info = TileInfo()

        self.channel_id: int | None = None
        self.channel_data = b""
        self._session_key = b""
        self._nonce_a = 0
        self.max_payload: int | None = None
        self.features = b""
        self.advertising_interval: int | None = None
        self.authenticated = False
        self.closed_reason: str | None = None

        self._waiters: dict[int, asyncio.Future[bytes]] = {}
        self._diag = bytearray()
        self._diag_done: asyncio.Future[None] | None = None
        self._tasks: set[asyncio.Task] = set()

        # Callbacks. on_button gets "single" or "double"; on_tile_rssi a dBm-ish float.
        self.on_button: Callable[[str], None] | None = None
        self.on_tile_rssi: Callable[[float], None] | None = None
        self.on_closed: Callable[[str], None] | None = None

    # ---- incoming ---------------------------------------------------------------

    def feed(self, data: bytes) -> None:
        """Handle one notification from the Tile's response characteristic."""
        data = bytes(data)
        if not data:
            return
        head = data[0]
        if head == 0:
            if len(data) < 5 or data[1:5] not in (b"\xff\xff\xff\xff", self.client_id):
                return  # for another client
            body, signed = data[5:], False
        elif head == 1:
            body, signed = data[1:], True  # broadcast
        elif self.channel_id is not None and head == self.channel_id:
            body, signed = data[1:], True
        else:
            log.debug("ignoring packet for another channel: %s", data.hex())
            return
        if not body:
            return
        rsp, payload = body[0], body[1:]
        if signed:
            # The Tile's signature on its own packets. node-tile does not check it either.
            payload = payload[:-4]
        log.debug("rx rsp=%d %s", rsp, payload.hex())

        if rsp == RSP_TDG:
            self._on_diag(payload)
            return
        waiter = self._waiters.pop(rsp, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(payload)
            return

        if rsp == RSP_TKA and payload[:1] == b"\x03":
            # The Tile checking we are still here; it closes the channel if we don't answer.
            self._spawn(self._send(CMD_TKA, b"\x03"))
        elif rsp == RSP_TDT and payload[:1] == b"\x02" and len(payload) > 1:
            kind = {0: "single", 2: "double"}.get(payload[1])
            if kind and self.on_button:
                self.on_button(kind)
        elif rsp == RSP_TRM and payload[:1] == b"\x04" and len(payload) > 1:
            self._on_rssi(payload[1:])
        elif rsp == RSP_CLOSE_CHANNEL:
            code = payload[0] if payload else 0
            self.closed_reason = CLOSE_REASONS.get(code, f"reason {code}")
            self.authenticated = False
            self.channel_id = None
            for fut in self._waiters.values():
                if not fut.done():
                    fut.set_exception(TileError(f"Tile closed the channel: {self.closed_reason}"))
            self._waiters.clear()
            if self.on_closed:
                self.on_closed(self.closed_reason)
        else:
            log.debug("unhandled response %d: %s", rsp, payload.hex())

    def _on_diag(self, payload: bytes) -> None:
        kind, chunk = (payload[0] if payload else None), payload[1:]
        if kind in (1, 2):
            self._diag += chunk
        if kind in (1, 32) and self._diag_done and not self._diag_done.done():
            self._diag_done.set_result(None)

    def _on_rssi(self, data: bytes) -> None:
        count = data[0]
        batch = data[1 : 1 + count]
        if not batch or not self.on_tile_rssi:
            return
        # Average in linear power, then back to the Tile's 0..255 log scale, as node-tile does.
        avg = sum(10 ** (b / 10) for b in batch) / len(batch)
        self.on_tile_rssi(-100 + (math.log10(avg) * 10 / 0xFF) * 100)

    # ---- outgoing ---------------------------------------------------------------

    async def _send_pre_auth(self, cmd: int, data: bytes) -> None:
        assert cmd in PRE_AUTH_COMMANDS
        packet = b"\x00" + self.client_id + bytes([cmd]) + data
        log.debug("tx pre-auth %s", packet.hex())
        await self._write(packet)

    async def _send(self, cmd: int, data: bytes = b"") -> None:
        if self.channel_id is None:
            raise TileError("no channel open")
        payload = bytes([cmd]) + data
        self._nonce_a += 1
        mac = hmac32(
            self._session_key,
            struct.pack("<q", self._nonce_a),
            b"\x01",
            bytes([len(payload)]),
            payload,
        )[:4]
        packet = bytes([self.channel_id]) + payload + mac
        log.debug("tx %s", packet.hex())
        await self._write(packet)

    async def _request(self, rsp: int, send: Awaitable[None], timeout: float | None = None) -> bytes:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bytes] = loop.create_future()
        self._waiters[rsp] = fut
        try:
            await send
            return await asyncio.wait_for(fut, timeout or self.timeout)
        finally:
            if self._waiters.get(rsp) is fut:
                del self._waiters[rsp]

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def has(self, feature: tuple[int, int]) -> bool:
        byte, bit = feature
        # The feature list is the first 3 bytes of the ready packet plus everything after
        # the 4-byte nonce, and node-tile (copying the app) skips one byte past byte 2.
        index = byte + 1 if byte > 2 else byte
        if index >= len(self.features):
            return False
        return bool(self.features[index] >> bit & 1)

    # ---- the steps --------------------------------------------------------------

    async def read_info(self) -> TileInfo:
        """Read id, firmware, model and hardware. Needs no key."""
        reply = await self._request(RSP_TDI, self._send_pre_auth(CMD_TDI, b"\x01"))
        if not reply or reply[0] == 32:
            raise TileError(f"Tile refused to describe itself: {reply.hex()}")
        available = reply[1] if len(reply) > 1 else 0
        for bit, sub, field in ((0, 2, "tile_id"), (1, 3, "firmware"), (2, 4, "model"), (3, 5, "hardware")):
            if available >> bit & 1:
                value = (await self._request(RSP_TDI, self._send_pre_auth(CMD_TDI, bytes([sub]))))[1:]
                setattr(self.info, field, value.hex() if field == "tile_id" else value.decode("utf-8", "replace"))
        return self.info

    async def authenticate(self, auth_key: bytes, *, tdt_config: bytes | None = None, rssi_monitoring: bool = False) -> None:
        """Open a signed channel with the Tile's auth key and get it ready to take commands.

        tdt_config is the button configuration the Tile account holds for this Tile
        (`expected_tdt_cmd_config`). Without it the Tile may not report button presses.
        """
        if self.info.tile_id is None:
            await self.read_info()

        rand_a = self._random(14)
        await self._request(RSP_AUTHENTICATE, self._send_pre_auth(CMD_AUTHENTICATE, rand_a))
        opened = await self._request(RSP_OPEN_CHANNEL, self._send_pre_auth(CMD_OPEN_CHANNEL, rand_a))
        if not opened:
            raise TileError("Tile did not open a channel")
        self.channel_id, self.channel_data = opened[0], opened[1:]
        self._session_key = hmac32(auth_key, rand_a, self.channel_data, bytes([self.channel_id]), self.client_id)[:16]

        ready = await self._request(RSP_READY, self._send(CMD_READY, bytes([19])))
        if not ready:
            raise TileError("Tile did not say it was ready (wrong auth key?)")
        self.max_payload = ready[0]
        nonce_data = ready[1:]
        if len(nonce_data) >= 7:
            self.features = nonce_data[:3] + nonce_data[7:]
        else:
            self.features = nonce_data
        log.debug("features %s", self.features.hex())

        await self._housekeeping(tdt_config, rssi_monitoring)
        self.authenticated = True

    async def _quietly(self, rsp: int, send: Awaitable[None], what: str, timeout: float = 3.0) -> bytes | None:
        try:
            return await self._request(rsp, send, timeout)
        except asyncio.TimeoutError:
            log.info("no answer to %s; carrying on", what)
            return None

    async def _housekeeping(self, tdt_config: bytes | None, rssi_monitoring: bool) -> None:
        """What the official app does between opening the channel and using it.

        The order follows node-tile. Each step waits a short while for its answer and goes
        on without one: these set the Tile up, they are not what makes it ring.
        """
        if self.has(Feature.TFC):
            # node-tile sends this and then never continues, so Tiles with this feature are
            # untested; here we wait briefly and go on to diagnostics anyway.
            await self._quietly(RSP_TFC, self._send(CMD_TFC, b"\x01\x01"), "TFC", timeout=1.5)
        if self.has(Feature.TDG):
            loop = asyncio.get_running_loop()
            self._diag_done = loop.create_future()
            await self._send(CMD_TDG, b"\x01")
            try:
                await asyncio.wait_for(self._diag_done, 5.0)
            except asyncio.TimeoutError:
                log.info("diagnostics did not finish; carrying on")
        if self.has(Feature.PPM):
            await self._send(CMD_PPM, b"\x02")
        if self.has(Feature.ADV_INT):
            reply = await self._quietly(RSP_ADV_INT, self._send(CMD_ADV_INT, b"\x02"), "advertising interval")
            if reply and reply[0] == 2 and len(reply) == 3:
                self.advertising_interval = struct.unpack("<h", reply[1:3])[0]
        if self.has(Feature.TCU):
            await self._quietly(RSP_TCU, self._send(CMD_TCU, b"\x03" + LOW_DUTY_TCU), "connection parameters")
        if self.has(Feature.TDT) and tdt_config:
            if len(tdt_config) < 4:
                raise TileError("button config must be at least 4 bytes")
            await self._send(CMD_TDT, b"\x01" + tdt_config)
        if self.has(Feature.TIME):
            now = int(round(self._clock())) - TILE_EPOCH
            await self._send(CMD_TIME, b"\x03" + struct.pack("<q", now))
        if self.has(Feature.TPFS):
            await self._quietly(RSP_SONG, self._send(CMD_SONG, b"\x06"), "song map")
        if self.has(Feature.TRM) and rssi_monitoring:
            await self._send(CMD_TRM, b"\x02")
            await asyncio.sleep(2)
            await self._quietly(RSP_TRM, self._send(CMD_TRM, b"\x01\x05"), "RSSI monitoring")
        if self.has(Feature.TCU):
            await self._quietly(RSP_TCU, self._send(CMD_TCU, b"\x03" + LOW_DUTY_TCU), "connection parameters")

    async def ring(self, volume: bytes = Volume.HIGH, seconds: int = 30) -> bool:
        """Play the Tile's ring. True if the Tile said it is playing."""
        if not self.authenticated:
            raise TileError("authenticate first")
        data = b"\x02" + volume
        if self.has(Feature.TSD):
            data += bytes([max(1, min(255, seconds))])
        reply = await self._request(RSP_SONG, self._send(CMD_SONG, data))
        return reply[:1] == b"\x02"

    async def stop_ring(self) -> bool:
        """Stop the ring. A guess: node-tile has no stop, but the Tile has a 'stop OK' reply (3)."""
        if not self.authenticated:
            raise TileError("authenticate first")
        reply = await self._quietly(RSP_SONG, self._send(CMD_SONG, b"\x03"), "stop")
        return bool(reply) and reply[:1] == b"\x03"

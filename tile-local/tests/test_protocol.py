"""The protocol against a fake Tile.

The fake checks every signed packet with the key it was given, so these tests catch a
session key or signature computed wrongly. What they can't catch is a misreading of the
protocol shared by the fake and the session: only a real Tile can do that.
"""

import asyncio
import hashlib
import hmac
import struct

import pytest

from tilelocal.protocol import TileError, TileSession, Volume, hmac32

KEY = b"k" * 16
CLIENT = bytes.fromhex("a1b2c3d4")
RAND_A = bytes.fromhex("00112233445566778899aabbccdd")
TILE_ID = bytes.fromhex("0123456789abcdef")
CID = 5
CHANNEL_DATA = bytes.fromhex("c0c1c2c3c4c5c6c7c8c9")
# Features: TDT SONG PPM ADV_INT | TKA TDG TCU TIME TMA | TPFS, and TSD in byte 3 (index 4).
READY = bytes([20, 0x3C, 0xB6, 0x02, 0x10, 0x20, 0x30, 0x40, 0x00, 0x02])


def fixed_random(n):
    return CLIENT if n == 4 else RAND_A


class FakeTile:
    def __init__(self, key=KEY):
        self.key = key
        self.session: TileSession | None = None
        self.sent: list[bytes] = []
        self.nonce = 0
        self.session_key = None
        self.rang = None

    def reply(self, packet):
        asyncio.get_running_loop().call_soon(self.session.feed, packet)

    def pre(self, rsp, *data):
        return bytes([0]) + CLIENT + bytes([rsp, *data])

    def ch(self, rsp, *data):
        return bytes([CID, rsp, *data]) + b"\xde\xad\xbe\xef"

    async def write(self, packet: bytes):
        self.sent.append(packet)
        if packet[0] == 0:
            assert packet[1:5] == CLIENT
            cmd, data = packet[5], packet[6:]
            if cmd == 19:
                values = {1: bytes([0x0F]), 2: TILE_ID, 3: b"01.12.14.0", 4: b"TILE_17", 5: b"17.01"}
                self.reply(self.pre(20, data[0], *values[data[0]]))
            elif cmd == 20:
                assert data == RAND_A
                self.reply(self.pre(21, 1, *b"\x77" * 10, *b"\x55" * 4))
            elif cmd == 16:
                assert data == RAND_A
                self.session_key = hmac32(self.key, RAND_A, CHANNEL_DATA, bytes([CID]), CLIENT)[:16]
                self.reply(self.pre(18, CID, *CHANNEL_DATA))
            return

        assert packet[0] == CID
        payload, mac = packet[1:-4], packet[-4:]
        self.nonce += 1
        expected = hmac32(self.session_key, struct.pack("<q", self.nonce), b"\x01", bytes([len(payload)]), payload)[:4]
        if mac != expected:
            self.reply(self.ch(19, 1))  # what a real Tile does: close with MIC failure
            return
        cmd, data = payload[0], payload[1:]
        if cmd == 18:
            self.reply(self.ch(1, *READY))
        elif cmd == 10:
            self.reply(self.ch(12, 2, 0xAA, 0xBB))
            self.reply(self.ch(12, 1, 0xCC))
        elif cmd == 7:
            self.reply(self.ch(9, 2, 0x20, 0x03))
        elif cmd == 12:
            self.reply(self.ch(14, 3))
        elif cmd == 5 and data[:1] == b"\x06":
            self.reply(self.ch(7, 7, 0))
        elif cmd == 5 and data[:1] == b"\x02":
            self.rang = data[1:]
            self.reply(self.ch(7, 2))


def make(tile=None):
    tile = tile or FakeTile()
    session = TileSession(tile.write, random_bytes=fixed_random, clock=lambda: 1766000000.0, timeout=1.0)
    tile.session = session
    return tile, session


def test_hmac32_pads_and_truncates_to_32_bytes():
    short = hmac32(b"key", b"abc")
    assert short == hmac.new(b"key", b"abc" + b"\x00" * 29, hashlib.sha256).digest()
    long = hmac32(b"key", b"x" * 40)
    assert long == hmac.new(b"key", b"x" * 32, hashlib.sha256).digest()


async def test_reads_info_without_a_key():
    tile, session = make()
    info = await session.read_info()
    assert info.tile_id == TILE_ID.hex()
    assert (info.firmware, info.model, info.hardware) == ("01.12.14.0", "TILE_17", "17.01")
    assert tile.sent[0] == bytes([0]) + CLIENT + bytes([19, 1])


async def test_authenticates_and_rings_with_duration():
    tile, session = make()
    await session.authenticate(KEY, tdt_config=bytes([1, 2, 3, 4]))
    assert session.authenticated
    assert session.max_payload == 20
    assert session.advertising_interval == 0x0320
    assert await session.ring(Volume.HIGH, 30)
    assert tile.rang == bytes([1, 3, 30])

    commands = [p[1] for p in tile.sent if p[0] == CID]
    # ready, diagnostics, PPM, advertising interval, TCU, button config, time, song map, TCU, play
    assert commands == [18, 10, 6, 7, 12, 4, 13, 5, 12, 5]
    time_packet = next(p for p in tile.sent if p[0] == CID and p[1] == 13)
    assert time_packet[2:-4] == b"\x03" + struct.pack("<q", 1766000000 - 1451606400)


async def test_wrong_key_is_reported():
    tile, session = make(FakeTile(key=b"other key bytes!"))
    with pytest.raises(TileError, match="MIC failure"):
        await session.authenticate(KEY)


async def test_answers_keep_alive_and_reports_button_presses():
    tile, session = make()
    await session.authenticate(KEY)
    presses = []
    session.on_button = presses.append
    before = len(tile.sent)
    session.feed(tile.ch(10, 3))
    session.feed(tile.ch(6, 2, 2))
    session.feed(tile.ch(6, 2, 0))
    await asyncio.sleep(0.01)
    assert presses == ["double", "single"]
    keep_alive = tile.sent[before]
    assert keep_alive[1:3] == bytes([8, 3])


async def test_ignores_packets_for_other_clients():
    tile, session = make()
    session.feed(bytes([0]) + b"\x99\x99\x99\x99" + bytes([20, 1, 0x0F]))
    session.feed(bytes([9, 1, 2, 3]))
    assert session.info.tile_id is None


async def test_ring_requires_authentication():
    _, session = make()
    with pytest.raises(TileError):
        await session.ring()

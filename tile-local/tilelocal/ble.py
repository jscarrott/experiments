"""bleak (Linux, macOS, Windows) behind the protocol."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from bleak import BleakClient, BleakScanner

from .protocol import FEEC_SERVICE, FEED_SERVICE, MEP_COMMAND_CHAR, MEP_RESPONSE_CHAR, TileSession


@dataclass
class SeenTile:
    address: str
    rssi: int
    activated: bool  # advertising 0xFEED alone; 0xFEEC means it is waiting to be set up


async def scan(seconds: float = 6.0) -> list[SeenTile]:
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    tiles = []
    for device, adv in found.values():
        uuids = {u.lower() for u in adv.service_uuids}
        if FEED_SERVICE in uuids or FEEC_SERVICE in uuids:
            tiles.append(SeenTile(device.address, adv.rssi, FEED_SERVICE in uuids and FEEC_SERVICE not in uuids))
    return sorted(tiles, key=lambda t: t.rssi, reverse=True)


@asynccontextmanager
async def connect(address: str, timeout: float = 15.0):
    """Connect to a Tile and yield a TileSession wired to it."""
    async with BleakClient(address, timeout=timeout) as client:
        async def write(data: bytes) -> None:
            await client.write_gatt_char(MEP_COMMAND_CHAR, data, response=False)

        session = TileSession(write)
        await client.start_notify(MEP_RESPONSE_CHAR, lambda _char, data: session.feed(bytes(data)))
        await asyncio.sleep(0.2)  # let the subscription settle before the first write
        try:
            yield session
        finally:
            try:
                await client.stop_notify(MEP_RESPONSE_CHAR)
            except Exception:
                pass

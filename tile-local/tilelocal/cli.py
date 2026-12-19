"""tile-local: find and ring your own Tiles over Bluetooth, without Tile's or Life360's app.

    tile-local fetch-keys            # once: copy your Tiles' auth keys from your Tile account
    tile-local scan                  # Tiles in range, strongest signal first
    tile-local identify              # connect to each and say which of yours it is (no key needed)
    tile-local ring "Keys"           # ring a Tile by name
    tile-local listen "Keys"         # print button presses and signal strength until Ctrl-C
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import sys

from . import keys as keystore
from .protocol import TileError, Volume

VOLUMES = {"low": Volume.LOW, "med": Volume.MED, "high": Volume.HIGH}


def _ble():
    try:
        from . import ble
    except ImportError:
        sys.exit("bleak isn't installed: pip install bleak")
    return ble


async def cmd_scan(args) -> None:
    ble = _ble()
    tiles = await ble.scan(args.seconds)
    if not tiles:
        print("No Tiles heard. Is Bluetooth on, and is a Tile within a few metres?")
        return
    for t in tiles:
        print(f"{t.address}  {t.rssi:>4} dBm  {'' if t.activated else '(not set up)'}")


async def _identify_one(ble, address: str, known):
    try:
        async with ble.connect(address) as session:
            info = await session.read_info()
    except Exception as e:  # a Tile in use by a phone nearby often refuses the connection
        return address, None, e
    return address, info, None


async def cmd_identify(args) -> None:
    ble = _ble()
    known = keystore.load(args.keys)
    tiles = await ble.scan(args.seconds)
    if not tiles:
        print("No Tiles heard.")
        return
    for t in tiles:
        address, info, err = await _identify_one(ble, t.address, known)
        if err:
            print(f"{address}  {t.rssi:>4} dBm  couldn't connect: {err}")
            continue
        key = keystore.find(known, info.tile_id)
        label = f'"{key.name}"' if key else "not one of your saved Tiles"
        print(f"{address}  {t.rssi:>4} dBm  id {info.tile_id}  {info.model or '?'} fw {info.firmware or '?'}  {label}")


async def _find_and_connect(args, ble, known):
    """Yield (session, key) for the named Tile: by address if given, else by scanning."""
    wanted = keystore.find(known, tile_id=args.tile, name=args.tile)
    if args.address:
        candidates = [args.address]
    else:
        if not wanted:
            names = ", ".join(f'"{k.name}"' for k in known.values()) or "none saved; run fetch-keys"
            sys.exit(f'No saved Tile called "{args.tile}". Saved: {names}')
        candidates = [t.address for t in await ble.scan(args.seconds)]
    for address in candidates:
        try:
            cm = ble.connect(address)
            session = await cm.__aenter__()
        except Exception as e:
            logging.info("couldn't connect to %s: %s", address, e)
            continue
        try:
            info = await session.read_info()
            key = keystore.find(known, info.tile_id) if not wanted else (wanted if info.tile_id == wanted.tile_id else None)
            if key:
                return cm, session, key
        except Exception as e:
            logging.info("%s: %s", address, e)
        await cm.__aexit__(None, None, None)
    sys.exit(f'Couldn\'t find "{args.tile}" in range. Try `tile-local identify`, or move closer.')


async def cmd_ring(args) -> None:
    ble = _ble()
    known = keystore.load(args.keys)
    cm, session, key = await _find_and_connect(args, ble, known)
    try:
        print(f'Found "{key.name}". Authenticating...')
        await session.authenticate(key.key_bytes, tdt_config=key.tdt_bytes)
        ok = await session.ring(VOLUMES[args.volume], args.seconds_ring)
        print("Ringing." if ok else "The Tile answered, but didn't say it was ringing.")
        await asyncio.sleep(1)
    except (TileError, asyncio.TimeoutError) as e:
        sys.exit(f"Failed: {e or 'no answer from the Tile'}")
    finally:
        await cm.__aexit__(None, None, None)


async def cmd_listen(args) -> None:
    ble = _ble()
    known = keystore.load(args.keys)
    cm, session, key = await _find_and_connect(args, ble, known)
    closed = asyncio.Event()
    session.on_button = lambda kind: print(f"{kind} press")
    session.on_tile_rssi = lambda rssi: print(f"signal at the Tile: {rssi:.0f}")
    session.on_closed = lambda reason: (print(f"channel closed: {reason}"), closed.set())
    try:
        await session.authenticate(key.key_bytes, tdt_config=key.tdt_bytes, rssi_monitoring=True)
        print(f'Listening to "{key.name}". Press its button; Ctrl-C to stop.')
        await closed.wait()
    finally:
        await cm.__aexit__(None, None, None)


def cmd_fetch_keys(args) -> None:
    from .cloud import CloudError, TileCloud

    email = args.email or input("Tile account email: ")
    password = getpass.getpass("Tile account password (sent to Tile's servers only): ")
    cloud = TileCloud()
    try:
        cloud.login(email, password)
        tiles = cloud.tiles()
    except CloudError as e:
        sys.exit(f"{e}\nIf your account has moved to Life360 this API may no longer work for it.")
    if not tiles:
        sys.exit("Logged in, but the account lists no Tiles with keys.")
    saved = keystore.load(args.keys)
    for t in tiles:
        saved[t.tile_id] = t
    path = keystore.save(saved, args.keys)
    for t in tiles:
        print(f'  "{t.name}"  {t.tile_id}  {t.product_code or ""}')
    print(f"Saved {len(tiles)} key(s) to {path} (readable by you only). Treat that file like a password.")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="tile-local", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--keys", type=lambda s: __import__("pathlib").Path(s), help="key file (default ~/.config/tile-local/keys.json)")
    p.add_argument("-v", "--verbose", action="count", default=0)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fetch-keys", help="copy auth keys from your Tile account")
    s.add_argument("--email")

    for name in ("scan", "identify"):
        s = sub.add_parser(name)
        s.add_argument("--seconds", type=float, default=6.0, help="how long to scan")

    for name in ("ring", "listen"):
        s = sub.add_parser(name)
        s.add_argument("tile", help="the Tile's name or id, as fetch-keys saved it")
        s.add_argument("--address", help="connect to this Bluetooth address instead of scanning")
        s.add_argument("--seconds", type=float, default=6.0, help="how long to scan")
        if name == "ring":
            s.add_argument("--volume", choices=VOLUMES, default="high")
            s.add_argument("--for", dest="seconds_ring", type=int, default=30, help="ring for this many seconds")

    args = p.parse_args(argv)
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)], format="%(message)s")
    if args.cmd == "fetch-keys":
        cmd_fetch_keys(args)
        return
    handler = {"scan": cmd_scan, "identify": cmd_identify, "ring": cmd_ring, "listen": cmd_listen}[args.cmd]
    try:
        asyncio.run(handler(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

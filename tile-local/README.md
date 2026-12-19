# tile-local

Ring your own Tile trackers over Bluetooth without the Tile or Life360 app. It also prints
button presses and how strong the Tile's signal is.

**Status: a prototype that has not touched a real Tile yet.** The protocol is a Python port of
[node-tile](https://github.com/lesleyxyz/node-tile) (ISC licence, Lesley De Keyser), which
says it works with the Tile Slim 2022/2024, Pro 2022 and Mate 2022. The tests run it against
a fake Tile, which shows the port does what I understood node-tile to do. It can't show that
my understanding, or node-tile, matches your Tiles.

## What it can't do

It only finds Tiles in Bluetooth range of the computer running it (about 10–30 m). Finding a
Tile you've lost somewhere else relies on other people's phones reporting it, and that runs
through Life360's network. Keep Life360 installed for that; this works alongside it.

## Coexisting with Life360

- Nothing here changes your account. `fetch-keys` reads your Tiles' keys and leaves; it
  doesn't register, remove or activate a Tile.
- A Tile talks to one connected device at a time. If your phone is nearby with Life360
  connected to the Tile, `ring` may fail to connect or get dropped. Turning off Bluetooth
  on the phone, or moving it away, makes room.

## Setup

Runs on a computer with Bluetooth: Linux (BlueZ), macOS or Windows. Not on Android itself;
see "Android" below.

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/tile-local fetch-keys        # once, while your Tile account still works
.venv/bin/tile-local identify          # which Tile in range is which (needs no key)
.venv/bin/tile-local ring "Keys"
.venv/bin/tile-local listen "Keys"     # button presses until Ctrl-C
```

Add `-vv` to see every packet, which is the first thing to look at when a Tile won't answer.

### The keys

Every Tile has a secret auth key, and a client needs it to open a signed channel and ring the
Tile. Only Tile's servers hand it out. `fetch-keys` logs in to Tile's private API (the one
node-tile and pytile use) and saves the keys to `~/.config/tile-local/keys.json`, readable by
you only. Anyone with that file can ring your Tiles, so treat it like a password. It's
git-ignored here.

**This is the weak point.** If your account has already moved to Life360, that API may
refuse the login, and I don't know of another way to get the keys yet.

## Layout

- `tilelocal/protocol.py`: the protocol, with no Bluetooth in it. Writes go through a
  callback and notifications come in through `feed()`, so it can sit behind any Bluetooth
  stack and can be ported to Kotlin as it stands.
- `tilelocal/ble.py`: bleak.
- `tilelocal/cloud.py`: the key fetch.
- `tilelocal/cli.py`: the commands.
- `tests/`: the protocol against a fake Tile that checks every packet's signature.

```sh
.venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```

## Where it departs from node-tile

- Tiles advertising the TFC feature: node-tile sends TFC and then stops, so it never finishes
  authenticating those. Here it waits briefly and goes on to diagnostics.
- Each setup step waits up to a few seconds for an answer and then carries on, where
  node-tile would wait forever.
- `stop_ring()` is a guess (song command 3, which matches the Tile's "stop OK" reply).
  node-tile has no stop.
- The Tile's signature on its own packets isn't checked. node-tile doesn't check it either.

## Android

Python can't really reach Bluetooth on Android (bleak only does it inside a
python-for-android/Kivy build). A real Android app should be Kotlin: it can scan in the
background, ring from a notification or widget, and record where the phone last saw each
Tile. `protocol.py` is meant to be the spec for that port. Prove it here against a real Tile
first.

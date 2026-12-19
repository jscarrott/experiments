"""Where the Tiles' auth keys live on this machine.

A Tile's auth key is what lets anyone holding it ring that Tile and open a signed channel to
it, so the file is written readable by you alone and kept out of the repository.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


def default_path() -> Path:
    env = os.environ.get("TILE_LOCAL_KEYS")
    if env:
        return Path(env)
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "tile-local" / "keys.json"


@dataclass
class TileKey:
    tile_id: str
    name: str
    auth_key: str  # base64, as Tile's servers give it
    product_code: str | None = None
    tdt_config: str | None = None  # base64 button configuration, if the account had one

    @property
    def key_bytes(self) -> bytes:
        return base64.b64decode(self.auth_key)

    @property
    def tdt_bytes(self) -> bytes | None:
        return base64.b64decode(self.tdt_config) if self.tdt_config else None


def load(path: Path | None = None) -> dict[str, TileKey]:
    path = path or default_path()
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    return {tid.lower(): TileKey(tile_id=tid.lower(), **{k: v for k, v in entry.items() if k != "tile_id"}) for tid, entry in raw.items()}


def save(keys: dict[str, TileKey], path: Path | None = None) -> Path:
    path = path or default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {tid: {k: v for k, v in asdict(key).items() if k != "tile_id"} for tid, key in keys.items()}
    # Create it private before writing anything into it.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(path, 0o600)
    return path


def find(keys: dict[str, TileKey], tile_id: str | None = None, name: str | None = None) -> TileKey | None:
    if tile_id and tile_id.lower() in keys:
        return keys[tile_id.lower()]
    if name:
        for key in keys.values():
            if key.name.lower() == name.lower():
                return key
    return None

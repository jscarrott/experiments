"""Fetch your Tiles' auth keys from Tile's servers, once, and keep them locally.

This uses Tile's private, undocumented API, the same one node-tile and pytile use. It only
reads: it logs in, lists your Tiles and goes away. Nothing on your account changes, so your
Tiles stay in Life360 as they are.

It may already have stopped working for accounts moved to Life360. If it has, the keys can't
come from here, and that is the main open question for this whole approach.
"""

from __future__ import annotations

import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .keys import TileKey

API = "https://production.tile-api.com/api/v1"
APP_ID = "android-tile-production"
APP_VERSION = "2.109.0.4485"


class CloudError(Exception):
    pass


class TileCloud:
    def __init__(self) -> None:
        self.client_uuid = str(uuid.uuid4())
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def _call(self, method: str, path: str, form: dict | None = None) -> dict:
        headers = {
            "User-Agent": f"Tile/android/{APP_VERSION.rsplit('.', 1)[0]}/{APP_VERSION.rsplit('.', 1)[1]} (Unknown; Android11)",
            "tile_app_id": APP_ID,
            "tile_app_version": APP_VERSION,
            "tile_client_uuid": self.client_uuid,
            "tile_request_timestamp": str(int(time.time() * 1000)),
        }
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(f"{API}/{path}", data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=20) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as e:
            raise CloudError(f"Tile API answered {e.code} to {method} {path}") from e
        except urllib.error.URLError as e:
            raise CloudError(f"could not reach the Tile API: {e.reason}") from e
        if payload.get("result_code") not in (0, None):
            message = (payload.get("result") or {}).get("message") if isinstance(payload.get("result"), dict) else payload.get("result")
            raise CloudError(f"Tile API error {payload.get('result_code')}: {message}")
        return payload

    def login(self, email: str, password: str) -> None:
        # Register this client first, as pytile does; older servers accept the login without it.
        try:
            self._call("PUT", f"clients/{self.client_uuid}", {"app_id": APP_ID, "app_version": APP_VERSION, "locale": "en-US"})
        except CloudError:
            pass
        self._call("POST", f"clients/{self.client_uuid}/sessions", {"email": email, "password": password})

    def tiles(self) -> list[TileKey]:
        nodes = self._call("GET", "users/groups?last_modified_timestamp=0")["result"]["nodes"]
        found = []
        for node_id, node in nodes.items():
            if node.get("node_type") != "TILE" or not node.get("auth_key"):
                continue
            found.append(
                TileKey(
                    tile_id=node_id.lower(),
                    name=node.get("name") or node_id,
                    auth_key=node["auth_key"],
                    product_code=node.get("product_code"),
                    tdt_config=(node.get("firmware") or {}).get("expected_tdt_cmd_config"),
                )
            )
        return found

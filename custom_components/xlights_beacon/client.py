"""Client for the authenticated local inventory API."""

from hmac import digest
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout


BRIDGE_VALIDATION_ERRORS = {
    "No free RGB triplet in this universe": "universe_full",
    "Channels overlap an existing lamp or reservation": "channel_taken",
    "Beacon destination or target is already mapped": "already_mapped",
    "This Home Assistant light is already mapped": "already_mapped",
    "Beacon group address is already in use": "group_address_taken",
    "Provide the locally authorized local key and Beacon key": "keys_needed",
    "Control is disabled in the app configuration": "control_disabled",
    "Run the group operation's pilot before verifying it": "group_pilot_needed",
    "Confirm the group's exact current physical membership": "group_members",
}


class BridgeError(Exception):
    """A sanitized error suitable for a setup form."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def bridge_origin(value):
    url = urlsplit(value.strip())
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.path not in {"", "/"} or url.query or url.fragment
            or any(character.isspace() for character in url.netloc)):
        raise ValueError("Invalid bridge URL")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("Invalid bridge URL")
    return f"{url.scheme}://{url.netloc}"


class BridgeClient:
    def __init__(self, session, base_url, token):
        self.session = session
        self.base_url = bridge_origin(base_url)
        self.headers = {"Authorization": f"Bearer {token}"}
        self._pairing_token = token.encode()

    async def _request(self, method, path, payload=None):
        try:
            async with self.session.request(method, f"{self.base_url}/v1/{path}", json=payload,
                                            headers=self.headers, allow_redirects=False,
                                            timeout=ClientTimeout(total=10)) as response:
                if response.status != 200:
                    if response.status in {400, 422}:
                        code = "invalid_inventory"
                        try:
                            detail = await response.json(content_type=None)
                            if isinstance(detail, dict) and isinstance(detail.get("error"), str):
                                code = BRIDGE_VALIDATION_ERRORS.get(detail["error"], code)
                        except (ClientError, ValueError):
                            pass
                        raise BridgeError(code)
                    raise BridgeError({401: "invalid_auth",
                                       403: "invalid_auth", 404: "unsupported_bridge",
                                       409: "conflict",
                                       429: "bridge_busy", 503: "bridge_busy"}.get(
                                           response.status, "cannot_connect"))
                result = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError):
            raise BridgeError("cannot_connect") from None
        if not isinstance(result, dict):
            raise BridgeError("unsupported_bridge")
        return result

    async def inventory(self):
        return self._check_inventory(await self._request("GET", "inventory"))

    async def match_pairings(self, keys, *, include_ids=False):
        by_fingerprint = {digest(self._pairing_token, key.encode("ascii"), "sha256").hex(): key for key in keys}
        fingerprints = list(by_fingerprint)
        matched = {}
        for offset in range(0, len(fingerprints), 50):
            batch = fingerprints[offset:offset + 50]
            payload = {"fingerprints": batch}
            if include_ids:
                payload["include_ids"] = True
            result = await self._request("POST", "match_pairings", payload)
            if not isinstance(result.get("matches"), list) or any(value not in batch for value in result["matches"]):
                raise BridgeError("unsupported_bridge")
            ids = result.get("ids", {}) if include_ids else {}
            if not isinstance(ids, dict) or any(value not in result["matches"] or not isinstance(id_, str)
                                                for value, id_ in ids.items()):
                raise BridgeError("unsupported_bridge")
            matched.update((by_fingerprint[value], ids.get(value)) for value in result["matches"])
        return matched if include_ids else set(matched)

    @staticmethod
    def _check_inventory(result):
        if not (type(result.get("revision")) is int and all(
                isinstance(result.get(key), list) for key in ("lamps", "reservations", "groups"))):
            raise BridgeError("unsupported_bridge")
        return result

    async def change(self, revision, operation, **fields):
        result = await self._request("POST", "inventory", {"op": operation, "revision": revision, **fields})
        return self._check_inventory(result)

    async def identify(self, *, lamp=None, id=None):
        return await self._request("POST", "identify", {"lamp": lamp} if lamp is not None else {"id": id})

    async def node_discovery(self, session=None):
        payload = {"action": "start"} if session is None else {"action": "check", "session": session}
        return await self._request("POST", "node_discovery", payload)

    async def pilot_group(self, group, operation):
        frame = {"blackout": "011100", "rgb": "0111010241010b0400786464"}[operation]
        return await self._request("POST", "command", {"group": group["id"], "members": group["members"],
                                                        "pilot": True, "raw_dps": frame})

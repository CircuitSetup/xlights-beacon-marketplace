"""Read devices from an explicitly linked Tuya developer project."""

import asyncio
import hashlib
import hmac
import re
import time
from urllib.parse import quote, urlencode
from uuid import uuid4

from aiohttp import ClientError, ClientTimeout
from yarl import URL


REGIONS = {
    "us": ("Western America", "https://openapi.tuyaus.com"),
    "us-east": ("Eastern America", "https://openapi-ueaz.tuyaus.com"),
    "eu": ("Central Europe", "https://openapi.tuyaeu.com"),
    "eu-west": ("Western Europe", "https://openapi-weaz.tuyaeu.com"),
    "cn": ("China", "https://openapi.tuyacn.com"),
    "in": ("India", "https://openapi.tuyain.com"),
    "sg": ("Singapore", "https://openapi-sg.iotbing.com"),
}
# RGBCCT 8002, FinnGrndl's sunset lamp, and the BRO-LEDBLE PathLights.
KNOWN_P2_PRODUCTS = {"fr2ztrki", "zfakffqr", "zwc6h0ut"}
# Other lights documented by ha-tuya-ble. They still need Beacon P2 verification.
# https://github.com/ha-tuya-ble/ha_tuya_ble#supported-devices
KNOWN_BLUETOOTH_LIGHT_PRODUCTS = KNOWN_P2_PRODUCTS | {
    "nvfrtxlq", "umzu0c2y", "6jxcdae1", "0qgrjxum", "bpqbwf8y",
}
LIGHT_CATEGORIES = {"dj", "dd", "dc", "fwd", "xdd", "td", "tgq", "fsd"}
BLUETOOTH_PROTOCOLS = {"bluetooth", "bluetooth low energy", "bluetooth le", "bluetooth mesh",
                       "ble", "ble mesh", "beacon", "tuya beacon"}


def valid_device_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,57}", value) is not None


def known_p2_device(device):
    product_id = device.get("product_id")
    return isinstance(product_id, str) and product_id in KNOWN_P2_PRODUCTS


def _known_bluetooth_light(device):
    product_id = device.get("product_id")
    return isinstance(product_id, str) and product_id in KNOWN_BLUETOOTH_LIGHT_PRODUCTS


def lighting_device(device):
    category = device.get("category")
    if category:
        return isinstance(category, str) and category in LIGHT_CATEGORIES
    return _known_bluetooth_light(device)


def bluetooth_light(device):
    protocol = device.get("protocol")
    if isinstance(protocol, str) and protocol.strip():
        return protocol.strip().casefold() in BLUETOOTH_PROTOCOLS
    return _known_bluetooth_light(device)


def _light_records(rows):
    fields = ("id", "name", "product_name", "product_id", "model", "local_key", "node_id",
              "beacon_key", "beaconKey", "protocol")
    records = {}
    for device in rows:
        if not isinstance(device, dict):
            continue
        device_id = device.get("id")
        if valid_device_id(device_id) and lighting_device(device):
            records[device_id] = {field: device[field] for field in fields if field in device}
    return records


class CloudError(Exception):
    """The authorized project request was unsuccessful."""


def request_headers(client_id, secret, path, timestamp, nonce, token=""):
    body_hash = hashlib.sha256(b"").hexdigest()
    message = f"{client_id}{token}{timestamp}{nonce}GET\n{body_hash}\n\n{path}"
    headers = {"client_id": client_id, "t": timestamp, "nonce": nonce,
               "sign_method": "HMAC-SHA256",
               "sign": hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest().upper()}
    if token:
        headers["access_token"] = token
    return headers


class TuyaCloud:
    def __init__(self, session, credentials):
        self.session = session
        self.credentials = credentials
        self.endpoint = REGIONS[credentials["region"]][1]
        self.token = None

    async def _get(self, path, *, token="", **query):
        signed_path = path
        if query:
            pairs = sorted(query.items())
            # Tuya signs decoded query values, including comma-separated device IDs.
            signed_path += "?" + "&".join(f"{key}={value}" for key, value in pairs)
            path += f"?{urlencode(pairs)}"
        headers = request_headers(self.credentials["access_id"], self.credentials["access_secret"],
                                  signed_path, str(time.time_ns() // 1_000_000), uuid4().hex, token)
        try:
            async with self.session.get(URL(self.endpoint + path, encoded=True), headers=headers,
                                        allow_redirects=False, timeout=ClientTimeout(total=10)) as response:
                if response.status != 200:
                    raise CloudError
                body = await response.json()
        except (ClientError, TimeoutError, ValueError):
            raise CloudError from None
        if not isinstance(body, dict) or body.get("success") is not True or "result" not in body:
            raise CloudError
        return body["result"]

    async def _access_token(self):
        if self.token is not None:
            return self.token
        auth = await self._get("/v1.0/token", grant_type=1)
        if (not isinstance(auth, dict) or not isinstance(auth.get("access_token"), str)
                or not auth["access_token"]):
            raise CloudError
        self.token = auth["access_token"]
        return self.token

    async def device(self, device_id):
        if not valid_device_id(device_id):
            raise CloudError
        result = await self._get(f"/v2.0/cloud/thing/{device_id}", token=await self._access_token())
        if not isinstance(result, dict) or result.get("id") != device_id:
            raise CloudError
        return {key: result[key] for key in ("id", "name", "custom_name", "product_name", "product_id", "protocol",
                                             "category", "model", "local_key", "node_id", "beacon_key", "beaconKey")
                if key in result}

    async def devices(self):
        token = await self._access_token()
        devices = {}
        query = {"source_id": self.credentials["uid"], "source_type": "tuyaUser", "page_size": 100}
        seen_cursors = set()
        while True:
            result = await self._get("/v1.2/iot-03/devices", token=token, **query)
            if not isinstance(result, dict) or not isinstance(result.get("list"), list):
                raise CloudError
            devices.update(_light_records(result["list"]))
            if not result.get("has_more"):
                break
            cursor = result.get("last_row_key")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise CloudError
            seen_cursors.add(cursor)
            query["last_row_key"] = cursor
        # The project list can omit lights already present in the linked user's list.
        await self._fill_user_lights(devices, token)
        await self._fill_light_protocols(devices, token)
        return list(devices.values())

    async def _fill_user_lights(self, devices, token):
        uid = quote(self.credentials["uid"], safe="")
        page_no, page_size = 1, 100
        seen_ids = set()
        while True:
            try:
                rows = await self._get(f"/v1.0/users/{uid}/devices", token=token,
                                       page_no=page_no, page_size=page_size)
            except CloudError:
                return
            if not isinstance(rows, list):
                return
            for device_id, device in _light_records(rows).items():
                # The project and linked user can return different fields for the same bulb.
                saved = devices.setdefault(device_id, {})
                saved.update({key: value for key, value in device.items() if not saved.get(key)})
            page_ids = {row["id"] for row in rows if isinstance(row, dict) and valid_device_id(row.get("id"))}
            if len(rows) < page_size or page_ids <= seen_ids:
                return
            seen_ids.update(page_ids)
            page_no += 1

    async def _fill_light_protocols(self, devices, token):
        unknown = [device_id for device_id, device in devices.items()
                   if not device.get("protocol") and not _known_bluetooth_light(device)]
        for start in range(0, len(unknown), 20):
            batch = unknown[start:start + 20]
            try:
                result = await self._get("/v1.0/iot-03/devices/protocol", token=token, device_ids=",".join(batch))
            except CloudError:
                continue
            if not isinstance(result, list):
                continue
            for row in result:
                if isinstance(row, dict) and row.get("id") in batch and isinstance(row.get("protocol"), str):
                    devices[row["id"]]["protocol"] = row["protocol"]

    async def groups(self):
        """Discover groups via the linked user, with the device group API as a fallback."""
        token = await self._access_token()
        uid = quote(self.credentials["uid"], safe="")
        ids = {}

        def add(rows):
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and re.fullmatch(r"[0-9]{1,20}", id_ := str(row.get("id"))):
                        ids[id_] = None

        async def profiles():
            async def load(id_):
                try:
                    return id_, await self.group(id_)
                except CloudError:
                    return id_, None

            groups = {}
            pending = list(ids)
            for offset in range(0, len(pending), 8):
                groups.update((id_, profile) for id_, profile in await asyncio.gather(
                    *(load(id_) for id_ in pending[offset:offset + 8])) if profile is not None)
            return groups

        try:
            add(await self._get(f"/v1.0/users/{uid}/device-groups", token=token))
        except CloudError:
            pass
        if groups := await profiles():
            return groups

        async def device_groups(id_):
            try:
                add(await self._get(f"/v2.0/cloud/thing/group/device/{id_}", token=token))
            except CloudError:
                pass

        ids.clear()
        devices = [row["id"] for row in await self.devices() if bluetooth_light(row)]
        for offset in range(0, len(devices), 8):
            await asyncio.gather(*(device_groups(id_) for id_ in devices[offset:offset + 8]))
        return await profiles()

    async def group(self, group_id):
        if not re.fullmatch(r"[0-9]{1,20}", group_id):
            raise CloudError
        token = await self._access_token()
        path = f"/v2.0/cloud/thing/group/{group_id}"
        detail = await self._get(path, token=token)
        if (not isinstance(detail, dict) or str(detail.get("id")) != group_id
                or detail.get("group_type") not in {1, 3}):
            raise CloudError
        members = []
        page = 1
        total = None
        while True:
            result = await self._get(f"{path}/devices", token=token, page_no=page, page_size=100)
            rows = result.get("data_list") if isinstance(result, dict) else None
            if not isinstance(rows, list) or not rows or type(result.get("count")) is not int:
                raise CloudError
            total = result["count"] if total is None else total
            if result["count"] != total or len(members) + len(rows) > total:
                raise CloudError
            for row in rows:
                if (not isinstance(row, dict) or not valid_device_id(row.get("dev_id"))
                        or row.get("status") is not True or row["dev_id"] in members):
                    raise CloudError
                members.append(row["dev_id"])
            if len(members) == total:
                break
            page += 1
        if len(members) < 2:
            raise CloudError
        profile = {"name": detail.get("name") or group_id, "members": members, "local_key": detail.get("local_key"),
                   "beacon_key": detail.get("group_key")}
        if detail.get("group_address") is not None:
            profile["address"] = detail["group_address"]
        return profile

"""Set up the receiver and manage the bridge inventory from Home Assistant."""

import asyncio
import re
from ipaddress import ip_address
from urllib.parse import urlsplit
from uuid import uuid4

from homeassistant import config_entries, loader
from homeassistant.components import network
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
import voluptuous as vol

try:
    import probatio as connection_schema
except ImportError:
    connection_schema = vol

from . import DOMAIN, NAME
from .client import BridgeClient, BridgeError, bridge_origin
from .cloud import CloudError, REGIONS, TuyaCloud, bluetooth_light, known_p2_device, lighting_device, valid_device_id
from .frames import find_universe
from .migration import migration_plan
from .supervisor import DEFAULT_LISTEN_PORT, async_local_app_port, async_local_app_token
from .wizard import (
    GROUP_OPS, beacon_ids, channel_conflict, channel_map, cloud_lamp_id, group_status, next_rgb_start,
    node_id, pending_group_tests, selected_drafts,
)


TEXT = selector.TextSelector()
PASSWORD = selector.TextSelector({"type": "password", "autocomplete": "new-password"})
MULTILINE = selector.TextSelector({"multiline": True, "read_only": True})
UNIVERSE = selector.NumberSelector({"min": 1, "max": 63999, "mode": "box"})
RGB_START = selector.NumberSelector({"min": 1, "max": 510, "mode": "box"})
SLOT = selector.NumberSelector({"min": 1, "max": 512, "mode": "box"})
ENABLE = selector.EntitySelector({"filter": [{"domain": ["input_boolean", "switch"]}]})
RGB_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}


def _select(options, multiple=False):
    return selector.SelectSelector({"options": [{"value": value, "label": label}
                                                 for value, label in options.items()],
                                    "multiple": multiple, "mode": "dropdown"})


def _integer(fields, *names):
    for name in names:
        if fields[name] != int(fields[name]):
            raise ValueError(name)
        fields[name] = int(fields[name])


def _controller_host(value):
    address = value.strip()
    try:
        return str(ip_address(address))
    except ValueError:
        if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", address):
            return address
        raise ValueError("controller_host") from None


def _valid_local_key(value):
    return isinstance(value, str) and len(value) == 16 and value.isascii()


def _valid_beacon_key(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{32}", value) is not None


def _group_address(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{4}", value.strip()):
        value = int(value, 16)
    return f"{value:04X}" if type(value) is int and 0xFF01 <= value <= 0xFFFE else None


def _device_beacon_key(device):
    return next((device[field] for field in ("beacon_key", "beaconKey")
                 if _valid_beacon_key(device.get(field))), None)


def _active_universe(hass, number):
    external = any("sacn" in entry.data.get("dmx", {})
                   for entry in hass.config_entries.async_entries("dmx", include_disabled=False))
    return not external or find_universe(hass.data.get("dmx", {}), number) is not None


def _client(hass, connection):
    return BridgeClient(async_get_clientsession(hass), connection["bridge_url"], connection["bridge_token"])


def _draft_store(hass, entry_id):
    key = f"{DOMAIN}.drafts.{entry_id}"
    stores = hass.data.setdefault(f"{DOMAIN}_draft_stores", {})
    if key not in stores:
        stores[key] = (Store(hass, 1, key, private=True), asyncio.Lock())
    return stores[key]


async def async_remove_drafts(hass, entry_id):
    store, lock = _draft_store(hass, entry_id)
    async with lock:
        await store.async_remove()
    hass.data[f"{DOMAIN}_draft_stores"].pop(f"{DOMAIN}.drafts.{entry_id}", None)


class XlightsBeaconConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create or reconfigure the sole controller connection."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(_config_entry):
        return BeaconOptionsFlow()

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return await self._connection("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._connection("reconfigure", user_input, self._get_reconfigure_entry())

    async def _connection(self, step, user_input, entry=None):
        errors = {}
        defaults = {"bridge_url": f"http://127.0.0.1:{DEFAULT_LISTEN_PORT}", "universe": 1}
        if entry is not None:
            defaults.update({key: value for key, value in entry.data.items()
                             if key in {"bridge_url", "controller_host", "universe", "enable_entity"}})
        elif user_input is None:
            if port := await async_local_app_port(self.hass):
                defaults["bridge_url"] = f"http://127.0.0.1:{port}"
            try:
                address = ip_address(await network.async_get_source_ip(self.hass))
            except (HomeAssistantError, ValueError, OSError):
                pass
            else:
                if address.version == 4 and not (address.is_loopback or address.is_unspecified or address.is_link_local
                                                 or address.is_multicast or address.is_reserved):
                    defaults["controller_host"] = str(address)
            if "controller_host" not in defaults and self.hass.config.internal_url:
                defaults["controller_host"] = urlsplit(self.hass.config.internal_url).hostname
        if user_input is not None:
            connection = dict(user_input)
            token = connection.get("bridge_token", "").strip()
            try:
                connection["bridge_url"] = bridge_origin(connection["bridge_url"])
            except ValueError:
                errors["bridge_url"] = "invalid_url"
            if not errors and not token:
                origin = connection["bridge_url"]
                if entry is not None:
                    if origin == entry.data["bridge_url"]:
                        token = entry.data["bridge_token"]
                elif urlsplit(origin).scheme == "http" and urlsplit(origin).hostname == "127.0.0.1":
                    token = await async_local_app_token(self.hass, origin) or ""
            if (len(token) < 24 or not token.isascii() or not token.isprintable()
                    or any(character.isspace() for character in token)):
                errors["bridge_token"] = "invalid_auth"
            else:
                connection["bridge_token"] = token
            try:
                connection["controller_host"] = _controller_host(connection["controller_host"])
                _integer(connection, "universe")
            except ValueError as error:
                errors[str(error)] = "invalid_value"
            if not errors:
                try:
                    await loader.async_get_integration(self.hass, "dmx")
                except loader.IntegrationNotFound:
                    errors["base"] = "receiver_missing"
                if not self.hass.config_entries.async_entries("mqtt"):
                    errors["base"] = "mqtt_missing"
                if not _active_universe(self.hass, connection["universe"]):
                    errors["universe"] = "receiver_universe"
            if not errors:
                try:
                    await _client(self.hass, connection).inventory()
                except BridgeError as error:
                    errors["base"] = error.code
            if not errors:
                connection.setdefault("enable_entity", None)
                if entry is not None:
                    return self.async_update_reload_and_abort(entry, data_updates=connection)
                return self.async_create_entry(title=NAME, data=connection)
            defaults.update({key: value for key, value in user_input.items() if key != "bridge_token"})
        schema = connection_schema.Schema({connection_schema.Required("bridge_url"): TEXT,
                                           connection_schema.Optional("bridge_token"): PASSWORD,
                                           connection_schema.Required("controller_host"): TEXT,
                                           connection_schema.Required("universe"): UNIVERSE,
                                           connection_schema.Optional("enable_entity"): ENABLE})
        return self.async_show_form(step_id=step, errors=errors,
                                    data_schema=self.add_suggested_values_to_schema(schema, defaults))


class BeaconOptionsFlow(config_entries.OptionsFlow):
    """Add lights and make revision-checked inventory changes."""

    def __init__(self):
        self.snapshot = {}
        self.queue = []
        self.cloud_devices = None
        self.cloud_details = {}
        self.manual_device_id = None
        self.pending = None
        self.record = None
        self.group_import = None
        self.group_choices = None
        self.group_operation = None
        self.migration_payload = None
        self.migration_overrides = {}
        self.migration_issues = []
        self.node_candidate = None
        self.node_session = None
        self.edit_pairing = False

    @property
    def bridge(self):
        return _client(self.hass, self.config_entry.data)

    @property
    def universe(self):
        return self.config_entry.data["universe"]

    def _finish(self):
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    def _show_active(self):
        router = self.hass.data.get(DOMAIN)
        return router is not None and router.show_active()

    def _form(self, step, schema=None, errors=None, **placeholders):
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema or {}),
                                    errors=errors or {}, description_placeholders=placeholders)

    def _map(self, inventory=None):
        return channel_map(inventory or self.snapshot, self.config_entry.data["controller_host"])

    def _slots(self, universe, start=None, validator=RGB_START, *, automatic=False):
        if automatic:
            suggestion = {"suggested_value": start} if start is not None else None
            channel = vol.Optional("start_channel", description=suggestion)
        else:
            channel = vol.Required("start_channel", **({"default": start} if start else {}))
        return {vol.Required("universe", default=universe): UNIVERSE, channel: validator}

    def _channels(self, fields, *, exclude=None, automatic=False):
        try:
            _integer(fields, "universe")
            if not automatic or "start_channel" in fields:
                _integer(fields, "start_channel")
        except ValueError as error:
            return {str(error): "invalid_value"}
        number = fields["universe"]
        if not _active_universe(self.hass, number):
            return {"universe": "receiver_universe"}
        start = fields.get("start_channel")
        if start is None:
            # HA may omit the suggested value on an unrelated edit or a membership refresh.
            previous = self._records(exclude[0]).get(exclude[1], {}) if exclude else {}
            if previous.get("universe") == number:
                start = previous.get("start_channel")
            if start is None:
                start = next_rgb_start(self.snapshot, number, exclude)
            if start is None:
                return {"base": "universe_full"}
            fields["start_channel"] = start
        if start + fields.get("width", 3) - 1 > 512:
            return {"start_channel": "invalid_value"}
        if channel_conflict(self.snapshot, fields, exclude):
            return {"start_channel": "channel_taken"}
        return {}

    def _channel_form(self, step, schema, errors, user_input, *, exclude=None, **placeholders):
        hint = ""
        if errors.get("start_channel") == "channel_taken":
            universe, start, width, name, _ = channel_conflict(self.snapshot, user_input, exclude)
            hint = f"Universe {universe:g}, channels {start}–{start + width - 1} are used by {name}. "
            if step != "reserve":
                free = next_rgb_start(self.snapshot, universe, exclude)
                hint += (f"Try channels {free}–{free + 2}. " if free else "Choose another universe. ")
        return self._form(step, schema, errors, conflict=hint, **placeholders)

    def _suggested_start(self, universe, preferred, exclude=None):
        fields = {"universe": universe, "start_channel": preferred}
        if preferred is not None and not self._channels(fields, exclude=exclude):
            return preferred
        return next_rgb_start(self.snapshot, universe, exclude)

    async def _refresh_add_light_inventory(self):
        try:
            self.snapshot = await self.bridge.inventory()
        except BridgeError as error:
            return self._form("refresh", errors={"base": error.code})

    async def _drafts(self, add=(), remove=None, update=None):
        store, lock = _draft_store(self.hass, self.config_entry.entry_id)
        async with lock:
            previous = await store.async_load() or {}
            drafts = dict(previous)
            if remove is not None:
                drafts.pop(remove, None)
            if update and update["id"] in drafts:
                drafts[update["id"]] = update
            for draft in add:
                drafts.setdefault(draft["id"], draft)
            if previous != drafts:
                await store.async_save(drafts)
            self.queue = list(drafts.values())

    @property
    def migration_pending(self):
        legacy = self.hass.data.get("xlights_beacon_legacy", {})
        return (not self.snapshot.get("managed") and
                bool(self.snapshot.get("legacy_targets") or legacy.get("routes") or legacy.get("lamps")))

    async def async_step_init(self, user_input=None):
        del user_input
        try:
            self.snapshot = await self.bridge.inventory()
        except BridgeError as error:
            return self._form("init", errors={"base": error.code})
        await self._drafts()
        if self.migration_pending:
            menu = ["migration", "channel_map"]
        else:
            menu = ["add_lights", "lights", "reservations", "groups", "channel_map"]
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_add_lights(self, _input=None):
        menu = ["manual", "ha_light"]
        if self.config_entry.data.get("tuya_cloud"):
            menu[:0] = ["cloud_lights", "cloud_id"]
            menu.append("cloud_unlink")
        else:
            menu.append("cloud_link")
            if self._localtuya_projects():
                menu.append("cloud_reuse")
        if self.queue:
            menu[:0] = ["continue_drafts", "discard_draft"]
        menu.append("init")
        return self.async_show_menu(step_id="add_lights", menu_options=menu)

    async def async_step_cloud_link(self, user_input=None):
        if self.config_entry.data.get("tuya_cloud"):
            return await self.async_step_add_lights()
        errors = {}
        if user_input is not None:
            credentials = {key: value.strip() for key, value in user_input.items()}
            if all(credentials.values()) and (result := await self._link_cloud(credentials)):
                return result
            errors["base"] = "cloud_failed"
        return self._form("cloud_link", {vol.Required("region"): _select(
            {key: info[0] for key, info in REGIONS.items()}), vol.Required("access_id"): TEXT,
            vol.Required("access_secret"): PASSWORD, vol.Required("uid"): TEXT}, errors)

    def _localtuya_projects(self):
        projects = {}
        for entry in self.hass.config_entries.async_entries("localtuya", include_disabled=False, include_ignore=False):
            data = entry.data
            region = data.get("region")
            if data.get("no_cloud", True) or not isinstance(region, str):
                continue
            region = {"ea": "us-east", "we": "eu-west"}.get(region, region)
            if region not in REGIONS:
                continue
            fields = {"access_id": data.get("client_id"), "access_secret": data.get("client_secret"),
                      "uid": data.get("user_id")}
            if all(isinstance(value, str) and value.strip() for value in fields.values()):
                projects[entry.entry_id] = {"region": region, **{key: value.strip() for key, value in fields.items()}}
        return projects

    async def _link_cloud(self, credentials):
        try:
            devices = await TuyaCloud(async_get_clientsession(self.hass), credentials).devices()
        except CloudError:
            return None
        if self.config_entry.data.get("tuya_cloud"):
            return await self.async_step_add_lights()
        self.cloud_devices = devices
        self.cloud_details.clear()
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, "tuya_cloud": credentials})
        return await self.async_step_cloud_lights()

    async def async_step_cloud_reuse(self, user_input=None):
        if self.config_entry.data.get("tuya_cloud"):
            return await self.async_step_add_lights()
        projects = self._localtuya_projects()
        if not projects:
            return await self.async_step_cloud_link()
        errors = {}
        if user_input is not None:
            credentials = projects.get(user_input["project"])
            if credentials and (result := await self._link_cloud(credentials)):
                return result
            errors["base"] = "cloud_failed"
        labels = {id: f"LocalTuya project {number} ({REGIONS[project['region']][0]})"
                  for number, (id, project) in enumerate(projects.items(), 1)}
        default = {"default": next(iter(projects))} if len(projects) == 1 else {}
        return self._form("cloud_reuse", {vol.Required("project", **default): _select(labels)}, errors)

    async def async_step_cloud_unlink(self, user_input=None):
        if user_input is not None:
            data = dict(self.config_entry.data)
            data.pop("tuya_cloud", None)
            self.hass.config_entries.async_update_entry(self.config_entry, data=data)
            self.cloud_devices = None
            self.cloud_details.clear()
            return await self.async_step_add_lights()
        return self._form("cloud_unlink")

    async def _cloud_devices(self):
        if self.cloud_devices is None:
            credentials = self.config_entry.data.get("tuya_cloud")
            self.cloud_devices = (await TuyaCloud(async_get_clientsession(self.hass), credentials).devices()
                                  if credentials else [])
        return self.cloud_devices

    async def _exclude_configured_pairings(self, devices):
        if not any(lamp["transport"] == "beacon" and not lamp["id"].startswith("tuya_")
                   for lamp in self.snapshot["lamps"]):
            return devices
        keys = {}
        for device in devices:
            key = device.get("local_key")
            if not _valid_local_key(key):
                try:
                    key = (await self._cloud_device(device["id"])).get("local_key")
                except CloudError:
                    continue
            if _valid_local_key(key):
                keys[device["id"]] = key
        try:
            matched = await self.bridge.match_pairings(keys.values())
        except BridgeError as error:
            if error.code == "unsupported_bridge":
                return devices  # Older bridges can still exclude cloud IDs and unsupported products.
            raise
        return [device for device in devices if keys.get(device["id"]) not in matched]

    async def async_step_cloud_lights(self, user_input=None):
        active_ids = {item["id"] for item in self.snapshot["lamps"] + self.queue}
        try:
            devices = [device for device in await self._cloud_devices()
                       if bluetooth_light(device)
                       and cloud_lamp_id(device["id"]) not in active_ids]
            devices = await self._exclude_configured_pairings(devices)
        except CloudError:
            return self._form("cloud_lights", errors={"base": "cloud_failed"})
        except BridgeError as error:
            return self._form("cloud_lights", errors={"base": error.code})
        candidates = {}
        for device in devices:
            parts = [device.get("name") or "Tuya light", device.get("model") or device.get("product_name")]
            if not known_p2_device(device):
                parts.append("verify Beacon P2")
            candidates[device["id"]] = ", ".join(str(part) for part in parts if part)
        if not candidates:
            self.cloud_devices = None
            self.cloud_details.clear()
            return self.async_show_menu(step_id="no_cloud_lights", menu_options=[
                "cloud_lights", "cloud_id", "ha_light", "add_lights",
            ])
        if user_input is not None and user_input.get("devices"):
            if drafts := selected_drafts(devices, user_input["devices"], active_ids):
                await self._drafts(add=drafts)
                return await self.async_step_continue_drafts()
        return self._form("cloud_lights", {vol.Required("devices", default=list): _select(candidates, True)})

    async def async_step_cloud_id(self, user_input=None):
        errors = {}
        device_id = ""
        if user_input is not None:
            device_id = user_input["device_id"].strip()
            if not valid_device_id(device_id):
                errors["device_id"] = "tuya_device_id"
            elif cloud_lamp_id(device_id) in {row["id"] for row in self.snapshot["lamps"] + self.queue}:
                errors["device_id"] = "tuya_already_queued"
            else:
                if self.cloud_details.get(device_id) is None:
                    self.cloud_details.pop(device_id, None)
                try:
                    detail = await self._cloud_device(device_id)
                except CloudError:
                    self.manual_device_id = device_id
                    return self.async_show_menu(step_id="cloud_id_unavailable", menu_options=[
                        "cloud_id_manual", "cloud_id", "add_lights",
                    ])
                if not lighting_device(detail):
                    errors["device_id"] = "tuya_not_light"
                elif detail.get("protocol") and not bluetooth_light(detail):
                    errors["device_id"] = "tuya_not_bluetooth"
                else:
                    try:
                        if not await self._exclude_configured_pairings([detail]):
                            errors["device_id"] = "tuya_already_queued"
                    except BridgeError as error:
                        errors["base"] = error.code
                    if not errors:
                        name = next((detail[field].strip() for field in ("custom_name", "name", "product_name")
                                     if isinstance(detail.get(field), str) and detail[field].strip()), "Tuya bulb")
                        return await self._queue_device_id(device_id, name, "device")
        return self._form("cloud_id", {vol.Required("device_id", default=device_id): TEXT}, errors)

    async def async_step_cloud_id_manual(self, _input=None):
        return await self._queue_device_id(self.manual_device_id, "Tuya bulb", "manual")

    async def _queue_device_id(self, device_id, name, lookup):
        await self._drafts(add=[{"id": cloud_lamp_id(device_id), "device_id": device_id, "name": name,
                                 "lookup": lookup}])
        self.manual_device_id = None
        return await self.async_step_continue_drafts()

    async def async_step_manual(self, user_input=None):
        if user_input is not None and (name := user_input["name"].strip()):
            await self._drafts(add=[{"id": "beacon_" + uuid4().hex, "name": name}])
            return await self.async_step_continue_drafts()
        return self._form("manual", {vol.Required("name"): TEXT}, {"name": "invalid_value"} if user_input else {})

    async def async_step_discard_draft(self, user_input=None):
        if user_input is not None:
            await self._drafts(remove=user_input["id"])
            return await self.async_step_add_lights()
        return self._form("discard_draft", {vol.Required("id"): _select(
            {item["id"]: item["name"] for item in self.queue})})

    async def _cloud_device(self, device_id):
        credentials = self.config_entry.data.get("tuya_cloud")
        if credentials and device_id not in self.cloud_details:
            try:
                self.cloud_details[device_id] = await TuyaCloud(
                    async_get_clientsession(self.hass), credentials).device(device_id)
            except CloudError:
                self.cloud_details[device_id] = None
        detail = self.cloud_details.get(device_id)
        if detail is None:
            raise CloudError
        return detail

    async def _draft_device(self, draft):
        if not draft.get("device_id") or draft.get("lookup") == "manual":
            return {}
        device_id = draft["device_id"]
        if draft.get("lookup") == "device":
            detail = await self._cloud_device(device_id)
            return detail if lighting_device(detail) else {}
        device = next((row for row in await self._cloud_devices() if row["id"] == device_id), {})
        if (device and (not node_id(device.get("node_id")) or not _valid_local_key(device.get("local_key"))
                        or (not self.snapshot.get("mesh_key_available") and not _device_beacon_key(device)))):
            try:
                detail = await self._cloud_device(device_id)
            except CloudError:
                return device
            result = {**device, **{key: value for key, value in detail.items() if value}}
            for field, valid in (("node_id", node_id), ("local_key", _valid_local_key)):
                if valid(device.get(field)):
                    result[field] = device[field]
            result["beacon_key"] = _device_beacon_key(device) or _device_beacon_key(detail)
            return result
        return device

    async def async_step_continue_drafts(self, _input=None):
        active = {item["id"] for item in self.snapshot["lamps"]}
        while self.queue and self.queue[0]["id"] in active:
            await self._drafts(remove=self.queue[0]["id"])
        if not self.queue:
            return await self.async_step_channel_map()
        self.node_candidate = self.node_session = None
        self.edit_pairing = False
        try:
            source = await self._draft_device(self.queue[0])
        except CloudError:
            source = {}
        if node_id(source.get("node_id")):
            return await self.async_step_beacon()
        needs_key = not self.snapshot.get("mesh_key_available") and not _device_beacon_key(source)
        mesh = ("This bridge needs the owner-provisioned 32-digit hexadecimal Beacon mesh key for this bulb."
                if needs_key else "")
        return self.async_show_menu(step_id="continue_drafts", menu_options=["discover_node", "beacon", "add_lights"],
                                    description_placeholders={"name": self.queue[0]["name"], "mesh": mesh})

    async def async_step_discover_node(self, user_input=None):
        if user_input is None:
            return self._form("discover_node", name=self.queue[0]["name"])
        if self._show_active():
            return self._node_form("pause_xlights", False)
        try:
            result = await self.bridge.node_discovery()
        except BridgeError as error:
            return self._node_form(error.code, False)
        session = result.get("session")
        if result.get("ok") is not True or not isinstance(session, str) or not session:
            return self._node_form("discovery_unavailable", False)
        self.node_session = session
        return self._node_form()

    def _node_form(self, error=None, listening=True):
        actions = {"check": "Check for the bulb"} if listening else {"restart": "Start a new search"}
        actions["manual"] = "Enter the node ID manually"
        return self._form("check_node", {vol.Required("action"): _select(actions)},
                          {"base": error} if error else {}, name=self.queue[0]["name"])

    async def async_step_check_node(self, user_input=None):
        action = user_input["action"]
        if action == "manual":
            return await self.async_step_beacon()
        if action == "restart":
            return await self.async_step_discover_node()
        try:
            result = await self.bridge.node_discovery(self.node_session)
        except BridgeError as error:
            return self._node_form(error.code)
        status = result.get("state")
        if status == "found" and (address := node_id(result.get("node_id"))):
            self.node_candidate = address
            return await self.async_step_beacon()
        if status == "listening":
            return self._node_form("discovery_listening")
        return self._node_form({"ambiguous": "discovery_ambiguous", "expired": "discovery_expired"}.get(
            status, "discovery_unavailable"), False)

    async def async_step_beacon(self, user_input=None):
        if not self.queue:
            return await self.async_step_channel_map()
        if error := await self._refresh_add_light_inventory():
            return error
        draft = self.queue[0]
        proposed_universe = draft.get("universe", self.universe)
        start = draft.get("start_channel")
        source, errors = {}, {}
        try:
            source = await self._draft_device(draft)
        except CloudError:
            errors["base"] = "cloud_manual"
        supplied_node = self.node_candidate or node_id(source.get("node_id"))
        unknown_p2 = draft.get("device_id") and not known_p2_device(source)
        device_local_key = source.get("local_key")
        local_key_required = not _valid_local_key(device_local_key)
        device_mesh_key = _device_beacon_key(source)
        mesh_key_required = not self.snapshot.get("mesh_key_available") and not device_mesh_key
        if user_input is not None:
            fields = dict(user_input)
            errors = self._channels(fields, automatic=True)
            name = fields["name"].strip()
            typed_node = fields.get("node_id", "").strip()
            address = node_id(typed_node) if typed_node else supplied_node
            local_key = fields.get("local_key") or device_local_key
            beacon_key = fields.get("beacon_key", "").strip() or device_mesh_key
            if not name:
                errors["name"] = "invalid_value"
            if not address:
                errors["node_id"] = "node_needed"
            if not _valid_local_key(local_key):
                errors["local_key"] = "local_key_needed"
            if (beacon_key or mesh_key_required) and not _valid_beacon_key(beacon_key):
                errors["beacon_key"] = "invalid_beacon_key"
            if unknown_p2 and not fields.get("confirmed_p2"):
                errors["confirmed_p2"] = "confirm_p2"
            if not errors:
                public = {**draft, "name": name, "universe": fields["universe"],
                          "start_channel": fields["start_channel"]}
                await self._drafts(update=public)
                self.pending = {key: public[key] for key in ("id", "name", "universe", "start_channel")}
                self.pending.update(transport="beacon", node_id=address, local_key=local_key)
                if beacon_key:
                    self.pending["beacon_key"] = beacon_key
                return await self._identify_draft()
            if name:
                draft = {**draft, "name": name}
            if address:
                supplied_node = address
            proposed_universe, start = fields["universe"], fields.get("start_channel")
        start = self._suggested_start(proposed_universe, start)
        if start is None:
            errors.setdefault("base", "universe_full")
        address_field = (vol.Optional("node_id", default=supplied_node) if supplied_node
                         else vol.Required("node_id"))
        schema = {vol.Required("name", default=draft["name"]): TEXT, address_field: TEXT}
        if local_key_required or self.edit_pairing or "local_key" in errors:
            key_field = vol.Required if local_key_required else vol.Optional
            schema[key_field("local_key")] = PASSWORD
        if mesh_key_required or self.edit_pairing or "beacon_key" in errors:
            mesh_field = vol.Required if mesh_key_required else vol.Optional
            schema[mesh_field("beacon_key")] = PASSWORD
        schema.update(self._slots(proposed_universe, start, automatic=True))
        if unknown_p2:
            schema[vol.Required("confirmed_p2", default=bool(user_input and user_input.get("confirmed_p2")))] = bool
        return self._channel_form("beacon", schema, errors, user_input, name=draft["name"], count=str(len(self.queue)))

    async def _identify_draft(self):
        if self._show_active():
            return self._form("identify", self._identify_actions(False), {"base": "pause_xlights"},
                              name=self.pending["name"])
        try:
            result = await self.bridge.identify(lamp=self.pending)
        except BridgeError as error:
            return self._form("identify", self._identify_actions(False), {"base": error.code},
                              name=self.pending["name"])
        if result.get("ok") is not True or type(result.get("source_id")) is not int:
            return self._form("identify", self._identify_actions(False), {"base": "identify_failed"},
                              name=self.pending["name"])
        self.pending["source_id"] = result["source_id"]
        return self._form("identify", self._identify_actions(True), name=self.pending["name"])

    def _identify_actions(self, sent):
        actions = {"repeat": "Send Identify", "edit": "Change pairing or channels", "pause": "Finish later"}
        if sent:
            actions = {"save": "I saw the intended bulb respond. Save it", **actions}
        return {vol.Required("action"): _select(actions)}

    async def async_step_identify(self, user_input=None):
        action = user_input["action"]
        if action == "repeat":
            return await self._identify_draft()
        if action == "pause":
            return self._finish()
        if action == "edit":
            self.node_candidate = self.pending["node_id"]
            self.pending = None
            self.edit_pairing = True
            return await self.async_step_beacon()
        if action != "save" or "source_id" not in self.pending:
            return self._form("identify", self._identify_actions(False), name=self.pending["name"])
        try:
            self.snapshot = await self.bridge.change(self.snapshot["revision"], "upsert", lamp=self.pending)
        except BridgeError as error:
            if error.code == "conflict":
                self.pending = None
                return self._form("refresh", errors={"base": "conflict"})
            return self._form("identify", self._identify_actions(True), {"base": error.code},
                              name=self.pending["name"])
        await self._drafts(remove=self.pending["id"])
        self.pending = None
        return await self.async_step_continue_drafts()

    async def async_step_refresh(self, _input=None):
        return await self.async_step_init()

    def _ha_lights(self):
        registry = er.async_get(self.hass)
        result = {}
        for entity in registry.entities.values():
            if (entity.domain != "light" or entity.disabled or entity.platform == "dmx"
                    or entity.unique_id.startswith("tuya_beacon_")):
                continue
            state = self.hass.states.get(entity.entity_id)
            modes = (state.attributes if state else {}).get("supported_color_modes") or (
                entity.capabilities or {}).get("supported_color_modes", [])
            if RGB_MODES.intersection(modes):
                result[entity.entity_id] = entity
        return result

    async def async_step_ha_light(self, user_input=None):
        if error := await self._refresh_add_light_inventory():
            return error
        entities = self._ha_lights()
        available = {entity_id: entry for entity_id, entry in entities.items()
                     if all(lamp.get("entity_registry_id") != entry.id for lamp in self.snapshot["lamps"])}
        if not available:
            return self.async_show_menu(step_id="no_ha_lights", menu_options=["ha_light", "lights", "add_lights"])
        errors = {}
        number, start = self.universe, None
        if user_input is not None:
            fields = dict(user_input)
            errors = self._channels(fields, automatic=True)
            number, start = fields["universe"], fields.get("start_channel")
            entity = available.get(fields.pop("entity"))
            if entity is None:
                errors["entity"] = "unavailable_light"
            if not errors:
                lamp = {"id": f"ha_{entity.id}", "entity_registry_id": entity.id, "transport": "ha",
                        "name": entity.name or entity.original_name or entity.entity_id, **fields}
                return await self._change("channel_map", "upsert", lamp=lamp)
        start = self._suggested_start(number, start)
        if start is None:
            errors.setdefault("base", "universe_full")
        selected = (user_input or {}).get("entity")
        entity_field = vol.Required("entity", **({"default": selected} if selected in available else {}))
        schema = {entity_field: selector.EntitySelector({"include_entities": list(available)}),
                  **self._slots(number, start, automatic=True)}
        return self._channel_form("ha_light", schema, errors, user_input)

    async def _change(self, step, operation, **fields):
        try:
            self.snapshot = await self.bridge.change(self.snapshot["revision"], operation, **fields)
        except BridgeError as error:
            return self._form("refresh", errors={"base": error.code})
        return await getattr(self, f"async_step_{step}")()

    async def async_step_channel_map(self, user_input=None):
        if user_input is not None:
            return await self.async_step_init()
        return self._form("channel_map", {vol.Optional("mapping", default=self._map()): MULTILINE})

    async def async_step_lights(self, _input=None):
        menu = ["select_light", "remove_light", "init"] if self.snapshot["lamps"] else ["add_lights", "init"]
        return self.async_show_menu(step_id="lights", menu_options=menu)

    def _records(self, key):
        return {record["id"]: record for record in self.snapshot[key]}

    def _labels(self, key, records):
        available = beacon_ids(self.snapshot) if key == "groups" else None
        labels = {}
        for id_, row in records.items():
            parts = [row.get("name", id_)]
            if key == "lamps":
                if row["transport"] == "beacon":
                    address = node_id(row.get("node_id"))
                    parts.append(f"Beacon {address}" if address else "Beacon")
                else:
                    parts.append("Home Assistant")
                if not row.get("mapped", True):
                    parts.append("Channels unassigned")
            elif key == "groups":
                parts.extend([row["address"], group_status(row, available)])
            if (start := row.get("start_channel")) is not None:
                parts.append(f"Universe {row['universe']} · {start}–{start + row.get('width', 3) - 1}")
            labels[id_] = " · ".join(parts)
        return labels

    async def async_step_select_light(self, user_input=None):
        records = self._records("lamps")
        if user_input is not None:
            self.record = records[user_input["id"]]
            return await self.async_step_edit_light()
        return self._form("select_light", {vol.Required("id"): _select(self._labels("lamps", records))})

    async def async_step_edit_light(self, user_input=None):
        lamp = self.record
        exclude = ("lamps", lamp["id"])
        errors = {}
        if user_input is not None:
            fields = dict(user_input)
            identify = fields.pop("identify", False)
            if identify and lamp["transport"] == "beacon":
                if self._show_active():
                    errors["base"] = "pause_xlights"
                else:
                    try:
                        await self.bridge.identify(id=lamp["id"])
                    except BridgeError as error:
                        errors["base"] = error.code
                return self._form("existing_identify", errors=errors, name=lamp["name"])
            if fields["mapped"]:
                errors = self._channels(fields, exclude=exclude, automatic=True)
            if not fields["name"].strip():
                errors["name"] = "invalid_value"
            if not errors:
                updated = {**lamp, **fields}
                if not fields["mapped"]:
                    updated.pop("start_channel", None)
                    updated.pop("universe", None)
                return await self._change("lights", "upsert", lamp=updated)
        draft = {**lamp, **(user_input or {})}
        number = draft.get("universe", self.universe)
        start = self._suggested_start(number, draft.get("start_channel"), exclude)
        schema = {vol.Required("name", default=draft["name"]): TEXT,
                  vol.Required("mapped", default=draft.get("mapped", True)): bool,
                  **self._slots(number, start, automatic=True)}
        if lamp["transport"] == "beacon":
            schema[vol.Optional("identify", default=False)] = bool
        return self._channel_form("edit_light", schema, errors, user_input, exclude=exclude)

    async def async_step_existing_identify(self, _input=None):
        return await self.async_step_edit_light()

    async def _remove(self, step, key, operation, user_input):
        if user_input is not None:
            menu = "lights" if key == "lamps" else key
            if not user_input.get("confirm"):
                return await getattr(self, f"async_step_{menu}")()
            return await self._change(menu, operation, id=user_input["id"])
        return self._form(step, {vol.Required("id"): _select(self._labels(key, self._records(key))),
                                 vol.Required("confirm", default=False): bool})

    async def async_step_remove_light(self, user_input=None):
        return await self._remove("remove_light", "lamps", "remove", user_input)

    async def async_step_reservations(self, _input=None):
        menu = ["reserve", "channel_map", "init"]
        if self.snapshot["reservations"]:
            menu[:0] = ["unreserve"]
        return self.async_show_menu(step_id="reservations", menu_options=menu)

    async def async_step_reserve(self, user_input=None):
        errors = {}
        if user_input is not None:
            fields = dict(user_input)
            try:
                _integer(fields, "width")
            except ValueError:
                errors["width"] = "invalid_value"
            errors.update(self._channels(fields))
            if not fields["name"].strip():
                errors["name"] = "invalid_value"
            if not errors:
                return await self._change("reservations", "reserve",
                                          reservation={"id": "reservation_" + uuid4().hex, **fields})
        draft = user_input or {}
        schema = {vol.Required("name", default=draft.get("name", "")): TEXT,
                  **self._slots(draft.get("universe", self.universe), draft.get("start_channel"), SLOT),
                  vol.Required("width", default=draft.get("width", 3)): SLOT}
        return self._channel_form("reserve", schema, errors, user_input)

    async def async_step_unreserve(self, user_input=None):
        return await self._remove("unreserve", "reservations", "unreserve", user_input)

    async def async_step_groups(self, _input=None):
        self.group_choices = None
        self.group_import = None
        menu = ["init"]
        if len(beacon_ids(self.snapshot)) >= 2:
            menu.insert(0, "new_group")
            if self.config_entry.data.get("tuya_cloud"):
                menu.insert(0, "group_cloud")
        else:
            menu.insert(0, "add_lights")
        if self.snapshot["groups"]:
            menu[:0] = ["select_group", "remove_group"]
        if self._pilot_groups():
            menu.insert(0, "pilot_group")
        return self.async_show_menu(step_id="groups", menu_options=menu)

    def _pilot_groups(self):
        active = beacon_ids(self.snapshot)
        return {id: group for id, group in self._records("groups").items() if set(group["members"]) <= active}

    async def async_step_new_group(self, _input=None):
        self.record = None
        return await self.async_step_group_profile()

    async def async_step_select_group(self, user_input=None):
        records = self._records("groups")
        if user_input is not None:
            self.record = records[user_input["id"]]
            return await self.async_step_group_profile()
        return self._form("select_group", {vol.Required("id"): _select(self._labels("groups", records))})

    def _group_member_label(self, lamp):
        address = node_id(lamp.get("node_id"))
        return f"{lamp['name']} ({lamp['id']}{', ' + address if address else ''})"

    def _group_control_fields(self, user_input):
        group = self.record or {}
        draft = {**group, **(user_input or {})}
        universe = draft.get("universe") or self.universe
        start = self._suggested_start(universe, draft.get("start_channel"), ("groups", group.get("id")))
        return {
            vol.Required("ha_control", default=draft.get("ha_control", False)): bool,
            vol.Required("map_xlights", default=draft.get("map_xlights", group.get("start_channel") is not None)): bool,
            **self._slots(universe, start, automatic=True),
        }

    def _validate_group(self, fields):
        group = self.record or {}
        errors = {}
        address = _group_address(fields.get("address") or group.get("address"))
        if not address:
            errors["address"] = "invalid_group_address"
        else:
            fields["address"] = address
        for other in self.snapshot["groups"]:
            if other["id"] == group.get("id"):
                continue
            if address and other["address"] == address:
                errors["address"] = "group_address_taken"
            if fields.get("tuya_id") and fields["tuya_id"] == other.get("tuya_id"):
                errors["tuya_id"] = "tuya_group_id_taken"
        if ("local_key" in fields or not group) and not _valid_local_key(fields.get("local_key")):
            errors["local_key"] = "local_key_needed"
        if ("beacon_key" in fields or not group) and not _valid_beacon_key(fields.get("beacon_key")):
            errors["beacon_key"] = "invalid_beacon_key"
        if "map_xlights" in fields:
            mapped = fields.pop("map_xlights")
            if (mapped or fields.get("ha_control")) and self.snapshot.get("group_controls") is not True:
                errors["base"] = "group_controls_upgrade"
            elif mapped:
                errors.update(self._channels(fields, exclude=("groups", group.get("id")), automatic=True))
            else:
                fields.update(universe=None, start_channel=None)
        return errors

    async def _save_group(self, profile):
        try:
            self.snapshot = await self.bridge.change(self.snapshot["revision"], "upsert_group", group=profile)
        except BridgeError as error:
            return self._form("refresh", errors={"base": error.code})
        self.group_import = self.group_choices = None
        self.record = self._records("groups")[profile["id"]]
        if pending_group_tests(self.record):
            return await self.async_step_group_test()
        return await self.async_step_groups()

    async def async_step_group_profile(self, user_input=None):
        group = self.record or {}
        errors = {}
        choices = {lamp["id"]: self._group_member_label(lamp) for lamp in self.snapshot["lamps"]
                   if lamp["transport"] == "beacon"}
        if user_input is not None:
            fields = {key: val for key, val in user_input.items() if val != ""}
            if len(set(fields["members"])) < 2 or not set(fields["members"]).issubset(choices):
                errors["members"] = "group_members"
            if not re.fullmatch(r"[a-z0-9_]{1,80}", fields.get("id", "")):
                errors["id"] = "invalid_group_id"
            elif group and fields["id"] != group["id"]:
                errors["id"] = "group_id_fixed"
            elif not group and fields["id"] in self._records("groups"):
                errors["id"] = "group_id_taken"
            if "tuya_id" in fields and not re.fullmatch(r"[0-9]{1,20}", fields["tuya_id"].strip()):
                errors["tuya_id"] = "invalid_tuya_group_id"
            fields["tuya_id"] = fields["tuya_id"].strip() if "tuya_id" in fields else None
            errors.update(self._validate_group(fields))
            if not errors:
                return await self._save_group(fields)
        credential = vol.Optional if group else vol.Required
        draft = {**group, **(user_input or {})}
        if "tuya_id" not in draft and (match := re.fullmatch(r"tuya_group_([0-9]{1,20})", group.get("id", ""))):
            draft["tuya_id"] = match[1]
        exclude = ("groups", group.get("id"))
        schema = {
            vol.Required("id", default=group.get("id", draft.get("id", ""))): TEXT,
            vol.Optional("name", default=draft.get("name", group.get("id", ""))): TEXT,
            vol.Optional("tuya_id", **({"default": draft["tuya_id"]} if draft.get("tuya_id") else {})): TEXT,
            vol.Required("members", default=[id_ for id_ in draft.get("members", []) if id_ in choices]): _select(choices, True),
            credential("address", **({"default": draft["address"]} if draft.get("address") else {})): TEXT,
            credential("local_key"): PASSWORD, credential("beacon_key"): PASSWORD,
            **self._group_control_fields(user_input),
        }
        return self._channel_form("group_profile", schema, errors, user_input, exclude=exclude)

    async def async_step_remove_group(self, user_input=None):
        return await self._remove("remove_group", "groups", "remove_group", user_input)

    def _group_picker(self, error=None):
        choices = {id_: f"{group['name']} ({id_}, {len(group['members'])} lights)"
                   for id_, group in self.group_choices.items()}
        schema = {vol.Optional("group"): _select(choices)} if choices else {}
        schema[vol.Optional("group_id")] = TEXT
        return self._form("group_cloud", schema, {"base": error} if error else {})

    async def async_step_group_cloud(self, user_input=None):
        cloud = TuyaCloud(async_get_clientsession(self.hass), self.config_entry.data["tuya_cloud"])
        if self.group_choices is None:
            try:
                self.group_choices = await cloud.groups()
            except CloudError:
                self.group_choices = {}
                return self._group_picker("cloud_group_failed")
        if user_input is None:
            return self._group_picker()
        typed = user_input.get("group_id", "").strip()
        selected = user_input.get("group")
        if not (typed or selected) or (typed and selected and typed != selected):
            return self._group_picker("choose_one_group")
        group_id = typed or selected
        if not re.fullmatch(r"[0-9]{1,20}", group_id):
            return self._group_picker("invalid_tuya_group_id")
        try:
            profile = self.group_choices.get(group_id) or await cloud.group(group_id)
            members = await self._cloud_group_members(cloud, profile["members"])
        except CloudError:
            return self._group_picker("cloud_group_failed")
        except BridgeError as error:
            return self._group_picker(error.code)
        if not members or len(set(members)) != len(members):
            return self._group_picker("cloud_group_members")

        group_slug = "tuya_group_" + group_id
        address = _group_address(profile.get("address"))
        groups = self._records("groups")
        existing = next((row for row in groups.values() if row.get("tuya_id") == group_id), {})
        if not existing and group_slug in groups and not groups[group_slug].get("tuya_id"):
            existing = groups[group_slug]
        if not existing and address:
            existing = next((row for row in groups.values() if row.get("address") == address
                             and not row.get("tuya_id") and set(row["members"]) == set(members)), {})
        if not existing and group_slug in groups:
            return self._group_picker("group_id_taken")
        self.record = existing
        self.group_import = {**profile, "id": existing.get("id", group_slug), "tuya_id": group_id,
                             "name": existing.get("name", profile["name"]),
                             "address": existing.get("address", address), "members": members}
        return await self.async_step_group_cloud_confirm()

    async def _cloud_group_members(self, cloud, device_ids):
        lamps = beacon_ids(self.snapshot)
        registered = {id_: cloud_lamp_id(id_) for id_ in device_ids if cloud_lamp_id(id_) in lamps}
        if len(registered) < len(device_ids) and any(not id_.startswith("tuya_") for id_ in lamps):
            keys = {}
            for id_ in device_ids:
                if id_ not in registered:
                    key = (await cloud.device(id_)).get("local_key")
                    if _valid_local_key(key):
                        keys[id_] = key
            matches = await self.bridge.match_pairings(keys.values(), include_ids=True)
            registered.update((id_, matches[key]) for id_, key in keys.items() if matches.get(key) in lamps)
        return [registered[id_] for id_ in device_ids] if len(registered) == len(device_ids) else None

    async def async_step_group_cloud_confirm(self, user_input=None):
        profile = dict(self.group_import)
        errors = {}
        if self.record:
            for key in ("local_key", "beacon_key"):
                profile.pop(key, None)
        has_local = bool(self.record) or _valid_local_key(profile.get("local_key"))
        has_mesh = bool(self.record) or _valid_beacon_key(profile.get("beacon_key"))
        if user_input is not None:
            profile.update({key: user_input[key] for key in ("address", "local_key", "beacon_key", "ha_control",
                                                             "map_xlights", "universe", "start_channel")
                            if key in user_input})
            errors.update(self._validate_group(profile))
            if not user_input.get("confirm"):
                errors["confirm"] = "confirm_membership"
            if not errors:
                return await self._save_group(profile)
        lamps = self._records("lamps")
        address = profile.get("address")
        schema = {vol.Required("address", **({"default": address} if address else {})): TEXT}
        if not has_local:
            schema[vol.Required("local_key")] = PASSWORD
        if not has_mesh:
            schema[vol.Required("beacon_key")] = PASSWORD
        if self.snapshot.get("group_controls") is True:
            schema.update(self._group_control_fields(user_input))
        schema[vol.Required("confirm", default=False)] = bool
        return self._channel_form(
            "group_cloud_confirm", schema, errors, user_input, exclude=("groups", (self.record or {}).get("id")),
            group=f"{profile['name']} ({profile['tuya_id']})",
            members=", ".join(self._group_member_label(lamps[id_]) for id_ in profile["members"]),
        )

    async def async_step_pilot_group(self, user_input=None):
        records = self._pilot_groups()
        if user_input is not None:
            self.record = records[user_input["id"]]
            return await self.async_step_group_test()
        return self._form("pilot_group", {vol.Required("id"): _select(self._labels("groups", records))})

    def _test_group_details(self):
        lamps = self._records("lamps")
        return {"group": self.record.get("name", self.record["id"]),
                "members": ", ".join(lamps[id_]["name"] for id_ in self.record["members"])}

    async def async_step_group_test(self, user_input=None):
        errors = {}
        if user_input is not None:
            operation = user_input["operation"]
            if operation == "later":
                return await self.async_step_groups()
            if self._show_active():
                errors["base"] = "pause_xlights"
            else:
                try:
                    result = await self.bridge.pilot_group(self.record, operation)
                except BridgeError as error:
                    errors["base"] = error.code
                else:
                    if result.get("ok") is not True:
                        errors["base"] = "group_pilot_needed"
            if not errors:
                self.group_operation = operation
                return await self.async_step_confirm_group()
        pending = pending_group_tests(self.record)
        actions = {op: GROUP_OPS[op] for op in pending}
        actions.update({op: f"Repeat {label}" for op, label in GROUP_OPS.items() if op not in pending})
        actions["later"] = "Return to groups without sending a test"
        return self._form("group_test", {vol.Required("operation"): _select(actions)}, errors,
                          status=group_status(self.record), **self._test_group_details())

    async def async_step_confirm_group(self, user_input=None):
        if user_input is not None:
            if user_input.get("confirm"):
                fields = {"id": self.record["id"], "members": self.record["members"],
                          "verified": sorted(set(self.record.get("verified", ())) | {self.group_operation}),
                          "confirmed": True}
                try:
                    self.snapshot = await self.bridge.change(self.snapshot["revision"], "verify_group", **fields)
                except BridgeError as error:
                    return self._form("refresh", errors={"base": error.code})
                self.record = self._records("groups")[self.record["id"]]
                if pending_group_tests(self.record):
                    return await self.async_step_group_test()
            return await self.async_step_groups()
        return self._form("confirm_group", {vol.Required("confirm", default=False): bool},
                          operation=GROUP_OPS[self.group_operation], **self._test_group_details())

    async def async_step_migration(self, user_input=None):
        if user_input is not None:
            if self.migration_payload and user_input.get("confirm"):
                try:
                    self.snapshot = await self.bridge.change(self.snapshot["revision"], "import",
                                                             **self.migration_payload)
                except BridgeError as error:
                    return self._form("refresh", errors={"base": error.code})
                self.migration_payload = None
                return await self.async_step_channel_map()
            return await self.async_step_init()
        payload, issues, missing = migration_plan(self.hass, self.snapshot, self.migration_overrides)
        self.migration_issues = [*issues, *(f"Enter the existing channel range for {name} ({fixture})."
                                             for fixture, name in missing.items())]
        if self.migration_issues:
            return await self.async_step_migration_issues()
        self.migration_payload = {key: value for key, value in payload.items()
                                  if key not in {"op", "revision", "preview"}}
        try:
            preview = await self.bridge.change(self.snapshot["revision"], "import", preview=True,
                                               **self.migration_payload)
        except BridgeError as error:
            self.migration_payload = None
            if error.code == "channel_taken":
                self.migration_issues = ["Existing channel ranges overlap. Check the RGB assignments and reservations."]
                return await self.async_step_migration_issues()
            return self._form("refresh", errors={"base": error.code})
        schema = {vol.Optional("mapping", default=self._map(preview)): MULTILINE,
                  vol.Required("confirm", default=False): bool}
        return self._form("migration", schema)

    async def async_step_migration_issues(self, user_input=None):
        legacy = self.hass.data.get("xlights_beacon_legacy", {})
        fixtures = {row["entity_id"][0]: row["entity_id"][1] for row in legacy.get("routes", [])
                    if len(row.get("entity_id", [])) == 2 and not row.get("variables", {}).get("beacon_id")}
        if user_input is not None:
            if not fixtures:
                return await self.async_step_init()
            fields = dict(user_input)
            fixture = fields.pop("fixture")
            try:
                _integer(fields, "universe", "start_channel")
            except ValueError as error:
                errors = {str(error): "invalid_value"}
            else:
                errors = {} if _active_universe(self.hass, fields["universe"]) else {"universe": "receiver_universe"}
            fields.pop("issues", None)
            if not errors:
                self.migration_overrides[fixture] = fields
                return await self.async_step_migration()
        else:
            errors = {}
        schema = {vol.Optional("issues", default="\n".join(self.migration_issues)): MULTILINE}
        if fixtures:
            schema[vol.Required("fixture")] = _select({id: f"{name} ({id})" for id, name in fixtures.items()})
            schema.update(self._slots(self.universe))
        return self._form("migration_issues", schema, errors)

"""Route merged sACN frames to the configured Beacon and Home Assistant lights."""
import asyncio
import json
import logging
import re
from collections import defaultdict
from datetime import timedelta
from functools import partial
from uuid import uuid4

import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started

from .client import BridgeClient, BridgeError
from .devices import sync_lamp_devices
from .frames import (
    FramePublisher,
    LightDispatcher,
    find_universe,
    listen_universe,
    overlay_group_pixels,
    read_inventory_routes,
    read_routes,
    sample_pixels,
)
from .receiver import RuntimeReceiver

DOMAIN = "xlights_beacon"
NAME = "xLights for Tuya Beacon and Wi-Fi Lights"
LEGACY_DATA = "xlights_beacon_legacy"
ROUTER = "xlights_beacon.router"
FRAME = "tuya_beacon/xlights/frame"
STATUS = "tuya_beacon/xlights/status"
LOG = logging.getLogger(__name__)


def _validate_legacy_routes(rows):
    read_routes(rows)
    return rows


CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({
    vol.Required("routes"): vol.All(list, _validate_legacy_routes),
    vol.Required("enable_entity"): cv.entity_id,
    vol.Optional("universe", default=1): vol.All(int, vol.Range(min=1, max=63999)),
})}, extra=vol.ALLOW_EXTRA)


async def async_setup(hass, config):
    legacy = config.get(DOMAIN)
    hass.data[LEGACY_DATA] = {"routes": [], "universe": 1, **(legacy or {}), "lamps": {}}
    router = hass.data[DOMAIN] = FrameRouter(hass, legacy)
    async_at_started(hass, router.start)
    return True


async def async_migrate_entry(hass, entry):
    """Rename the original default entry while preserving user-selected titles."""
    if entry.version != 1:
        return False
    if entry.minor_version < 2:
        title = NAME if entry.title == "xLights Beacon" else entry.title
        hass.config_entries.async_update_entry(entry, title=title, minor_version=2)
    return True


async def async_setup_entry(hass, entry):
    router = hass.data[DOMAIN]
    router.entry = entry
    router.client = BridgeClient(async_get_clientsession(hass), entry.data["bridge_url"], entry.data["bridge_token"])
    router.receiver = RuntimeReceiver(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_reload_entry))
    router.request_refresh()
    return True


async def _reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    await hass.data[DOMAIN].unload()
    return True


async def async_remove_entry(hass, entry):
    from .config_flow import async_remove_drafts

    await async_remove_drafts(hass, entry.entry_id)


class FrameRouter:
    def __init__(self, hass, legacy):
        self.hass = hass
        self.legacy = legacy or {}
        self.legacy_routes = read_routes(self.legacy.get("routes", []))
        self.entry = None
        self.client = None
        self.receiver = None
        self.routes = []
        self.managed = False
        self.revision = None
        self.service_managed = False
        self.service_revision = None
        self.session = None
        self.lamps = set()
        self.owned = None
        self.universes = {}
        self.listeners = {}
        self.stream = uuid4().hex
        # Store the active task before its coroutine can clear the slot on return.
        self.create_task = partial(hass.async_create_task, eager_start=False)
        self.publisher = FramePublisher(self.create_task, self.publish, hass.loop.time)
        self.wifi = LightDispatcher(self.create_task, self.call_light, hass.loop.time)
        self.wakeup = None
        self.refresh_task = None
        self.status_unsub = None
        self.unsub = []

    async def start(self, hass):
        self.unsub = [
            # Source changes can leave every level unchanged, so Breina may not notify us.
            async_track_time_interval(hass, self.sample, timedelta(milliseconds=200)),
            async_track_time_interval(hass, self.request_refresh, timedelta(seconds=5)),
            mqtt.async_subscribe_connection_status(hass, self.connection),
        ]
        await self.subscribe_status()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.stop)
        self.sample()

    async def subscribe_status(self):
        if self.status_unsub is None:
            try:
                self.status_unsub = await mqtt.async_subscribe(self.hass, STATUS, self.status, qos=1)
            except HomeAssistantError:
                LOG.debug("Waiting for the MQTT broker configuration")

    @callback
    def connection(self, connected):
        if not connected:
            self.session = None
            self.lamps.clear()
            self.sample()
        else:
            self.request_refresh()

    @callback
    def status(self, message):
        session = self.session
        self.session = None
        self.lamps.clear()
        if message.payload != "offline":
            try:
                status = json.loads(message.payload)
                if (not isinstance(status["session"], str) or not isinstance(status["lamps"], list)
                        or not all(isinstance(lamp, str) for lamp in status["lamps"])):
                    raise ValueError("Invalid frame session")
                self.lamps = set(status["lamps"])
                self.session = status["session"]
                self.service_managed = status.get("managed") is True
                self.service_revision = status.get("revision")
                legacy = status.get("legacy_lamps", {})
                if self.service_managed:
                    self.hass.data[LEGACY_DATA]["lamps"] = {}
                elif isinstance(legacy, dict):
                    self.hass.data[LEGACY_DATA]["lamps"] = {
                        id_: {"name": lamp["name"], "target": lamp.get("target")}
                        for id_, lamp in legacy.items() if re.fullmatch(r"[a-z0-9_]+", id_)
                        and isinstance(lamp, dict) and isinstance(lamp.get("name"), str)
                        and (lamp.get("target") is None or isinstance(lamp["target"], str))
                    }
            except (KeyError, ValueError, TypeError):
                LOG.warning("Invalid Beacon frame service status")
        if session != self.session:
            self.stream = uuid4().hex
        if self.service_revision != self.revision or self.service_managed != self.managed:
            self.request_refresh()
        self.sample()

    @callback
    def request_refresh(self, _now=None):
        if self.refresh_task is None and (self.entry or (self.unsub and self.status_unsub is None)):
            self.refresh_task = self.create_task(self.refresh_inventory())

    async def refresh_inventory(self):
        try:
            if self.unsub:
                await self.subscribe_status()
            if self.entry is None:
                return
            try:
                inventory = await self.client.inventory()
                if type(inventory.get("managed")) is not bool:
                    raise ValueError("Invalid inventory mode")
                managed, revision = inventory["managed"], inventory["revision"]
                self.routes = read_inventory_routes(inventory["lamps"], inventory.get("groups", [])) if managed else []
                if (self.managed, self.revision) != (managed, revision):
                    self.stream = uuid4().hex
                self.managed, self.revision = managed, revision
                sync_lamp_devices(self.hass, self.entry.entry_id, inventory["lamps"] if managed else [])
            except (BridgeError, ValueError, KeyError, TypeError):
                LOG.debug("Beacon inventory refresh will retry")
            requested = {self.entry.data["universe"], *(r.universe for r in self.routes)}
            try:
                self.universes = await self.receiver.async_universes(requested)
            except (ImportError, OSError, RuntimeError):
                self.universes = {}
                LOG.debug("Could not attach to the sACN receiver")
            self.sample()
        finally:
            self.refresh_task = None

    @callback
    def wake(self):
        if self.wakeup is None:
            self.wakeup = self.hass.loop.call_soon(self.sample)

    def legacy_universe(self):
        return find_universe(self.hass.data.get("dmx", {}), self.legacy.get("universe", 1))

    def show_active(self):
        """Consult source presence so an actively streamed blackout also counts."""
        universes = set(self.universes.values())
        if self.legacy and (legacy := self.legacy_universe()) is not None:
            universes.add(legacy)
        return any(universe.get_channel_source(channel) is not None
                   for universe in universes for channel in range(1, 513))

    @callback
    def sample(self, _now=None):
        if self.wakeup is not None:
            self.wakeup.cancel()
            self.wakeup = None
        enabled = self.entry.data.get("enable_entity") if self.entry else None
        enabled = enabled or self.legacy.get("enable_entity")
        active = enabled is None or self.hass.states.is_state(enabled, "on")
        beacon, wifi, owned, group_pixels = {}, {}, [], []
        attached = set()
        source_routes = defaultdict(list)
        if self.managed:
            for route in self.routes:
                if (universe := self.universes.get(route.universe)) is not None:
                    source_routes[universe].append(route)
        elif self.legacy_routes and not self.service_managed:
            universe = self.legacy_universe()
            if universe is not None:
                source_routes[universe] = self.legacy_routes

        registry = er.async_get(self.hass)
        legacy_entities = {route.lamp: route.bulb for route in self.legacy_routes}
        for universe, routes in source_routes.items():
            attached.add(universe)
            if not active:
                continue
            pixels = sample_pixels(universe, routes)
            for route in routes:
                if route.members:
                    if self.session and all(member in self.lamps for member in route.members) and route.lamp in pixels:
                        group_pixels.append((route, pixels[route.lamp]))
                        for member in route.members:
                            bulb = registry.async_get_entity_id("light", "mqtt", f"tuya_beacon_{member}_light")
                            if bulb:
                                owned.append(bulb)
                elif route.registry_id:
                    entity = registry.async_get(route.registry_id)
                    if entity and entity.domain == "light" and not entity.disabled_by:
                        owned.append(entity.entity_id)
                        if route.lamp in pixels:
                            wifi[entity.entity_id] = pixels[route.lamp]
                elif self.session and route.lamp in self.lamps:
                    bulb = (route.bulb or registry.async_get_entity_id("light", "mqtt", f"tuya_beacon_{route.lamp}_light")
                            or legacy_entities.get(route.lamp))
                    if bulb:
                        owned.append(bulb)
                    if route.lamp in pixels:
                        beacon[route.lamp] = pixels[route.lamp]
        overlay_group_pixels(beacon, group_pixels)
        owned = list(dict.fromkeys(owned))
        for universe in self.listeners.keys() - attached:
            self.listeners.pop(universe)()
        for universe in attached - self.listeners.keys():
            self.listeners[universe] = listen_universe(universe, self.wake)

        if owned != self.owned:
            self.owned = owned
            self.hass.states.async_set(ROUTER, "on" if owned else "off", {
                "friendly_name": f"{NAME} frame routing", "entities": owned,
            })
        self.wifi.offer(wifi)
        if not self.session:
            self.publisher.offer(None)
            return
        if active and not self.consistent_revision():
            return
        if self.publisher.wanted and self.publisher.wanted[2] and not beacon:
            self.stream = uuid4().hex
        self.publisher.offer((self.session, self.stream, beacon))

    def consistent_revision(self):
        return self.service_managed == self.managed and (not self.managed or self.service_revision == self.revision)

    async def publish(self, session, stream, pixels):
        if (session != self.session or stream != self.stream
                or (pixels and (not self.consistent_revision() or not pixels.keys() <= self.lamps))):
            return False
        frame = {"session": session, "stream": stream, "pixels": pixels}
        if self.managed:
            frame["revision"] = self.revision
        await mqtt.async_publish(self.hass, FRAME, json.dumps(frame), qos=0, retain=False)

    async def call_light(self, service, data):
        await self.hass.services.async_call("light", service, data, blocking=True)

    async def unload(self):
        self.entry = None
        if self.refresh_task:
            self.refresh_task.cancel()
            await asyncio.gather(self.refresh_task, return_exceptions=True)
            self.refresh_task = None
        if self.receiver:
            await self.receiver.async_close()
            self.receiver = None
        self.client = None
        self.universes = {}
        self.routes = []
        self.sample()

    async def stop(self, _event):
        for cancel in self.unsub:
            cancel()
        self.unsub.clear()
        if self.status_unsub:
            self.status_unsub()
            self.status_unsub = None
        await self.unload()
        if self.wifi.task:
            self.wifi.task.cancel()
            await asyncio.gather(self.wifi.task, return_exceptions=True)
        self.publisher.offer(None)
        if self.publisher.task:
            await self.publisher.task
        if self.session and mqtt.is_connected(self.hass):
            await self.publish(self.session, self.stream, {})
        for cancel in self.listeners.values():
            cancel()
        self.listeners.clear()

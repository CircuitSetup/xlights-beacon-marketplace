"""Map merged sACN input to complete, externally driven RGB pixels."""
import asyncio
import logging
import re
from dataclasses import dataclass
from weakref import WeakKeyDictionary


LOG = logging.getLogger(__name__)
UNIVERSE_LISTENERS = WeakKeyDictionary()


@dataclass(frozen=True)
class Route:
    lamp: str
    fixture: str | None
    bulb: str | None
    channel: int
    universe: int | None = None
    registry_id: str | None = None
    members: tuple[str, ...] = ()


def read_routes(rows):
    routes = []
    channels = set()
    for row in rows:
        options = row.get("variables", {})
        if "beacon_id" not in options and "start_channel" not in options:
            continue
        lamp = options.get("beacon_id")
        channel = options.get("start_channel")
        entities = row.get("entity_id")
        if not isinstance(lamp, str) or not re.fullmatch(r"[a-z0-9_]+", lamp):
            raise ValueError("Each Beacon route needs a lowercase MQTT lamp ID")
        if type(channel) is not int or not 1 <= channel <= 510:
            raise ValueError(f"{lamp} needs an RGB start_channel between 1 and 510")
        if not isinstance(entities, list) or len(entities) != 2 or not all(
            isinstance(e, str) and e.startswith("light.") for e in entities
        ):
            raise ValueError(f"{lamp} needs a fixture and a destination light")
        fixture, bulb = entities
        occupied = range(channel, channel + 3)
        if channels.intersection(occupied) or any(
            r.lamp == lamp or r.fixture == fixture or r.bulb == bulb for r in routes
        ):
            raise ValueError(f"Duplicate Beacon route or overlapping RGB channels at {lamp}")
        channels.update(occupied)
        routes.append(Route(lamp, fixture, bulb, channel))
    return routes


def read_inventory_routes(rows, groups=()):
    if not isinstance(rows, list):
        raise ValueError("Expected an inventory lamp list")
    routes, lamps, entities, slots = [], set(), set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid inventory lamp")
        lamp, transport = row.get("id"), row.get("transport")
        mapped = row.get("mapped", True)
        if (not isinstance(lamp, str) or not re.fullmatch(r"[a-z0-9_]+", lamp) or lamp in lamps
                or transport not in ("beacon", "ha") or type(mapped) is not bool):
            raise ValueError("Invalid or duplicate inventory lamp")
        lamps.add(lamp)
        if not mapped:
            continue
        universe, channel = row.get("universe"), row.get("start_channel")
        registry_id = row.get("entity_registry_id") if transport == "ha" else None
        if ((transport == "ha" and (not isinstance(registry_id, str) or not registry_id))
                or type(universe) is not int or not 1 <= universe <= 63999
                or type(channel) is not int or not 1 <= channel <= 510):
            raise ValueError("Invalid inventory lamp route")
        occupied = {(universe, c) for c in range(channel, channel + 3)}
        if registry_id in entities or slots.intersection(occupied):
            raise ValueError("Duplicate inventory lamp or overlapping RGB channels")
        routes.append(Route(lamp, None, None, channel, universe, registry_id))
        slots.update(occupied)
        if registry_id is not None:
            entities.add(registry_id)
    for group in groups:
        channel = group.get("start_channel")
        if channel is None or not {"blackout", "rgb"} <= set(group["verified"]):
            continue
        universe, members = group.get("universe"), group.get("members")
        if (type(universe) is not int or not 1 <= universe <= 63999
                or type(channel) is not int or not 1 <= channel <= 510
                or not isinstance(members, list) or len(members) < 2 or not set(members) <= lamps):
            raise ValueError("Invalid inventory group route")
        occupied = {(universe, c) for c in range(channel, channel + 3)}
        if slots.intersection(occupied):
            raise ValueError("Overlapping group RGB channels")
        slots.update(occupied)
        routes.append(Route(f"group:{group['id']}", None, None, channel, universe, members=tuple(members)))
    return routes


def find_universe(entries, number):
    matches = [universe for entry in entries.values() if isinstance(entry, dict)
               for universe in entry.get("universes", {}).values()
               if getattr(universe, "sacn_universe", None) == number]
    return matches[0] if len(matches) == 1 else None


def listen_universe(universe, wake):
    """Keep one relay because the pinned receiver cannot unregister callbacks."""
    listeners = UNIVERSE_LISTENERS.get(universe)
    if listeners is None:
        listeners = set()

        def changed(_source):
            for listener in tuple(listeners):
                listener()

        universe.register_channel_listener(list(range(1, 513)), changed)
        UNIVERSE_LISTENERS[universe] = listeners
    listeners.add(wake)
    return lambda: listeners.discard(wake)


def sample_pixels(universe, routes):
    pixels = {}
    for route in routes:
        channels = range(route.channel, route.channel + 3)
        if all(universe.get_channel_source(c) is not None for c in channels):
            pixels[route.lamp] = [universe.get_channel_value(c) for c in channels]
    return pixels


def overlay_group_pixels(pixels, groups):
    claimed = set()
    for route, rgb in sorted(groups, key=lambda item: (item[0].universe, item[0].channel)):
        for member in route.members:
            if any(rgb) and member not in claimed:
                pixels[member] = rgb
                claimed.add(member)
            else:
                pixels.setdefault(member, [0, 0, 0])


class FramePublisher:
    """One publish in flight and one replaceable full snapshot, all on the HA loop."""

    def __init__(self, create_task, publish, clock):
        self.create_task = create_task
        self.publish = publish
        self.clock = clock
        self.wanted = None
        self.delivered = None
        self.task = None
        self.next_refresh = 0
        self.retry_after = 0

    def offer(self, frame):
        self.wanted = frame
        if frame is None:
            self.delivered = None
            return
        now = self.clock()
        if self.task or now < self.retry_after:
            return
        if frame != self.delivered or (frame[2] and now >= self.next_refresh):
            self.task = self.create_task(self.flush())

    async def flush(self):
        try:
            while self.wanted:
                sent = self.wanted
                if await self.publish(*sent) is False:
                    break
                self.delivered = sent
                self.next_refresh = self.clock() + 2
                if self.wanted == sent:
                    break
        except Exception:
            self.retry_after = self.clock() + 1
            LOG.warning("Could not publish xLights frame", exc_info=True)
        finally:
            self.task = None


class LightDispatcher:
    """One shared HA light service queue, with the latest pixel per entity."""

    def __init__(self, create_task, call, clock, interval=0.1):
        self.create_task = create_task
        self.call = call
        self.clock = clock
        self.interval = interval
        self.next_send = 0
        self.wanted = {}
        self.pending = {}
        self.retry_after = {}
        self.task = None

    def offer(self, pixels):
        for entity in self.pending.keys() - pixels.keys():
            del self.pending[entity]
        for entity in self.retry_after.keys() - pixels.keys():
            del self.retry_after[entity]
        for entity, rgb in pixels.items():
            if self.wanted.get(entity) != rgb:
                self.pending[entity] = rgb
        self.wanted = pixels
        if self.task is None and any(self.retry_after.get(entity, 0) <= self.clock() for entity in self.pending):
            self.task = self.create_task(self.flush())

    async def flush(self):
        try:
            while self.pending:
                delay = self.next_send - self.clock()
                if delay > 0:
                    await asyncio.sleep(delay)
                    continue
                now = self.clock()
                entity = next((entity for entity in self.pending if self.retry_after.get(entity, 0) <= now), None)
                if entity is None:
                    break
                rgb = self.pending.pop(entity)
                self.next_send = self.clock() + self.interval
                data = {"entity_id": entity}
                brightness = max(rgb)
                if brightness:
                    data.update(rgb_color=tuple(round(v * 255 / brightness) for v in rgb), brightness=brightness)
                try:
                    await self.call("turn_on" if brightness else "turn_off", data)
                except Exception:
                    if entity not in self.retry_after:
                        LOG.warning("Could not send xLights cue to %s", entity)
                    if entity in self.wanted:
                        self.pending.setdefault(entity, self.wanted[entity])
                        self.retry_after[entity] = self.clock() + 1
                else:
                    self.retry_after.pop(entity, None)
        finally:
            self.task = None

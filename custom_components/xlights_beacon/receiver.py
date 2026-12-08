"""Share an existing DMX receiver or own a single fixture-free one."""
import asyncio


def _protocol(hass, entry):
    from custom_components.dmx.protocols.sacn.protocol import SacnProtocol

    return SacnProtocol(hass, entry)


class RuntimeReceiver:
    def __init__(self, hass, entry, factory=_protocol):
        self.hass = hass
        self.entry = entry
        self.factory = factory
        self.owned = None
        self.universes = {}
        self.lock = asyncio.Lock()

    async def async_universes(self, numbers):
        requested = set(numbers)
        if any(type(n) is not int or not 1 <= n <= 63999 for n in requested):
            raise ValueError("Invalid sACN universe")
        async with self.lock:
            entries = self.hass.config_entries.async_entries("dmx")
            external = any(getattr(e, "disabled_by", None) is None and "sacn" in e.data.get("dmx", {})
                           for e in entries)
            if external:
                self._close()
                active = {}
                duplicates = set()
                for record in self.hass.data.get("dmx", {}).values():
                    if isinstance(record, dict):
                        for universe in record.get("universes", {}).values():
                            n = getattr(universe, "sacn_universe", None)
                            if n in requested:
                                if n in active:
                                    duplicates.add(n)
                                active[n] = universe
                return {k: v for k, v in active.items() if k not in duplicates}

            if not requested:
                self._close()
                return {}
            if self.owned is None:
                self.owned = self.factory(self.hass, self.entry)
                try:
                    await self.owned.setup({"universes": [], "rate_limit": 0.02})
                except BaseException:
                    self._close()
                    raise
            for n in sorted(requested - self.universes.keys()):
                # Keep full universe numbers: Breina's Art-Net-compatible map
                # uses universe modulo 512; its sACN receive path uses the full ID.
                self.universes[n] = self.owned.add_universe({n: {}})
            # Leave registered universes on the receiver so removing a route does not restart neighboring streams.
            return {n: self.universes[n] for n in sorted(requested)}

    def _close(self):
        if self.owned:
            self.owned.stop_server()
            receiver = self.owned.sacn_receiver
            if receiver and receiver.transport:
                receiver.transport.close()
            if sender := self.owned.sacn_server:
                # Breina terminates every configured sender universe on stop, even ones used only to receive.
                for number, state in list(sender.universes.items()):
                    if state.last_data is None and state.stream_task is None:
                        del sender.universes[number]
                sender.stop_server()
            self.owned = None
            self.universes.clear()

    async def async_close(self):
        async with self.lock:
            self._close()

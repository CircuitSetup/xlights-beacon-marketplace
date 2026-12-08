"""List enrolled bulbs on the integration page and link to their light controls."""

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

DOMAIN = "xlights_beacon"


@callback
def sync_lamp_devices(hass, entry_id, lamps):
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    existing = {
        identifier: device
        for device in dr.async_entries_for_config_entry(devices, entry_id)
        for domain, identifier in device.identifiers
        if domain == DOMAIN and identifier.startswith("lamp:")
    }
    for lamp in lamps:
        identifier = f"lamp:{lamp['id']}"
        name = lamp["name"]
        model = "Unmapped"
        if lamp.get("mapped", True):
            start = lamp["start_channel"]
            model = f"Universe {lamp['universe']} · RGB {start}–{start + 2}"
        target = (lamp.get("entity_registry_id") if lamp["transport"] == "ha"
                  else entities.async_get_entity_id("light", "mqtt", f"tuya_beacon_{lamp['id']}_light"))
        entity = entities.async_get(target) if target else None
        url = (f"homeassistant://config/devices/device/{entity.device_id}"
               if entity and entity.domain == "light" and entity.device_id else None)
        device = existing.pop(identifier, None)
        if device is None:
            devices.async_get_or_create(
                config_entry_id=entry_id, identifiers={(DOMAIN, identifier)},
                entry_type=dr.DeviceEntryType.SERVICE, name=name, model=model, configuration_url=url,
            )
        elif (device.name, device.model, device.configuration_url) != (name, model, url):
            devices.async_update_device(device.id, name=name, model=model, configuration_url=url)
    for device in existing.values():
        devices.async_remove_device(device.id)

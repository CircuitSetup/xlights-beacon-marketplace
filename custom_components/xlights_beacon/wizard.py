"""Channel planning and safe draft data for the setup forms."""

from hashlib import sha256
import re


def node_id(value):
    """Normalize an explicitly provisioned 16-bit destination."""
    if type(value) is int and 0 < value <= 0xFF00:
        return f"{value:04X}"
    if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{4}", value) and 0 < int(value, 16) <= 0xFF00:
        return value.upper()
    return None


def cloud_lamp_id(device_id):
    return "tuya_" + sha256(device_id.encode()).hexdigest()[:24]


def selected_drafts(devices, selection, active_ids):
    by_id = {device["id"]: device for device in devices}
    drafts = []
    for device_id in dict.fromkeys(selection):
        device = by_id.get(device_id)
        if device is None:
            continue
        lamp_id = cloud_lamp_id(device_id)
        if lamp_id not in active_ids:
            drafts.append({"id": lamp_id, "device_id": device_id, "name": device.get("name") or "Tuya light"})
    return drafts


def ranges(inventory):
    for lamp in inventory["lamps"]:
        if lamp.get("mapped", True):
            transport = "Beacon" if lamp["transport"] == "beacon" else "Home Assistant"
            yield lamp["universe"], lamp["start_channel"], 3, lamp["name"], f"RGB, {transport}"
    for reservation in inventory["reservations"]:
        yield (reservation["universe"], reservation["start_channel"], reservation["width"],
               reservation["name"], "reserved")
    for group in inventory.get("groups", []):
        if group.get("start_channel") is not None:
            yield group["universe"], group["start_channel"], 3, group.get("name", group["id"]), "RGB, Beacon group"


def next_rgb_start(inventory, universe):
    used = {channel for number, start, width, _, _ in ranges(inventory)
            if number == universe for channel in range(start, start + width)}
    return next((start for start in range(1, 511)
                 if used.isdisjoint(range(start, start + 3))), None)


def channel_map(inventory, controller):
    lines = [f"sACN (E1.31), unicast to {controller}"]
    lines.extend(f"Universe {universe}, channels {start}–{start + width - 1}: {name} ({kind})"
                 for universe, start, width, name, kind in sorted(ranges(inventory)))
    return "\n".join(lines)

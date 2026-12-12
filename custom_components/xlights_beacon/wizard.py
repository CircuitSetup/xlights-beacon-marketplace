"""Channel planning and safe draft data for the setup forms."""

from hashlib import sha256
import re


GROUP_OPS = {"blackout": "Blackout", "rgb": "Green"}


def pending_group_tests(group):
    return [op for op in GROUP_OPS if op not in group.get("verified", ())]


def beacon_ids(inventory):
    return {lamp["id"] for lamp in inventory["lamps"] if lamp["transport"] == "beacon"}


def group_status(group, available=None):
    if available is not None and not set(group["members"]) <= available:
        return "Missing members"
    pending = pending_group_tests(group)
    return "Needs " + " and ".join(GROUP_OPS[op] for op in pending) if pending else "Verified"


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


def ranges(inventory, exclude=None):
    """Yield occupied slots, ignoring only the record being edited in its own table."""
    for lamp in inventory["lamps"]:
        if lamp.get("mapped", True) and exclude != ("lamps", lamp.get("id")):
            transport = "Beacon" if lamp["transport"] == "beacon" else "Home Assistant"
            yield lamp["universe"], lamp["start_channel"], 3, lamp["name"], f"RGB, {transport}"
    for reservation in inventory["reservations"]:
        if exclude == ("reservations", reservation.get("id")):
            continue
        yield (reservation["universe"], reservation["start_channel"], reservation["width"],
               reservation["name"], "reserved")
    groups = inventory.get("groups", [])
    available = beacon_ids(inventory) if groups else set()
    for group in groups:
        if group.get("start_channel") is not None and exclude != ("groups", group["id"]):
            kind = f"RGB, Beacon group, {group_status(group, available)}"
            yield group["universe"], group["start_channel"], 3, group.get("name", group["id"]), kind


def channel_conflict(inventory, fields, exclude=None):
    start = fields["start_channel"]
    end = start + fields.get("width", 3)
    for row in ranges(inventory, exclude):
        universe, first, width, _, _ = row
        if universe == fields["universe"] and first < end and start < first + width:
            return row
    return None


def next_rgb_start(inventory, universe, exclude=None):
    used = {channel for number, start, width, _, _ in ranges(inventory, exclude)
            if number == universe for channel in range(start, start + width)}
    return next((start for start in range(1, 511)
                 if used.isdisjoint(range(start, start + 3))), None)


def channel_map(inventory, controller):
    lines = [f"sACN (E1.31), unicast to {controller}"]
    lines.extend(f"Universe {universe}, channels {start}–{start + width - 1}: {name} ({kind})"
                 for universe, start, width, name, kind in sorted(ranges(inventory)))
    return "\n".join(lines)

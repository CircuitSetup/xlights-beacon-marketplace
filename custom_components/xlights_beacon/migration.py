"""Build a non-secret, read-only migration preview from running HA components."""


def _rgb_fixture(hass, fixture_id):
    for data in hass.data.get("dmx", {}).values():
        if not isinstance(data, dict):
            continue
        for fixture in data.get("fixture_entities", []):
            if getattr(fixture, "entity_id", None) != fixture_id:
                continue
            channels = {kind.name: channel.dmx_indexes for kind, channel in
                        getattr(fixture, "channel_map", {}).items()}
            rgb = [channels.get(key, []) for key in ("RED", "GREEN", "BLUE")]
            if len(channels) == 3 and all(len(indexes) == 1 for indexes in rgb):
                start = rgb[0][0]
                if rgb == [[start], [start + 1], [start + 2]]:
                    return fixture._universe.sacn_universe, start
    return None


def migration_plan(hass, snapshot, overrides=None):
    """Keep Wi-Fi fixtures on their working path; reserve their existing slots."""
    legacy = hass.data.get("xlights_beacon_legacy", {})
    aliases = legacy.get("lamps") or {}
    lamps, reservations, issues, missing = [], [], [], {}
    overrides = overrides or {}
    payload = {"op": "import", "revision": snapshot["revision"], "preview": True,
               "lamps": lamps, "reservations": reservations}
    seen = set()
    for row in legacy.get("routes", []):
        options = row.get("variables", {})
        ids = row.get("entity_id", [])
        if len(ids) != 2 or not all(isinstance(e, str) for e in ids):
            issues.append("A legacy route needs a fixture and a destination light.")
            continue
        fixture, destination = ids
        universe = legacy.get("universe", 1)
        lamp_id = options.get("beacon_id")
        if lamp_id:
            if lamp_id not in aliases:
                issues.append(f"Waiting for MQTT to identify the existing target for {lamp_id}.")
                continue
            alias = aliases[lamp_id]
            lamps.append({"id": lamp_id, "name": alias["name"], "transport": "beacon",
                          "target": alias.get("target"), "universe": universe,
                          "start_channel": options.get("start_channel")})
            seen.add(lamp_id)
        else:
            location = _rgb_fixture(hass, fixture)
            if fixture in overrides:
                override = overrides[fixture]
                location = (override["universe"], override["start_channel"])
            if not location or not location[0]:
                missing[fixture] = destination
                continue
            n, start = location
            reservations.append({"id": destination.split(".")[-1], "name": destination,
                                 "universe": n, "start_channel": start, "width": 3})
    for lamp_id, alias in aliases.items():
        if lamp_id not in seen:
            lamps.append({"id": lamp_id, "name": alias["name"], "transport": "beacon",
                          "target": alias.get("target"), "mapped": False})
    mapped = {lamp["target"] for lamp in lamps}
    for target in snapshot.get("legacy_targets", []):
        if target not in mapped:
            issues.append(f"Missing MQTT mapping for {target or 'the first paired bulb'}.")
    return payload, issues, missing

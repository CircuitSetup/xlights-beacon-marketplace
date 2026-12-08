"""Use the installed local app's credentials for its own loopback listener."""
from urllib.parse import urlsplit


DEFAULT_LISTEN_PORT = 8099


async def _app_options(hass):
    if "hassio" not in hass.config.components:
        return {}
    from aiohasupervisor import SupervisorError
    from homeassistant.components.hassio import get_supervisor_client

    try:
        app = await get_supervisor_client(hass).addons.addon_info("local_tuya_beacon_p2_lamps")
    except (SupervisorError, TimeoutError, KeyError):
        return {}
    return app.options or {}


def _listen_port(options):
    value = options.get("listen_port", DEFAULT_LISTEN_PORT)
    if type(value) not in (int, str):
        return None
    try:
        port = int(value)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


async def async_local_app_port(hass):
    return _listen_port(await _app_options(hass))


async def async_local_app_token(hass, origin, get_options=_app_options):
    """The caller normalizes the origin first. Only the exact app socket qualifies."""
    parsed = urlsplit(origin)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
        return None
    options = await get_options(hass)
    port = _listen_port(options)
    if port is not None and origin == f"http://127.0.0.1:{port}":
        return options.get("api_token") or None
    return None

# xLights for Tuya Beacon and Wi-Fi Lights

<!-- ha-marketplace:exclude-start -->
[![Open the xLights integration in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=CircuitSetup&repository=xlights-beacon-marketplace&category=integration)
<!-- ha-marketplace:exclude-end -->

Use xLights to control Tuya Beacon P2 bulbs and Home Assistant color lights as
RGB pixels over E1.31 (sACN). The Home Assistant integration maps each light to
three channels. It uses the Tuya Beacon bridge for Bluetooth bulbs and each
light's existing Home Assistant integration for other bulbs.

## Install on Home Assistant OS

Marketplace releases require Home Assistant Core 2026.12 or later.

1. Add the CircuitSetup Apps repository. Install and start **Tuya Beacon P2
   Multi-Lamp Bridge**, then **Tuya Beacon P2 MQTT**. Set up the MQTT
   integration and a broker as described in the guided setup.
   [Add the Apps repository](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FCircuitSetup%2FxLights-for-Tuya-Beacon-and-Wi-Fi-Lights) ·
   [Guided setup and prerequisites](https://github.com/CircuitSetup/xLights-for-Tuya-Beacon-and-Wi-Fi-Lights#guided-setup-for-home-assistant-os)
2. Install Breina's **DMX: Art-Net & sACN** receiver at **v1.0.0-BETA.14**.
   From the main project checkout, run `sh tools/install-ha.sh --dmx-only`
   in Home Assistant's Terminal & SSH app. The script checks the pinned download.
   [Pinned DMX release](https://github.com/Breina/ha-artnet-led/releases/tag/v1.0.0-BETA.14)
3. In **Settings → Marketplace**, add this distribution repository as an
   **Integration** and install it. Restart Home Assistant Core when prompted.
   For a new installation, add **xLights for Tuya Beacon and Wi-Fi Lights**
   under **Settings → Devices & services**, then open **Configure** to map lights.
   For an existing installation, open its current integration entry.
   [Add a custom Marketplace repository](https://www.home-assistant.io/integrations/marketplace/)

See the [project source and credits](https://github.com/CircuitSetup/xLights-for-Tuya-Beacon-and-Wi-Fi-Lights)
for full documentation. The Bluetooth bridge builds on
[FinnGrndl's original bridge](https://github.com/FinnGrndl/SunsetLampHATuyaBridge)
and [lasercat12's multi-lamp adaptation](https://github.com/lasercat12/tuya-beacon-p2-lamps-homeassistant).

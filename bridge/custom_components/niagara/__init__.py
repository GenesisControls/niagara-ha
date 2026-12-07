"""Niagara BMS integration for Home Assistant.

Connects to the Niagara BMS add-on's REST API and creates native HA entities
from the enabled points. The add-on handles the oBIX connection, point
discovery, and management sidebar.
"""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .auto_repair import async_start_auto_repair
from .const import DOMAIN
from .coordinator import NiagaraCoordinator
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

# The write platforms are forwarded whether or not anything is writable
# today. An empty platform costs nothing, and the alternative — forwarding
# only when a point has allow_write — would mean allowing a point in the
# add-on had no effect in Home Assistant until the integration was reloaded
# by hand, which looks exactly like the write path not working.
PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.FAN,
    Platform.EVENT,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.SELECT,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Niagara BMS from a config entry."""
    coordinator = NiagaraCoordinator(hass, entry)
    try:
        await coordinator.async_setup()
    except Exception as err:
        # The add-on may still be discovering points on a large station.
        # Let HA retry rather than leaving the entry permanently failed.
        raise ConfigEntryNotReady(
            f"Niagara BMS add-on not ready at {coordinator.host}: {err}"
        ) from err
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Started after the platforms, so the first change it delivers has
    # entities to deliver it to.
    coordinator.async_start_listener()

    await async_setup_services(hass)

    # Checks meter statistics for false resets and repairs them; see
    # auto_repair. Off when the option is.
    async_start_auto_repair(hass, entry)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Niagara BMS config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: NiagaraCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()
        if not hass.data[DOMAIN]:
            async_unload_services(hass)
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update — reload the integration."""
    await hass.config_entries.async_reload(entry.entry_id)

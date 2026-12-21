"""Soniox speech services."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

from .client import Client, InvalidKey, ServiceError

PLATFORMS = (Platform.STT, Platform.TTS)
type SonioxEntry = ConfigEntry[Client]


async def async_setup_entry(hass: HomeAssistant, entry: SonioxEntry) -> bool:
    client = await hass.async_add_executor_job(Client, entry.data[CONF_API_KEY])
    entry.async_on_unload(client.close)
    try:
        await client.load_models()
    except InvalidKey as exc:
        raise ConfigEntryAuthFailed(str(exc)) from exc
    except ServiceError as exc:
        raise ConfigEntryNotReady(str(exc)) from exc
    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SonioxEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

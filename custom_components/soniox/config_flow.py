"""Configure Soniox credentials and voice."""

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, OptionsFlowWithReload
from homeassistant.const import CONF_API_KEY
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import SonioxEntry
from .client import Client, InvalidKey, ServiceError
from .const import DOMAIN, VOICE

KEY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        )
    }
)


class SonioxFlow(ConfigFlow, domain=DOMAIN):
    async def async_step_user(self, user_input=None):
        self._async_abort_entries_match()
        return await self._credentials("user", user_input)

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        return await self._credentials("reauth_confirm", user_input)

    async def _credentials(self, step, data):
        errors = {}
        if data is not None:
            key = data[CONF_API_KEY].strip()
            try:
                if not key or not key.isascii() or not key.isprintable():
                    raise InvalidKey
                client = await self.hass.async_add_executor_job(Client, key)
                try:
                    await client.load_models()
                finally:
                    await client.close()
            except InvalidKey:
                errors["base"] = "invalid_auth"
            except ServiceError:
                errors["base"] = "cannot_connect"
            else:
                values = {CONF_API_KEY: key}
                if step == "reauth_confirm":
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(), data_updates=values
                    )
                return self.async_create_entry(title="Soniox", data=values)
        return self.async_show_form(step_id=step, data_schema=KEY_SCHEMA, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return VoiceOptions()


class VoiceOptions(OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        entry: SonioxEntry = self.config_entry
        if not hasattr(entry, "runtime_data"):
            return self.async_abort(reason="not_loaded")
        voices = entry.runtime_data.voices
        default = entry.options.get(VOICE)
        if default not in voices:
            default = next(iter(voices))
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {vol.Required(VOICE, default=default): vol.In(voices)}
            ),
        )

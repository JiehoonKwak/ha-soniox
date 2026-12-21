"""Stream Assist replies through Soniox."""

from contextlib import aclosing

from homeassistant.components import tts
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.language import matches

from . import SonioxEntry
from .client import InvalidKey, ServiceError
from .const import VOICE


async def async_setup_entry(hass, entry: SonioxEntry, async_add_entities):
    async_add_entities([SonioxTTS(entry, hass.config.language, hass.config.country)])


class SonioxTTS(tts.TextToSpeechEntity):
    _attr_name = "Soniox"
    _attr_supported_options = [VOICE]

    def __init__(self, entry: SonioxEntry, language, country=None):
        self._attr_unique_id = entry.entry_id
        self._entry = entry
        self._client = entry.runtime_data
        self._attr_supported_languages = languages = self._client.tts_languages
        self._attr_default_language = (
            matches(language, languages, country=country)
            or (["en"] if "en" in languages else languages)
        )[0]
        voice = entry.options.get(VOICE)
        self._attr_default_options = {
            VOICE: voice
            if voice in self._client.voices
            else next(iter(self._client.voices))
        }

    @callback
    def async_get_supported_voices(self, language):
        return [
            tts.Voice(voice_id=key, name=name)
            for key, name in self._client.voices.items()
        ]

    async def async_stream_tts_audio(self, request):
        voice = request.options.get(VOICE) or self.default_options[VOICE]

        async def audio():
            try:
                async with aclosing(
                    self._client.synthesize(
                        request.message_gen, request.language, voice
                    )
                ) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except ServiceError as exc:
                if isinstance(exc, InvalidKey):
                    self._entry.async_start_reauth(self.hass)
                raise HomeAssistantError(f"Soniox synthesis failed: {exc}") from exc

        return tts.TTSAudioResponse(extension="mp3", data_gen=audio())

    async def async_get_tts_audio(self, message, language, options):
        async def text():
            yield message

        response = await self.async_stream_tts_audio(
            tts.TTSAudioRequest(language, options, text())
        )
        return response.extension, b"".join(
            [chunk async for chunk in response.data_gen]
        )

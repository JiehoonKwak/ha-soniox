"""Adapt Assist's raw PCM and progress contract to Soniox."""

import logging
from contextlib import aclosing

from homeassistant.components import stt
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.helpers import area_registry, entity_registry, floor_registry

from . import SonioxEntry
from .client import InvalidKey, ServiceError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry: SonioxEntry, async_add_entities):
    async_add_entities([SonioxSTT(entry)])


def _names(hass):
    for area in area_registry.async_get(hass).async_list_areas():
        yield area.name
        yield from area.aliases
    for floor in floor_registry.async_get(hass).async_list_floors():
        yield floor.name
        yield from floor.aliases
    registry = entity_registry.async_get(hass)
    for state in hass.states.async_all():
        if async_should_expose(hass, "conversation", state.entity_id):
            yield state.name
            if entry := registry.async_get(state.entity_id):
                yield from entity_registry.async_get_entity_aliases(hass, entry)


class SonioxSTT(stt.SpeechToTextEntity):
    _attr_name = "Soniox"
    supported_formats = [stt.AudioFormats.WAV]
    supported_codecs = [stt.AudioCodecs.PCM]
    supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
    supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
    supported_channels = [stt.AudioChannels.CHANNEL_MONO]
    audio_processing = stt.SpeechAudioProcessing(
        requires_external_vad=False,
        prefers_auto_gain_enabled=False,
        prefers_noise_reduction_enabled=False,
    )

    def __init__(self, entry: SonioxEntry):
        self._attr_unique_id = entry.entry_id
        self._entry = entry
        self._client = entry.runtime_data

    @property
    def supported_languages(self):
        return self._client.stt_languages

    async def async_process_audio_stream_with_progress(self, metadata, stream):
        try:
            async with aclosing(
                self._client.transcribe(stream, metadata.language, _names(self.hass))
            ) as results:
                async for text, final in results:
                    if final:
                        yield stt.SpeechResult(text, stt.SpeechResultState.SUCCESS)
                    else:
                        yield stt.PartialSpeechResult(text)
        except ServiceError as exc:
            if isinstance(exc, InvalidKey):
                self._entry.async_start_reauth(self.hass)
            _LOGGER.error("Soniox transcription failed: %s", exc)
            yield stt.SpeechResult(None, stt.SpeechResultState.ERROR)

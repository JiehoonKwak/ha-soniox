"""Async Soniox transport, independent of Home Assistant."""

import asyncio
from contextlib import contextmanager

import httpx
from websockets.exceptions import WebSocketException

from soniox import AsyncSonioxClient
from soniox.errors import SonioxAPIError, SonioxError

from .const import STT_MODEL, TTS_MODEL


class ServiceError(Exception):
    """Soniox could not complete a request."""


class InvalidKey(ServiceError):
    """Credentials rejected."""


@contextmanager
def _map_errors():
    try:
        yield
    except SonioxAPIError as exc:
        if exc.status_code in (401, 403):
            raise InvalidKey("Soniox denied access") from exc
        raise ServiceError(f"Soniox HTTP {exc.status_code}") from exc
    except (
        SonioxError,
        httpx.HTTPError,
        WebSocketException,
        OSError,
        ValueError,
    ) as exc:
        # Validation errors may contain the original request.
        raise ServiceError(type(exc).__name__) from exc


class Client:
    def __init__(self, key: str, **sdk_options):
        self._sdk = AsyncSonioxClient(api_key=key, **sdk_options)
        self.stt_languages: list[str] = []
        self.tts_languages: list[str] = []
        self.voices: dict[str, str] = {}

    async def close(self):
        async with asyncio.timeout(5):
            await self._sdk.aclose()

    async def validate(self):
        with _map_errors():
            async with asyncio.timeout(10):
                response = await self._sdk.stt_models.list()
            for model in response.models:
                if model.id == STT_MODEL:
                    self.stt_languages = [lang.code for lang in model.languages]
            if not self.stt_languages:
                raise ServiceError(f"{STT_MODEL} unavailable")

    async def load_models(self):
        await self.validate()
        with _map_errors():
            async with asyncio.timeout(10):
                response = await self._sdk.tts_models.list()
            for model in response.models:
                if model.id == TTS_MODEL:
                    self.tts_languages = [lang.code for lang in model.languages]
                    self.voices = {
                        v.id: f"{v.id} — {v.description}" for v in model.voices
                    }
            if not self.tts_languages or not self.voices:
                raise ServiceError(f"{TTS_MODEL} unavailable")

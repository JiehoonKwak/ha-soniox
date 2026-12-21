"""Async Soniox transport, independent of Home Assistant."""

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager

import httpx
from websockets.exceptions import WebSocketException

from soniox import AsyncSonioxClient
from soniox.errors import SonioxAPIError, SonioxError
from soniox.types import RealtimeSTTConfig, RealtimeTTSConfig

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

    async def transcribe(self, audio, language, names):
        """Yield (full transcript, final), replacing speculative tokens each time."""
        with _map_errors():
            config = RealtimeSTTConfig(
                model=STT_MODEL,
                audio_format="pcm_s16le",
                sample_rate=16000,
                num_channels=1,
                language_hints=[language],
                enable_endpoint_detection=True,
                context=_context(names),
            )
            session = self._sdk.realtime.stt.connect(config=config)
        confirmed = ""
        previous = ""
        async with _stream(session, audio, session.send_byte_chunk, 90) as receive:
            while True:
                event = await receive()
                if event.error_code is not None or event.error_message:
                    raise ServiceError(
                        f"STT error {event.error_code}: {event.error_type or 'request failed'}"
                    )
                tentative = ""
                endpoint = False
                for token in event.tokens:
                    if token.text == "<end>":
                        endpoint = True
                        break
                    if token.text == "<fin>":
                        continue
                    if token.is_final:
                        confirmed += token.text
                    else:
                        tentative += token.text
                if endpoint or event.finished:
                    break
                current = confirmed + tentative
                if event.tokens and current != previous:
                    yield current, False
                    previous = current
        yield confirmed.strip(), True

    async def synthesize(self, text, language, voice):
        with _map_errors():
            config = RealtimeTTSConfig(
                stream_id="speech",
                model=TTS_MODEL,
                language=language,
                voice=voice,
                audio_format="mp3",
            )
            session = self._sdk.realtime.tts.connect(config=config)
            # An open stream times out within seconds without text. Wait for
            # the LLM before starting the Soniox stream.
            chunks = (chunk async for chunk in text if chunk)
            async with asyncio.timeout(30):
                first = await anext(chunks, None)
            if first is None:
                return

        async def messages():
            yield first
            async for chunk in chunks:
                yield chunk

        async def send(chunk):
            for offset in range(0, len(chunk), 5000):
                await session.send_text_chunk(chunk[offset : offset + 5000])

        async with _stream(session, messages(), send, 300) as receive:
            while True:
                event = await receive()
                if chunk := event.audio_bytes():
                    yield chunk
                if event.terminated:
                    return


def _context(names):
    # No public tokenizer. Budget serialized UTF-8 bytes conservatively, including
    # separators and the terms envelope, against the 8,000-token limit.
    remaining = 7980
    terms = {}
    for name in names:
        name = name.strip()
        if not name or name in terms:
            continue
        cost = len(json.dumps(name, ensure_ascii=False).encode()) + 2
        if cost <= remaining:
            terms[name] = None
            remaining -= cost
    return {"terms": list(terms)} if terms else None


@asynccontextmanager
async def _stream(session, source, send, lifetime):
    """Run uploads independently so an endpoint can stop a blocked microphone."""

    async def upload():
        async for chunk in source:
            if chunk:
                async with asyncio.timeout(10):
                    await send(chunk)
        async with asyncio.timeout(10):
            await session.finish()

    with _map_errors():
        stack = AsyncExitStack()
        async with asyncio.timeout(12):
            await stack.enter_async_context(session)
        deadline = asyncio.get_running_loop().time() + lifetime
        sender = asyncio.create_task(upload())

        async def receive():
            async with asyncio.timeout_at(deadline), asyncio.timeout(15):
                if sender.done():
                    sender.result()
                event = await session.receive_event()
                if event is None:
                    raise ServiceError("Socket closed before completion")
                return event

        try:
            yield receive
        finally:
            sender.cancel()
            try:
                async with asyncio.timeout(3):
                    await asyncio.gather(sender, return_exceptions=True)
            finally:
                async with asyncio.timeout(5):
                    await stack.aclose()

"""Async Soniox transport, independent of Home Assistant."""

import asyncio
import json
import re
from contextlib import asynccontextmanager, contextmanager, suppress

import httpx
from websockets.exceptions import ConnectionClosed, WebSocketException

from soniox import AsyncSonioxClient
from soniox.errors import SonioxError
from soniox.types import RealtimeSTTConfig, RealtimeTTSConfig

from .const import STT_MODEL, TTS_MODEL


class ServiceError(Exception):
    """Soniox could not complete a request."""


class InvalidKey(ServiceError):
    """Credentials rejected."""


NO_SPEECH = 8
MAX_COMMAND = 20
TEXT_PAUSE = 2
TEXT_BUDGET = 360


def _failure(code, kind):
    error = InvalidKey if code in (401, 403) else ServiceError
    label = (
        kind
        if isinstance(kind, str) and re.fullmatch(r"[a-z_]{1,64}", kind)
        else "request failed"
    )
    return error(f"Soniox {code}: {label}")


@contextmanager
def _map_errors(connection=None):
    try:
        yield
    except SonioxError as exc:
        # Multiplexed TTS records the frame but raises without structured fields.
        event = getattr(connection, "last_message", None)
        if getattr(event, "error_code", None):
            raise _failure(
                event.error_code, getattr(event, "error_type", None)
            ) from None
        for cause in (exc, exc.__cause__):
            code = getattr(cause, "status_code", None) or getattr(
                cause, "error_code", None
            )
            if code:
                detail = getattr(cause, "api_error", None) or cause
                raise _failure(code, getattr(detail, "error_type", None)) from None
        raise ServiceError(type(exc).__name__) from None
    except (httpx.HTTPError, WebSocketException, OSError, ValueError) as exc:
        raise ServiceError(type(exc).__name__) from None


class Client:
    def __init__(self, key: str, **sdk_options):
        self._closing = set()
        self._sdk = AsyncSonioxClient(api_key=key, **sdk_options)
        self.stt_languages: list[str] = []
        self.tts_languages: list[str] = []
        self.voices: dict[str, str] = {}

    async def close(self):
        if self._closing:
            await asyncio.gather(*self._closing)
        with _map_errors():
            async with asyncio.timeout(5):
                await self._sdk.aclose()

    async def load_models(self):
        with _map_errors():
            async with asyncio.timeout(10):
                response = await self._sdk.stt_models.list()
            for model in response.models:
                if model.id == STT_MODEL:
                    self.stt_languages = [lang.code for lang in model.languages]
            if not self.stt_languages:
                raise ServiceError(f"{STT_MODEL} unavailable")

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

    @asynccontextmanager
    async def _connected(self, connection):
        # HA closes the generator before advancing the pipeline. Never put a
        # network close handshake on that path. Join outstanding closes on unload.
        try:
            with _map_errors(connection):
                async with asyncio.timeout(12):
                    await connection.__aenter__()
                yield
        finally:
            task = asyncio.create_task(_cleanup(connection.close()))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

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
        loop = asyncio.get_running_loop()
        first_audio = asyncio.Event()
        recording = None

        async def send_audio():
            nonlocal recording
            limit = asyncio.timeout(None)
            try:
                async with limit, _source(audio) as source:
                    recording = limit
                    async for chunk in source:
                        if chunk:
                            first_audio.set()
                            async with asyncio.timeout(5):
                                await session.send_byte_chunk(chunk)
            except TimeoutError:
                if not limit.expired():
                    raise
            finally:
                recording = None
                first_audio.set()
            async with asyncio.timeout(5):
                await session.finish()

        async with self._connected(session):
            started = False
            confirmed = previous = ""
            async with _exchange(session, send_audio()) as receive:
                async with asyncio.timeout(15):
                    await first_audio.wait()
                deadline = loop.time() + NO_SPEECH
                while True:
                    event = await receive(deadline)
                    if event is None:
                        if started:
                            raise ServiceError("Soniox finalization timed out")
                        yield "", True
                        return
                    if event.error_code is not None or event.error_message:
                        raise _failure(event.error_code, event.error_type)
                    tentative = ""
                    for token in event.tokens:
                        if token.text == "<end>":
                            yield confirmed.strip(), True
                            return
                        if token.text == "<fin>":
                            continue
                        if not started and token.text.strip():
                            started = True
                            stop = loop.time() + MAX_COMMAND
                            if recording is not None:
                                recording.reschedule(stop)
                            deadline = stop + 5
                        if token.is_final:
                            confirmed += token.text
                        else:
                            tentative += token.text
                    if event.finished:
                        yield confirmed.strip(), True
                        return
                    current = confirmed + tentative
                    if event.tokens and current != previous:
                        yield current, False
                        previous = current

    async def synthesize(self, text, language, voice):
        """Drain sequential streams over one socket, including across tool calls."""
        with _map_errors():
            connection = self._sdk.realtime.tts.connect_multi_stream()
        async with _source(text) as source, self._connected(connection):
            chunks = _Text(source, connection)
            try:
                number = 0
                while await chunks.ready():
                    number += 1
                    config = RealtimeTTSConfig(
                        stream_id=str(number),
                        model=TTS_MODEL,
                        language=language,
                        voice=voice,
                        audio_format="mp3",
                    )
                    async with asyncio.timeout(10):
                        stream = await connection.open_stream(config=config)
                    played = False
                    deadline = asyncio.get_running_loop().time() + 150
                    async with _exchange(stream, chunks.send(stream)) as receive:
                        while True:
                            event = await receive(deadline)
                            if event is None:
                                raise ServiceError("Soniox synthesis timed out")
                            if data := event.audio_bytes():
                                played = True
                                yield data
                            if event.terminated:
                                break
                    if not played:
                        raise ServiceError("Soniox returned no audio")
                if not number:
                    raise ServiceError("No speakable text")
            finally:
                if chunks.pending:
                    await _cancel(chunks.pending)


class _Text:
    """Keep a single upstream read alive across stream boundaries."""

    def __init__(self, source, connection):
        self.source = source
        self.connection = connection
        self.pending = None
        self.buffer = ""
        self.ended = False

    async def _next(self):
        space = ""
        async for chunk in self.source:
            if chunk.strip():
                return space + chunk
            if chunk:
                space = " "
        return None

    async def _read(self, timeout):
        if self.pending is None:
            self.pending = asyncio.create_task(self._next())
        done, _ = await asyncio.wait([self.pending], timeout=timeout)
        if not done:
            return
        chunk = self.pending.result()
        self.pending = None
        self.ended = chunk is None
        self.buffer = chunk or ""

    async def ready(self):
        async with asyncio.timeout(120):
            while not self.ended and not self.buffer.strip():
                await self._read(20)
                if self.pending:
                    await self.connection.keep_alive()
        return not self.ended

    async def send(self, stream):
        budget = remaining = TEXT_BUDGET
        while self.buffer.strip():
            if remaining == budget:
                self.buffer = self.buffer.lstrip()
            size = len(self.buffer)
            if size > remaining:
                # Cut after the last whole word that fits. A word that does not
                # fit waits for the next stream; only an empty stream splits an
                # unbroken word, so every stream makes progress.
                boundary = self.buffer.rfind(" ", 0, remaining + 1)
                if boundary > 0:
                    size = boundary
                elif remaining < budget:
                    break
                else:
                    size = remaining
            async with asyncio.timeout(5):
                await stream.send_text_chunk(self.buffer[:size])
            self.buffer = self.buffer[size:]
            remaining -= size
            if self.buffer or not remaining:
                break
            await self._read(TEXT_PAUSE)
        async with asyncio.timeout(5):
            await stream.finish()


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


async def _cleanup(operation):
    with suppress(OSError, WebSocketException, SonioxError, RuntimeError):
        async with asyncio.timeout(5):
            await operation


@asynccontextmanager
async def _source(iterable):
    iterator = aiter(iterable)
    try:
        yield iterator
    finally:
        if close := getattr(iterator, "aclose", None):
            await _cleanup(close())


async def _cancel(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def _exchange(session, upload):
    """Monitor both directions. A close can race buffered terminal frames."""
    sender = asyncio.create_task(upload)

    async def receive(deadline):
        reader = asyncio.create_task(session.receive_event())
        try:
            async with asyncio.timeout_at(deadline) as turn, asyncio.timeout(15):
                done, _ = await asyncio.wait(
                    (reader, sender), return_when=asyncio.FIRST_COMPLETED
                )
                if reader not in done and (failure := sender.exception()):
                    if not isinstance(failure.__cause__ or failure, ConnectionClosed):
                        if isinstance(failure, SonioxError):
                            raise failure
                        raise ServiceError(
                            f"Upload failed: {type(failure).__name__}"
                        ) from None
                event = await reader
                if event is None:
                    raise ServiceError("Socket closed before completion")
                return event
        except TimeoutError:
            if turn.expired():
                return None
            raise
        finally:
            if not reader.done():
                await _cancel(reader)

    try:
        yield receive
    finally:
        await _cancel(sender)

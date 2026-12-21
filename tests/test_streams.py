"""Run the real SDK against local WebSocket peers."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.components import stt, tts
from homeassistant.exceptions import HomeAssistantError
from soniox.realtime.async_stt import AsyncRealtimeSTTSession
from websockets.asyncio.server import serve

from custom_components.soniox.client import Client, ServiceError, _Text
from custom_components.soniox.stt import SonioxSTT
from custom_components.soniox.tts import SonioxTTS

pytestmark = pytest.mark.usefixtures("socket_enabled")


@asynccontextmanager
async def peer(handler):
    completed = asyncio.get_running_loop().create_future()

    async def check(ws):
        assert ws.request.headers["Authorization"] == "Bearer test"
        config = json.loads(await ws.recv())
        assert "api_key" not in config
        await handler(ws, config)

    async def connect(ws):
        # websockets normally logs and swallows handler failures. Surface them
        # even when the expected client result is a disconnect or an error.
        try:
            await check(ws)
        except Exception as exc:
            completed.set_result(exc)
        else:
            completed.set_result(None)

    async with asyncio.timeout(6), serve(connect, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        client = Client("test", websocket_base_url=url, tts_websocket_base_url=url)
        try:
            yield SimpleNamespace(runtime_data=client, entry_id="test", options={})
        finally:
            await client.close()
        if failure := await completed:
            raise failure


@pytest.mark.parametrize("mode", ["endpoint", "eof", "error", "disconnect"])
async def test_transcript(hass, mode, caplog):
    async def server(ws, config):
        assert config["language_hints"] == ["ko"]
        assert config["enable_endpoint_detection"]
        assert config["context"]["terms"] == ["테스트"]
        assert await ws.recv() == b"pcm"
        if mode == "error":
            await ws.send('{"error_code":429,"error_message":"limit"}')
            return
        if mode == "disconnect":
            return
        await ws.send(
            json.dumps(
                {
                    "tokens": [
                        {"text": "불", "is_final": True},
                        {"text": " 꺼", "is_final": False},
                    ]
                }
            )
        )
        tokens = [{"text": " 켜", "is_final": True}]
        if mode == "endpoint":
            tokens.append({"text": "<end>", "is_final": True})
        else:
            assert await ws.recv() == ""
        await ws.send(json.dumps({"tokens": tokens, "finished": mode == "eof"}))
        await ws.wait_closed()

    async def audio():
        yield b"pcm"
        while mode == "error":
            await asyncio.sleep(0.001)
            yield b"pcm"
        if mode != "eof":
            await asyncio.Event().wait()

    hass.states.async_set("light.test", "on", {"friendly_name": "테스트"})
    hass.states.async_set("light.hidden", "off")
    async with peer(server) as entry:
        entity = SonioxSTT(entry)
        entity.hass = hass
        with patch(
            "custom_components.soniox.stt.async_should_expose",
            side_effect=lambda h, a, e: e == "light.test",
        ):
            results = [
                r
                async for r in entity.async_process_audio_stream_with_progress(
                    SimpleNamespace(language="ko"), audio()
                )
            ]
    if mode == "error":
        assert "429" in caplog.text
    if mode in ("error", "disconnect"):
        assert results == [stt.SpeechResult(None, stt.SpeechResultState.ERROR)]
    else:
        assert results == [
            stt.PartialSpeechResult("불 꺼"),
            stt.SpeechResult("불 켜", stt.SpeechResultState.SUCCESS),
        ]


async def frame(ws, config, **data):
    await ws.send(json.dumps({"stream_id": config["stream_id"], **data}))


async def test_reply_starts_before_text_ends():
    played = asyncio.Event()

    async def server(ws, config):
        assert config["voice"] == "sample" and config["audio_format"] == "mp3"
        assert json.loads(await ws.recv())["text"] == "첫 문장."
        await frame(ws, config, audio="YQ==")
        assert json.loads(await ws.recv())["text"] == " 끝."
        assert json.loads(await ws.recv())["text_end"]
        await frame(ws, config, audio="Yg==", audio_end=True)
        await frame(ws, config, terminated=True)
        await ws.wait_closed()

    async def text():
        yield "첫 문장."
        await played.wait()
        yield " 끝."

    async with peer(server) as entry:
        entry.runtime_data.tts_languages = ["ko"]
        entry.runtime_data.voices = {"sample": "Sample"}
        entity = SonioxTTS(entry, "ko")
        response = await entity.async_stream_tts_audio(
            tts.TTSAudioRequest("ko", {}, text())
        )
        assert await anext(response.data_gen) == b"a"
        played.set()
        assert [chunk async for chunk in response.data_gen] == [b"b"]


@pytest.mark.parametrize("speech", [False, True])
async def test_microphone_deadlines(speech, monkeypatch):
    monkeypatch.setattr("custom_components.soniox.client.NO_SPEECH", 0.1)
    monkeypatch.setattr("custom_components.soniox.client.MAX_COMMAND", 0.1)
    stopped = asyncio.Event()
    released = asyncio.Event()
    close = AsyncRealtimeSTTSession.close

    async def slow_close(session):
        await released.wait()
        await close(session)
        raise OSError

    monkeypatch.setattr(AsyncRealtimeSTTSession, "close", slow_close)

    async def mic():
        try:
            yield b"pcm"
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def server(ws, config):
        await ws.recv()
        if speech:
            await ws.send('{"tokens":[{"text":"go","is_final":false}]}')
            assert await ws.recv() == ""
            await ws.send('{"tokens":[{"text":"go","is_final":true}],"finished":true}')
        await ws.wait_closed()

    async with peer(server) as entry:
        try:
            async with asyncio.timeout(1):
                results = [
                    r async for r in entry.runtime_data.transcribe(mic(), "en", [])
                ]
            assert results[-1] == ("go" if speech else "", True)
            assert stopped.is_set()
        finally:
            released.set()


async def test_buffered_auth_failure_after_sender_stops(hass):
    failed = asyncio.Event()

    async def server(ws, config):
        await ws.recv()
        await ws.send('{"tokens":[{"text":"go"}]}')
        await ws.send('{"error_code":401,"error_type":"unauthenticated"}')
        await ws.close()

    async def audio():
        try:
            while True:
                yield b"pcm"
                await asyncio.sleep(0.01)
        finally:
            failed.set()

    async with peer(server) as entry:
        entry.async_start_reauth = Mock()
        entity = SonioxSTT(entry)
        entity.hass = hass
        with patch("custom_components.soniox.stt._names", return_value=[]):
            results = entity.async_process_audio_stream_with_progress(
                SimpleNamespace(language="en"), audio()
            )
            assert await anext(results) == stt.PartialSpeechResult("go")
            await failed.wait()
            assert [r async for r in results] == [
                stt.SpeechResult(None, stt.SpeechResultState.ERROR)
            ]
        entry.async_start_reauth.assert_called_once_with(hass)


async def test_upload_failure_interrupts_receive():
    async def server(ws, config):
        await ws.wait_closed()

    async def audio():
        yield b"pcm"
        await asyncio.sleep(0.02)
        raise OSError

    async with peer(server) as entry:
        with pytest.raises(ServiceError, match="OSError"):
            await anext(entry.runtime_data.transcribe(audio(), "en", []))


async def test_tts_permission_denied(hass):
    async def server(ws, config):
        assert config["language"] == "ko" and config["voice"] == "sample"
        await ws.recv()
        await frame(
            ws,
            config,
            error_code=403,
            error_type="permission_denied",
            error_message="private",
        )

    async with peer(server) as entry:
        entry.async_start_reauth = Mock()
        entry.runtime_data.tts_languages = ["af", "en", "ko"]
        entry.runtime_data.voices = {"sample": "Sample"}
        entity = SonioxTTS(entry, "ko-KR")
        entity.hass = hass
        with pytest.raises(HomeAssistantError, match="403: permission_denied") as error:
            await entity.async_get_tts_audio(
                "test", entity.default_language, {"voice": None}
            )
        assert "private" not in str(error.value)
        entry.async_start_reauth.assert_called_once_with(hass)


@pytest.mark.parametrize("pause", [True, False])
async def test_tts_sequential_streams(pause, monkeypatch):
    monkeypatch.setattr("custom_components.soniox.client.TEXT_PAUSE", 0.05)
    monkeypatch.setattr("custom_components.soniox.client.TEXT_BUDGET", 6)
    resume = asyncio.Event()

    async def server(ws, config):
        first = config["stream_id"]
        for index in range(2):
            if index:
                config = json.loads(await ws.recv())
                assert config["stream_id"] != first
            chunk = json.loads(await ws.recv())
            assert chunk["text"].strip() == ["first", "last"][index]
            assert json.loads(await ws.recv())["text_end"]
            await frame(ws, config, audio="YQ==", audio_end=True)
            await frame(ws, config, terminated=True)
            resume.set()
        await ws.wait_closed()

    async def text():
        yield " "
        if pause:
            yield "first"
            await resume.wait()
            yield "last"
        else:
            yield "first last"

    async with peer(server) as entry:
        assert [
            c async for c in entry.runtime_data.synthesize(text(), "en", "sample")
        ] == [b"a", b"a"]


@pytest.mark.parametrize(
    ("budget", "chunks", "streams"),
    [
        # A word that does not fit the rest of a stream moves whole to the next.
        (8, ["first", " last"], ["first", "last"]),
        # A word that ends exactly at the budget stays; the space is not sent.
        (5, ["first last"], ["first", "last"]),
        (10, ["first", " last", " more"], ["first last", "more"]),
        # Unbroken text longer than a stream still makes progress.
        (4, ["abcdefghij"], ["abcd", "efgh", "ij"]),
        (4, ["ab", "cdefgh"], ["ab", "cdef", "gh"]),
        (8, ["  first  ", "  "], ["first  "]),
    ],
)
async def test_text_streams_keep_words_whole(budget, chunks, streams, monkeypatch):
    monkeypatch.setattr("custom_components.soniox.client.TEXT_BUDGET", budget)
    monkeypatch.setattr("custom_components.soniox.client.TEXT_PAUSE", 0.05)

    async def source():
        for chunk in chunks:
            yield chunk

    class Stream:
        def __init__(self):
            self.text = ""

        async def send_text_chunk(self, text):
            self.text += text

        async def finish(self):
            pass

    text = _Text(source(), SimpleNamespace(keep_alive=None))
    sent = []
    while await text.ready():
        stream = Stream()
        await text.send(stream)
        sent.append(stream.text)
    assert sent == streams

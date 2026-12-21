"""Run the real SDK against local WebSocket peers."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components import stt, tts
from websockets.asyncio.server import serve

from custom_components.soniox.client import Client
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
            assert await ws.recv() in ("", b"")
        await ws.send(json.dumps({"tokens": tokens, "finished": mode == "eof"}))
        await ws.wait_closed()

    async def audio():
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


async def test_reply_starts_before_text_ends():
    played = asyncio.Event()

    async def server(ws, config):
        assert config["voice"] == "sample" and config["audio_format"] == "mp3"
        assert json.loads(await ws.recv())["text"] == "첫 문장."
        await ws.send('{"audio":"YQ=="}')
        assert json.loads(await ws.recv())["text"] == " 끝."
        assert json.loads(await ws.recv())["text_end"]
        await ws.send('{"audio":"Yg==","audio_end":true}')
        await ws.send('{"terminated":true}')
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

"""Exercise credentials through HA and the SDK."""

from unittest.mock import patch

import httpx
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant.common import MockConfigEntry

from custom_components.soniox.client import Client


async def test_credentials(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)

    def respond(request):
        if request.headers["authorization"] != "Bearer valid":
            return httpx.Response(401, json={"message": "Invalid credentials"})
        if request.url.path.endswith("/tts-models"):
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "id": "tts-rt-v2",
                            "name": "Test",
                            "languages": [{"code": "ko", "name": "Korean"}],
                            "voices": [
                                {
                                    "id": "sample",
                                    "description": "Sample",
                                    "gender": "female",
                                }
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "id": "stt-rt-v6",
                        "name": "Test",
                        "languages": [{"name": "Korean", "code": "ko"}],
                        "transcription_mode": "real_time",
                        "context_version": 2,
                        "translation_targets": [],
                        "two_way_translation_pairs": [],
                        "one_way_translation": None,
                        "two_way_translation": None,
                        "supports_language_hints_strict": True,
                    }
                ]
            },
        )

    def client(key):
        return Client(key, transport=httpx.MockTransport(respond))

    manager = hass.config_entries
    with (
        patch("custom_components.soniox.Client", client),
        patch("custom_components.soniox.config_flow.Client", client),
    ):
        result = await manager.flow.async_init(
            "soniox", context={"source": "user"}, data={"api_key": "bad"}
        )
        assert result["errors"] == {"base": "invalid_auth"}
        manager.flow.async_abort(result["flow_id"])
        entry = MockConfigEntry(domain="soniox", data={"api_key": "expired"})
        entry.add_to_hass(hass)
        await manager.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state == ConfigEntryState.SETUP_ERROR
        (flow,) = manager.flow.async_progress_by_handler("soniox")
        assert flow["step_id"] == "reauth_confirm"
        result = await manager.flow.async_configure(
            flow["flow_id"], {"api_key": "valid"}
        )
        await hass.async_block_till_done()
        assert result["reason"] == "reauth_successful"
        assert entry.data["api_key"] == "valid"
        assert entry.state == ConfigEntryState.LOADED
        assert hass.states.get("stt.soniox") and hass.states.get("tts.soniox")
        form = await manager.options.async_init(entry.entry_id)
        assert form["data_schema"]({"voice": "sample"}) == {"voice": "sample"}
        manager.options.async_abort(form["flow_id"])
        assert await manager.async_unload(entry.entry_id)

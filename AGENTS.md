# ha-soniox

Home Assistant custom integration (`custom_components/soniox`) that gives Assist Soniox real-time speech-to-text and text-to-speech. Public repository: never commit API keys, household names, addresses or entity IDs from a real home.

## Design

- `client.py` owns everything Soniox: authentication, WebSocket sessions, error mapping. It imports nothing from Home Assistant except types passed in, so a later full-duplex voice agent can reuse it. `stt.py` and `tts.py` only adapt it to Home Assistant's entity contracts.
- Soniox decides the end of speech (semantic endpointing, `requires_external_vad = False`); the STT entity reports partial transcripts.
- The STT request carries Assist-exposed entity, area and floor names as recognition context.
- Few options: the API key, and the default voice. Models are constants bumped by release.
- Authenticate with the `Authorization: Bearer` header; the `api_key` start-message field stops working on 2027-01-15.

## Working here

- `uv run pytest` runs the offline suite against a fake Soniox server; tests exist only for behaviour that has broken or would break silently.
- `SONIOX_API_KEY=… uv run scripts/live_check.py` checks the real API (Korean round trip and latency).
- Release: bump `manifest.json` version, tag `vX.Y.Z`, publish a GitHub release; HACS installs from releases.

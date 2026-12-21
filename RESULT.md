# Soniox 0.1.0 implementation report

Branch `feat/integration` from `ca7f473`. Local only. Implementation commits in order:

- `bb35f7c` — Validate credentials and recover from revoked access.
- `b60194b` — Stream Assist speech and test the actual SDK against local WebSockets.
- `f469703` — Switch to the matching Core test fixtures and remove compatibility shims.
- `9f53115` — Add installation instructions, HACS metadata and CI.
- `f1e7d71` — Propagate peer assertion failures in error-path tests.

## Transport decision

Use the official `soniox==2.13.0`. Its async STT config accepts structured context, language hints and endpoint detection. The session exposes individual token events and an end-of-input operation. The async TTS session accepts incremental text and exposes audio and terminal events. Local peers verified Bearer upgrade headers and absence of the deprecated start-message key for both services.

The SDK declares `httpx>0.25.0`, `pydantic>2` and `websockets>=14.0`. [Core 2026.12.2 constraints](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/package_constraints.txt) specify 0.28.1, 2.14.4 and >=15.0.1 respectively. Core aliases httpx to httpx2 2.14.0 at startup. Tests exercised the SDK under that alias. The client and its constants have no HA imports.

## Contract decisions

- One authenticated model-list request validates the key. An anonymous GET to /v1/models returned 401. Setup loads both model lists. Listing models cannot prove permission to stream. The TTS model's built-in voices work across languages. The first returned voice is the fallback when an option is absent or stale.
- Assist labels its stream WAV but delivers raw signed little-endian PCM at 16 kHz, mono, 16 bit. Keep finalized text and replace speculative tokens. Return on the first Soniox `<end>`. At input EOF send the SDK's empty frame and drain through `finished`. An unexpected disconnect is an error. Core's default Assist pipeline consumes only the final result even though the entity provides partials.
- The documented context limit is 8,000 tokens. Without an exact tokenizer, cap serialized terms conservatively at just under 8,000 UTF-8 bytes. This can omit later names in large homes. Include area and floor names, then exposed entity names and resolved aliases.
- Start TTS on the first nonempty fragment to avoid the Soniox idle-text timeout during LLM startup. Long mid-reply pauses can still time out. Consume through `terminated`, including audio on the last payload. Keep MP3 for both streaming and one-shot playback.
- Core 2026.11.0 exports PartialSpeechResult. 2026.10.0 lacks this progress contract. The HACS minimum follows that API. Only Core 2026.12.2 was run.

## Verification and remaining checks

The latest pytest-homeassistant-custom-component release available (0.13.375) pins Core 2026.10.4 and imports removed logger internals. Use [Core's official pytest-homeassistant](https://github.com/home-assistant/core/tree/2026.12.2/packages/pytest-homeassistant) 2026.12.2 instead. Its documentation prohibits installing both plugins together.

Offline pytest and Ruff passed. HA loaded both entities after reauthentication. The Core 2026.12.2 hassfest manifest and translation validators passed locally. Full GitHub Actions and HACS installation remain unverified until publication.

No authenticated live traffic was sent. Check model availability, Korean voice selection, recognition quality with names and aliases, semantic endpoint timing, and MP3 playback on iOS and HA media players. Measure first audio and end-to-end latency with the actual conversation agent on the target VM. Verify real WebSocket permission failures and key replacement. Do not include household transcripts or credentials in public logs.

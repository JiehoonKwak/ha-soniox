# Soniox for Home Assistant

Use Soniox for real-time speech recognition and speech synthesis in Home Assistant Assist.

- Recognize Korean and other languages supported by Soniox.
- Receive partial transcripts and let Soniox detect when you finish speaking.
- Improve recognition with names and aliases of entities exposed to Assist, plus area and floor names and aliases.
- Stream replies as MP3 while your conversation agent is still generating text.

## Install

Requires Home Assistant 2026.11.0 or later.

- **HACS** (**Settings → Marketplace** on 2026.11+) — open **Custom repositories**, add `https://github.com/JiehoonKwak/ha-soniox` as an **Integration**, then download Soniox.
- **Manual** — Copy `custom_components/soniox` into your Home Assistant configuration directory under `custom_components/`.

Restart Home Assistant.

## Set up

1. Create an [API key in Soniox Console](https://console.soniox.com/) with **Model listing** (`models:read`), **Speech-to-text (real-time)** (`stt_rt:write`), and **Text-to-speech (real-time)** (`tts_rt:write`) permissions.
2. In **Settings → Devices & services → Add integration**, select **Soniox** and enter the key. Use **Configure** to change the default voice.
3. In **Settings → Voice assistants**, edit your Assist pipeline. Choose your language, select Soniox for speech-to-text and text-to-speech, and select your conversation agent.

Soniox receives microphone audio, the recognition names listed above, and text to synthesize. Soniox usage charges may apply.

## License

[MIT](LICENSE)

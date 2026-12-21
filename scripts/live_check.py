#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "soniox==2.13.0",
# ]
# ///
"""Independent live check for Soniox real-time Korean STT and TTS.

Exercises the official `soniox` async Python SDK directly (no Home Assistant
integration code) to verify Korean model/voice availability, real-time TTS
synthesis latency, real-time STT streaming accuracy and semantic endpointing
latency, and the effect of recognition context.

Usage:
    SONIOX_API_KEY=... uv run scripts/live_check.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import uuid4

import httpx
from soniox import AsyncSonioxClient
from soniox.errors import SonioxError, SonioxRealtimeError
from soniox.types import (
    TOKEN_TEXT_END,
    TOKEN_TEXT_FIN,
    Model,
    RealtimeSTTConfig,
    RealtimeTTSConfig,
    StructuredContext,
    StructuredContextGeneralItem,
    Token,
    TtsModel,
)

DEFAULT_STT_MODEL = "stt-rt-v6"
DEFAULT_TTS_MODEL = "tts-rt-v2"
PREFERRED_VOICES = ("Mina", "Maya", "Daniel", "Adrian")

SAMPLE_RATE = 16000
NUM_CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
BYTES_PER_SEC = SAMPLE_RATE * NUM_CHANNELS * SAMPLE_WIDTH_BYTES
BYTES_PER_MS = BYTES_PER_SEC // 1000

DEFAULT_PHRASES: tuple[str, ...] = (
    "거실 불 켜줘",
    "에어컨 이십삼 도로 맞춰줘",
    "안방 아카라 조명 꺼줘",
    "서재 루트론 블라인드 내려줘",
    "다용도실 공기청정기 켜줘",
)

DEFAULT_CONTEXT = StructuredContext(
    general=[
        StructuredContextGeneralItem(key="domain", value="스마트홈 음성 제어"),
        StructuredContextGeneralItem(key="assistant", value="Home Assistant Assist"),
    ],
    terms=[
        "거실",
        "안방",
        "서재",
        "다용도실",
        "주방",
        "에어컨",
        "아카라",
        "루트론",
        "조명",
        "블라인드",
        "공기청정기",
    ],
)


@dataclass(slots=True)
class TtsResult:
    phrase: str
    pcm: bytes
    connect_ms: float
    ttfa_ms: float
    audio_end_ms: float | None
    total_ms: float
    audio_dur_ms: float
    chunk_count: int


@dataclass(slots=True)
class SttResult:
    source: str
    transcript: str
    exact_match: bool
    cer: float
    speech_to_endpoint_ms: float | None
    endpoint_seen: bool
    endpoint_count: int
    partials_seen: bool
    partial_events: int
    last_token_end_ms: int | None
    connect_ms: float


# ---------------------------------------------------------------------------
# Text normalization, CER, and display-width table formatting
# ---------------------------------------------------------------------------


def normalize_for_cer(text: str) -> str:
    """NFC-normalize and strip punctuation, symbols, and whitespace for Korean CER."""
    nfc = unicodedata.normalize("NFC", text)
    chars: list[str] = []
    for ch in nfc:
        if ch.isspace():
            continue
        cat = unicodedata.category(ch)
        if cat[0] in ("P", "S"):
            continue
        chars.append(ch.lower())
    return "".join(chars)


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_cer(reference: str, hypothesis: str) -> float:
    ref = normalize_for_cer(reference)
    hyp = normalize_for_cer(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    return levenshtein(ref, hyp) / len(ref)


def display_width(text: str) -> int:
    """Terminal column width accounting for full-width/wide Hangul characters."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_display(text: str, target_width: int, align: str = "left") -> str:
    pad = max(0, target_width - display_width(text))
    if align == "right":
        return (" " * pad) + text
    return text + (" " * pad)


def truncate_display(text: str, max_width: int) -> str:
    if display_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w > max_width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def format_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    alignments: Sequence[str] | None = None,
) -> str:
    aligns = alignments or ("left",) * len(headers)
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))

    lines = [
        "  ".join(pad_display(h, widths[i], aligns[i]) for i, h in enumerate(headers)),
        "  ".join("-" * widths[i] for i in range(len(headers))),
    ]
    for row in rows:
        lines.append("  ".join(pad_display(row[i], widths[i], aligns[i]) for i in range(len(headers))))
    return "\n".join(lines)


def fmt_ms(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return "-"
    if signed:
        return f"{value:+.0f}ms"
    return f"{value:.0f}ms"


# ---------------------------------------------------------------------------
# Soniox API workflows
# ---------------------------------------------------------------------------


def supports_korean(languages: Sequence[object]) -> bool:
    return any(getattr(lang, "code", None) == "ko" for lang in languages)


def select_voice(tts_models: Sequence[TtsModel], model_id: str, requested_voice: str | None) -> str:
    if requested_voice:
        return requested_voice
    target = next((m for m in tts_models if m.id == model_id), None)
    if target is None and tts_models:
        target = tts_models[0]
    if target and target.voices:
        available = {v.id for v in target.voices}
        for preferred in PREFERRED_VOICES:
            if preferred in available:
                return preferred
        return target.voices[0].id
    return PREFERRED_VOICES[0]


async def synthesize_phrase(
    client: AsyncSonioxClient,
    phrase: str,
    *,
    model: str,
    voice: str,
    stream_id: str,
    timeout_sec: float,
) -> TtsResult:
    """Synthesize one Korean phrase over real-time TTS WebSocket as 16 kHz mono s16le."""
    config = RealtimeTTSConfig(
        stream_id=stream_id,
        model=model,
        language="ko",
        voice=voice,
        audio_format="pcm_s16le",
        sample_rate=SAMPLE_RATE,
    )

    chunks: list[bytes] = []
    t_first_audio: float | None = None
    t_audio_end: float | None = None
    t_terminated: float | None = None

    t_connect_start = time.perf_counter()
    async with asyncio.timeout(timeout_sec):
        async with client.realtime.tts.connect(
            config=config,
            connect_timeout_sec=timeout_sec,
        ) as conn:
            t_send = time.perf_counter()
            await conn.send_text_chunk(phrase, text_end=True)

            async for event in conn.receive_events():
                now = time.perf_counter()
                if event.error_code is not None or event.error_message is not None:
                    raise SonioxRealtimeError(
                        event.error_message or "Realtime TTS stream failed",
                        error_code=event.error_code,
                    )
                chunk = event.audio_bytes()
                if chunk:
                    if t_first_audio is None:
                        t_first_audio = now
                    chunks.append(chunk)
                if event.audio_end and t_audio_end is None:
                    t_audio_end = now
                if event.terminated:
                    t_terminated = now
                    break

    pcm = b"".join(chunks)
    if not pcm or t_first_audio is None:
        raise SonioxRealtimeError(f"Realtime TTS returned no audio for phrase: {phrase!r}")
    if t_terminated is None:
        raise SonioxRealtimeError(f"Realtime TTS closed before terminated=true for phrase: {phrase!r}")

    return TtsResult(
        phrase=phrase,
        pcm=pcm,
        connect_ms=(t_send - t_connect_start) * 1000.0,
        ttfa_ms=(t_first_audio - t_send) * 1000.0,
        audio_end_ms=(t_audio_end - t_send) * 1000.0 if t_audio_end is not None else None,
        total_ms=(t_terminated - t_send) * 1000.0,
        audio_dur_ms=(len(pcm) / BYTES_PER_SEC) * 1000.0,
        chunk_count=len(chunks),
    )


def slice_pcm(data: bytes, chunk_bytes: int) -> list[bytes]:
    return [data[i : i + chunk_bytes] for i in range(0, len(data), chunk_bytes)]


async def transcribe_clip(
    client: AsyncSonioxClient,
    source: str,
    pcm: bytes,
    *,
    model: str,
    context: StructuredContext | None,
    chunk_ms: int,
    silence_ms: int,
    timeout_sec: float,
    max_endpoint_delay_ms: int | None = None,
    endpoint_latency_level: int | None = None,
) -> SttResult:
    """Stream 16 kHz mono s16le PCM + trailing silence to real-time STT at real-time pace."""
    config = RealtimeSTTConfig(
        model=model,
        audio_format="pcm_s16le",
        sample_rate=SAMPLE_RATE,
        num_channels=NUM_CHANNELS,
        language_hints=["ko"],
        enable_endpoint_detection=True,
        context=context,
        max_endpoint_delay_ms=max_endpoint_delay_ms,
        endpoint_latency_adjustment_level=endpoint_latency_level,
    )

    chunk_bytes = chunk_ms * BYTES_PER_MS
    speech_chunks = slice_pcm(pcm, chunk_bytes)
    silence_chunks = slice_pcm(bytes(silence_ms * BYTES_PER_MS), chunk_bytes) if silence_ms > 0 else []

    final_tokens: list[Token] = []
    partials_seen = False
    partial_events = 0
    endpoint_count = 0
    t_speech_end: float | None = None
    t_endpoint: float | None = None
    t_last_final: float | None = None
    t_finished: float | None = None

    total_budget_sec = (len(pcm) / BYTES_PER_SEC) + (silence_ms / 1000.0) + timeout_sec
    t_connect_start = time.perf_counter()

    async with asyncio.timeout(total_budget_sec):
        async with client.realtime.stt.connect(
            config=config,
            connect_timeout_sec=timeout_sec,
        ) as session:
            t_connected = time.perf_counter()

            async def send_audio() -> None:
                nonlocal t_speech_end
                stream_start = time.perf_counter()
                sent_sec = 0.0

                for idx, chunk in enumerate(speech_chunks):
                    await session.send_byte_chunk(chunk)
                    sent_sec += len(chunk) / BYTES_PER_SEC
                    if idx == len(speech_chunks) - 1:
                        t_speech_end = time.perf_counter()
                    delay = (stream_start + sent_sec) - time.perf_counter()
                    if delay > 0:
                        await asyncio.sleep(delay)

                if t_speech_end is None:
                    t_speech_end = time.perf_counter()

                for chunk in silence_chunks:
                    await session.send_byte_chunk(chunk)
                    sent_sec += len(chunk) / BYTES_PER_SEC
                    delay = (stream_start + sent_sec) - time.perf_counter()
                    if delay > 0:
                        await asyncio.sleep(delay)

                await session.finish()

            async def receive_transcript() -> None:
                nonlocal partials_seen, partial_events, endpoint_count
                nonlocal t_endpoint, t_last_final, t_finished

                async for event in session.receive_events():
                    now = time.perf_counter()
                    # AsyncRealtimeSTTSession.receive_event() does not raise on error events.
                    if event.error_code is not None or event.error_message is not None:
                        raise SonioxRealtimeError(
                            event.error_message or "Realtime STT stream failed",
                            error_type=event.error_type,
                            error_code=event.error_code,
                        )
                    event_has_partial = False
                    for token in event.tokens:
                        if token.text == TOKEN_TEXT_END:
                            endpoint_count += 1
                            t_endpoint = now
                        elif token.text == TOKEN_TEXT_FIN:
                            continue
                        elif token.is_final:
                            final_tokens.append(token)
                            t_last_final = now
                        elif token.text:
                            partials_seen = True
                            event_has_partial = True
                    if event_has_partial:
                        partial_events += 1
                    if event.finished:
                        t_finished = now
                        break

                if t_finished is None:
                    raise SonioxRealtimeError(
                        f"Realtime STT closed before finished=true for phrase: {source!r}"
                    )

            try:
                async with asyncio.TaskGroup() as tg:
                    tg.create_task(send_audio())
                    tg.create_task(receive_transcript())
            except* (SonioxError, httpx.HTTPError, TimeoutError, OSError) as eg:
                raise eg.exceptions[0] from None

    if t_finished is None:
        raise SonioxRealtimeError(f"Realtime STT closed before finished=true for phrase: {source!r}")

    transcript = "".join(t.text for t in final_tokens).strip()
    exact_match = (
        unicodedata.normalize("NFC", transcript) == unicodedata.normalize("NFC", source.strip())
    )
    cer = compute_cer(source, transcript)

    t_done_signal = t_endpoint if t_endpoint is not None else (t_last_final or t_finished)
    speech_to_endpoint_ms = (
        (t_done_signal - t_speech_end) * 1000.0
        if t_speech_end is not None and t_done_signal is not None
        else None
    )
    last_token_end_ms = next(
        (t.end_ms for t in reversed(final_tokens) if t.end_ms is not None),
        None,
    )

    return SttResult(
        source=source,
        transcript=transcript,
        exact_match=exact_match,
        cer=cer,
        speech_to_endpoint_ms=speech_to_endpoint_ms,
        endpoint_seen=t_endpoint is not None,
        endpoint_count=endpoint_count,
        partials_seen=partials_seen,
        partial_events=partial_events,
        last_token_end_ms=last_token_end_ms,
        connect_ms=(t_connected - t_connect_start) * 1000.0,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def print_models_section(
    stt_models: Sequence[Model],
    tts_models: Sequence[TtsModel],
    selected_tts_model: str,
) -> None:
    print("=== 1. Models & Voices ===")

    stt_rows: list[list[str]] = []
    for m in stt_models:
        controls: list[str] = []
        if m.supports_max_endpoint_delay:
            controls.append("max_delay")
        if m.supports_endpoint_sensitivity:
            controls.append("sens")
        if m.supports_endpoint_latency_adjustment:
            controls.append(f"lat_lvl(0-{m.endpoint_latency_adjustment_max_level})")
        if m.supports_agent_text_input:
            controls.append("agent_text")
        stt_rows.append([
            m.id,
            m.transcription_mode,
            m.aliased_model_id or "-",
            "yes" if supports_korean(m.languages) else "no",
            ",".join(controls) if controls else "-",
        ])

    print("\nSTT models:")
    print(format_table(["Model", "Mode", "Alias Of", "ko", "Endpoint / Agent Controls"], stt_rows))

    tts_rows: list[list[str]] = []
    for m in tts_models:
        features: list[str] = []
        if m.supports_timestamps:
            features.append("timestamps")
        if m.supports_voice_cloning:
            features.append("cloning")
        if m.supports_speed_adjustment:
            features.append("speed")
        if m.supports_silence_reduction:
            features.append("reduce_silence")
        tts_rows.append([
            m.id,
            m.aliased_model_id or "-",
            "yes" if supports_korean(m.languages) else "no",
            str(len(m.voices)),
            ",".join(features) if features else "-",
        ])

    print("\nTTS models:")
    print(
        format_table(
            ["Model", "Alias Of", "ko", "Voices", "Features"],
            tts_rows,
            alignments=("left", "left", "left", "right", "left"),
        )
    )

    seen_voice_sets: set[tuple[str, ...]] = set()
    ordered_tts = sorted(
        tts_models,
        key=lambda m: (m.id != selected_tts_model, m.aliased_model_id is not None, m.id),
    )
    for m in ordered_tts:
        voice_key = tuple(v.id for v in m.voices)
        if voice_key in seen_voice_sets:
            continue
        seen_voice_sets.add(voice_key)
        voice_rows = [
            [v.id, v.gender, truncate_display(v.description, 60)]
            for v in m.voices
        ]
        print(f"\nTTS voices for {m.id} ({len(m.voices)}):")
        if voice_rows:
            print(format_table(["Voice", "Gender", "Description"], voice_rows))
        else:
            print("  (none reported)")


def print_tts_section(results: Sequence[TtsResult], *, model: str, voice: str) -> None:
    print(f"\n=== 2. Real-Time TTS ({model}, voice={voice}, pcm_s16le 16kHz mono) ===")
    rows = [
        [
            str(i),
            r.phrase,
            fmt_ms(r.audio_dur_ms),
            fmt_ms(r.connect_ms),
            fmt_ms(r.ttfa_ms),
            fmt_ms(r.total_ms),
            str(r.chunk_count),
        ]
        for i, r in enumerate(results, start=1)
    ]
    print(
        format_table(
            ["#", "Phrase", "Audio", "Connect", "TTFA", "Total", "Chunks"],
            rows,
            alignments=("right", "left", "right", "right", "right", "right", "right"),
        )
    )
    med_ttfa = statistics.median(r.ttfa_ms for r in results)
    med_total = statistics.median(r.total_ms for r in results)
    med_conn = statistics.median(r.connect_ms for r in results)
    print(f"Median: connect={med_conn:.0f}ms, TTFA={med_ttfa:.0f}ms, total={med_total:.0f}ms")


def _format_endpoint_cell(r: SttResult) -> str:
    val = fmt_ms(r.speech_to_endpoint_ms, signed=True)
    if r.endpoint_seen:
        suffix = f"<end> x{r.endpoint_count}" if r.endpoint_count > 1 else "<end>"
        return f"{val} ({suffix})"
    return f"{val} (finish)"


def print_stt_table(title: str, results: Sequence[SttResult]) -> None:
    print(f"\n{title}")
    rows = [
        [
            str(i),
            r.source,
            r.transcript or "(empty)",
            "yes" if r.exact_match else "no",
            f"{r.cer * 100:.1f}%",
            _format_endpoint_cell(r),
            f"yes ({r.partial_events})" if r.partials_seen else "no",
        ]
        for i, r in enumerate(results, start=1)
    ]
    print(
        format_table(
            ["#", "Source", "Transcript", "Exact", "CER", "Speech->End", "Partials"],
            rows,
            alignments=("right", "left", "left", "left", "right", "right", "left"),
        )
    )
    mean_cer = statistics.mean(r.cer for r in results) * 100.0
    ep_values = [r.speech_to_endpoint_ms for r in results if r.speech_to_endpoint_ms is not None]
    med_ep = f"{statistics.median(ep_values):+.0f}ms" if ep_values else "-"
    ep_hits = sum(1 for r in results if r.endpoint_seen)
    exact_hits = sum(1 for r in results if r.exact_match)
    print(
        f"Summary: exact={exact_hits}/{len(results)}, mean_CER={mean_cer:.1f}%, "
        f"endpoints={ep_hits}/{len(results)}, median_speech->end={med_ep}"
    )


def print_context_diff(with_ctx: Sequence[SttResult], without_ctx: Sequence[SttResult]) -> None:
    print("\n=== 4. Context Comparison ===")
    diff_rows: list[list[str]] = []
    for i, (wc, nc) in enumerate(zip(with_ctx, without_ctx, strict=True), start=1):
        if wc.transcript != nc.transcript:
            diff_rows.append([
                str(i),
                wc.source,
                nc.transcript or "(empty)",
                wc.transcript or "(empty)",
                f"{nc.cer * 100:.1f}% -> {wc.cer * 100:.1f}%",
            ])
    if diff_rows:
        print(
            format_table(
                ["#", "Source", "Without Context", "With Context", "CER Delta"],
                diff_rows,
                alignments=("right", "left", "left", "left", "right"),
            )
        )
    else:
        print("No transcript differences between with-context and without-context runs.")


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Independent live check for Soniox real-time Korean STT and TTS "
            "using the official async Python SDK."
        ),
    )
    parser.add_argument(
        "--stt-model",
        default=DEFAULT_STT_MODEL,
        help=f"Real-time STT model ID (default: {DEFAULT_STT_MODEL}).",
    )
    parser.add_argument(
        "--tts-model",
        default=DEFAULT_TTS_MODEL,
        help=f"Real-time TTS model ID (default: {DEFAULT_TTS_MODEL}).",
    )
    parser.add_argument(
        "--voice",
        default=None,
        help="TTS voice ID (default: auto-selected from the model's built-in voices).",
    )
    parser.add_argument(
        "--chunk-ms",
        type=int,
        default=30,
        help="STT audio chunk size in ms, recommended 20-40 (default: 30).",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=1500,
        help="Trailing silence streamed after speech in ms (default: 1500).",
    )
    parser.add_argument(
        "--max-endpoint-delay-ms",
        type=int,
        default=None,
        help="Optional STT max_endpoint_delay_ms override (500-3000).",
    )
    parser.add_argument(
        "--endpoint-latency-level",
        type=int,
        default=None,
        help="Optional STT endpoint_latency_adjustment_level override (0-3).",
    )
    parser.add_argument(
        "--phrase",
        action="append",
        dest="phrases",
        default=None,
        help="Korean phrase to test (repeatable; defaults to built-in home commands).",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=30.0,
        help="Per-request timeout in seconds (default: 30.0).",
    )
    return parser


def redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


async def run_check(args: argparse.Namespace, api_key: str) -> int:
    phrases: list[str] = args.phrases if args.phrases else list(DEFAULT_PHRASES)

    async with AsyncSonioxClient(api_key=api_key, timeout_sec=args.timeout_sec) as client:
        # 1. List models and voices.
        stt_models_resp, tts_models_resp = await asyncio.gather(
            client.stt_models.list(),
            client.tts_models.list(),
        )
        print_models_section(stt_models_resp.models, tts_models_resp.models, args.tts_model)

        voice = select_voice(tts_models_resp.models, args.tts_model, args.voice)

        # 2. Synthesise phrases with real-time TTS (16 kHz mono s16le).
        tts_results: list[TtsResult] = []
        for idx, phrase in enumerate(phrases, start=1):
            tts_res = await synthesize_phrase(
                client,
                phrase,
                model=args.tts_model,
                voice=voice,
                stream_id=f"live-check-{idx}-{uuid4().hex[:8]}",
                timeout_sec=args.timeout_sec,
            )
            tts_results.append(tts_res)
        print_tts_section(tts_results, model=args.tts_model, voice=voice)

        # 3. Stream each clip to real-time STT WITH context.
        print(
            f"\n=== 3. Real-Time STT ({args.stt_model}, lang=ko, endpoint=on, "
            f"chunk={args.chunk_ms}ms, silence={args.silence_ms}ms) ==="
        )
        print(f"Context terms: {', '.join(DEFAULT_CONTEXT.terms or [])}")

        stt_with_context: list[SttResult] = []
        for tts_res in tts_results:
            stt_res = await transcribe_clip(
                client,
                tts_res.phrase,
                tts_res.pcm,
                model=args.stt_model,
                context=DEFAULT_CONTEXT,
                chunk_ms=args.chunk_ms,
                silence_ms=args.silence_ms,
                timeout_sec=args.timeout_sec,
                max_endpoint_delay_ms=args.max_endpoint_delay_ms,
                endpoint_latency_level=args.endpoint_latency_level,
            )
            stt_with_context.append(stt_res)
        print_stt_table("With context:", stt_with_context)

        # 4. Stream the exact same clips to real-time STT WITHOUT context.
        stt_without_context: list[SttResult] = []
        for tts_res in tts_results:
            stt_res = await transcribe_clip(
                client,
                tts_res.phrase,
                tts_res.pcm,
                model=args.stt_model,
                context=None,
                chunk_ms=args.chunk_ms,
                silence_ms=args.silence_ms,
                timeout_sec=args.timeout_sec,
                max_endpoint_delay_ms=args.max_endpoint_delay_ms,
                endpoint_latency_level=args.endpoint_latency_level,
            )
            stt_without_context.append(stt_res)
        print_stt_table("Without context:", stt_without_context)

        print_context_diff(stt_with_context, stt_without_context)

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.chunk_ms <= 0:
        parser.error("--chunk-ms must be positive")
    if args.silence_ms < 0:
        parser.error("--silence-ms must be >= 0")
    if args.timeout_sec <= 0:
        parser.error("--timeout-sec must be positive")

    api_key = os.environ.get("SONIOX_API_KEY", "").strip()
    if not api_key:
        print(
            "SONIOX_API_KEY not set. Run as: SONIOX_API_KEY=... uv run scripts/live_check.py",
            file=sys.stderr,
        )
        return 1

    try:
        return asyncio.run(run_check(args, api_key))
    except (SonioxError, httpx.HTTPError, TimeoutError, OSError) as exc:
        detail = redact_secret(str(exc), api_key)
        cause = exc.__cause__
        if cause is not None and str(cause) and str(cause) not in str(exc):
            cause_detail = redact_secret(f"{type(cause).__name__}: {cause}", api_key)
            print(f"ERROR ({type(exc).__name__}): {detail} [{cause_detail}]", file=sys.stderr)
        else:
            print(f"ERROR ({type(exc).__name__}): {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

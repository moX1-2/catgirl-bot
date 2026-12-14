# -*- coding: utf-8 -*-
"""
独立子进程本地语音识别 (ASR) Worker
使用 sherpa-onnx + SenseVoiceSmall (int8) + Silero VAD 在隔离子进程中运行推理，
进程退出后 ONNX Runtime C++ 内存池立即全额归还操作系统（空闲常驻 0 MB）。
"""

import argparse
import json
import os
import re
import sys
import wave
from typing import Any, Dict, List

import numpy as np
import sherpa_onnx

_TAG_RE = re.compile(r"<\|[^|]+\|>")


def _clean_text(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", _TAG_RE.sub("", text)).strip()


def _read_wav_pcm16(wav_path: str) -> tuple[int, np.ndarray]:
    with wave.open(wav_path, "rb") as wf:
        sr = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sampwidth != 2:
        raise ValueError(f"Unsupported sample width {sampwidth}; expected 16-bit PCM WAV")

    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    return sr, audio


def _decode_chunk(recognizer: Any, sr: int, samples: np.ndarray) -> str:
    if samples.size == 0:
        return ""
    stream = recognizer.create_stream()
    stream.accept_waveform(sr, samples)
    recognizer.decode_stream(stream)
    return _clean_text(getattr(stream.result, "text", "") or "")


def _transcribe_file(args: argparse.Namespace) -> List[Dict[str, Any]]:
    sr, samples = _read_wav_pcm16(args.wav_path)
    if samples.size == 0 or sr <= 0:
        return []

    duration_sec = float(samples.size) / float(sr)
    model_path = os.path.join(args.model_dir, "model.int8.onnx")
    if not os.path.isfile(model_path):
        model_path = os.path.join(args.model_dir, "model.onnx")
    tokens_path = os.path.join(args.model_dir, "tokens.txt")

    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=model_path,
        tokens=tokens_path,
        num_threads=max(1, int(args.threads)),
        sample_rate=sr,
        use_itn=True,
        language=args.language or "auto",
        provider="cpu",
        debug=False,
    )

    # 短音频或明确请求 short 模式时直接整段解码，最快最连贯
    if args.mode == "short" or duration_sec <= 25.0 or not args.vad_path or not os.path.isfile(args.vad_path):
        txt = _decode_chunk(recognizer, sr, samples)
        return [{"start": 0.0, "end": round(duration_sec, 2), "text": txt}] if txt else []

    # 长音频采用 Silero VAD 切分语音段并记录精确起止时间
    silero_cfg = sherpa_onnx.SileroVadModelConfig(
        model=args.vad_path,
        threshold=0.45,
        min_silence_duration=0.4,
        min_speech_duration=0.25,
        window_size=512,
        max_speech_duration=20.0,
    )
    vad_cfg = sherpa_onnx.VadModelConfig(
        silero_vad=silero_cfg,
        sample_rate=sr,
        num_threads=1,
        provider="cpu",
        debug=False,
    )
    vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=60.0)

    window_size = silero_cfg.window_size
    segments: List[Dict[str, Any]] = []

    def _drain_vad() -> None:
        while not vad.empty():
            seg = vad.front
            start_sec = float(seg.start) / float(sr)
            seg_samples = np.asarray(seg.samples, dtype=np.float32)
            end_sec = start_sec + (float(seg_samples.size) / float(sr))
            vad.pop()
            txt = _decode_chunk(recognizer, sr, seg_samples)
            if txt:
                segments.append({
                    "start": round(start_sec, 2),
                    "end": round(end_sec, 2),
                    "text": txt,
                })

    offset = 0
    total = samples.size
    while offset + window_size <= total:
        vad.accept_waveform(samples[offset:offset + window_size])
        offset += window_size
        _drain_vad()

    if offset < total:
        tail = np.zeros(window_size, dtype=np.float32)
        rem = total - offset
        tail[:rem] = samples[offset:]
        vad.accept_waveform(tail)
    vad.flush()
    _drain_vad()

    # 若强背景音乐/唱歌导致 VAD 未切出有效人声段，兜底按 20s 滑窗切分解码
    if not segments:
        chunk_len = int(20 * sr)
        for idx in range(0, total, chunk_len):
            chunk = samples[idx:idx + chunk_len]
            if chunk.size < int(0.3 * sr):
                continue
            txt = _decode_chunk(recognizer, sr, chunk)
            if txt:
                s0 = float(idx) / float(sr)
                s1 = float(min(total, idx + chunk.size)) / float(sr)
                segments.append({
                    "start": round(s0, 2),
                    "end": round(s1, 2),
                    "text": txt,
                })

    return segments


def main() -> int:
    parser = argparse.ArgumentParser(description="SenseVoice local ASR worker")
    parser.add_argument("wav_path", help="Path to 16kHz mono PCM16 WAV file")
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--vad-path", default="")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--language", default="auto")
    parser.add_argument("--mode", choices=("short", "timestamped"), default="timestamped")
    args = parser.parse_args()

    try:
        segs = _transcribe_file(args)
        sys.stdout.write(json.dumps({"ok": True, "segments": segs}, ensure_ascii=False))
        return 0
    except Exception as e:
        sys.stdout.write(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

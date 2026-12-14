# -*- coding: utf-8 -*-
"""
统一语音转文字 (ASR) 服务模块
支持两种模式并统一返回带时间戳分段结果：
1. 本地轻量高准确引擎 (sherpa-onnx + SenseVoiceSmall int8 + Silero VAD，隔离子进程按需加载，空闲 0 MB)
2. 可插拔 OpenAI 兼容云端 ASR 接口 (SiliconFlow FunAudioLLM/SenseVoiceSmall、Groq whisper-large-v3-turbo 等)
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..config import (
    ASR_API_BASE,
    ASR_API_KEY,
    ASR_ENABLED,
    ASR_LOCAL_LANGUAGE,
    ASR_LOCAL_MODEL_DIR,
    ASR_LOCAL_THREADS,
    ASR_LOCAL_VAD_PATH,
    ASR_MODEL,
    ASR_PROVIDER,
    ASR_TIMEOUT,
)

ASR_CACHE_DIR = Path("/tmp/catgirl_asr_cache")
_local_asr_lock = asyncio.Lock()
_asr_http_client: Optional[httpx.AsyncClient] = None


def _get_asr_http_client(timeout: float) -> httpx.AsyncClient:
    global _asr_http_client
    if _asr_http_client is None or _asr_http_client.is_closed:
        _asr_http_client = httpx.AsyncClient(timeout=timeout, verify=False)
    return _asr_http_client


def _format_ts(seconds: float) -> str:
    sec = max(0, int(seconds))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _local_model_ready() -> bool:
    if not ASR_LOCAL_MODEL_DIR:
        return False
    d = Path(ASR_LOCAL_MODEL_DIR)
    has_model = (d / "model.int8.onnx").is_file() or (d / "model.onnx").is_file()
    return has_model and (d / "tokens.txt").is_file()


def _cloud_api_ready() -> bool:
    return bool(ASR_API_BASE and ASR_API_KEY)


def _probe_wav_duration_sync(wav_path: Path) -> float:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0:
                return float(frames) / float(rate)
    except Exception:
        pass
    return 0.0


def _convert_to_16k_mono_wav_sync(
    input_path: str,
    max_seconds: Optional[int] = None,
) -> Tuple[Optional[Path], float, Optional[str]]:
    ASR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out_wav = ASR_CACHE_DIR / f"asr_{int(time.time() * 1000)}_{os.getpid()}.wav"
    cmd = ["ffmpeg", "-y", "-i", str(input_path)]
    if max_seconds and max_seconds > 0:
        cmd.extend(["-t", str(int(max_seconds))])
    cmd.extend(["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", str(out_wav)])

    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=45)
        if res.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size < 1024:
            err_tail = res.stderr.decode("utf-8", errors="ignore")[-200:] if res.stderr else ""
            out_wav.unlink(missing_ok=True)
            return None, 0.0, f"ffmpeg 音频转码失败 (可能无音轨): {err_tail.strip()}"
        dur = _probe_wav_duration_sync(out_wav)
        if dur < 0.15:
            out_wav.unlink(missing_ok=True)
            return None, 0.0, "音频有效时长过短"
        return out_wav, dur, None
    except Exception as e:
        out_wav.unlink(missing_ok=True)
        return None, 0.0, f"音频转码异常: {e}"


async def _transcribe_local_subprocess(
    wav_path: Path,
    timestamped: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if not _local_model_ready():
        return [], f"本地 ASR 模型未就绪 ({ASR_LOCAL_MODEL_DIR})"

    mode = "timestamped" if timestamped else "short"
    cmd = [
        sys.executable,
        "-m",
        "catgirl.tools._asr_worker",
        str(wav_path),
        "--model-dir",
        ASR_LOCAL_MODEL_DIR,
        "--vad-path",
        ASR_LOCAL_VAD_PATH,
        "--threads",
        str(max(1, ASR_LOCAL_THREADS)),
        "--language",
        ASR_LOCAL_LANGUAGE or "auto",
        "--mode",
        mode,
    ]
    pkg_root = str(Path(__file__).resolve().parents[2])

    async with _local_asr_lock:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=pkg_root,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=max(60.0, float(ASR_TIMEOUT)),
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return [], f"本地 ASR 识别超时 (>{int(max(60.0, ASR_TIMEOUT))}s)"

    raw_out = (stdout_b or b"").decode("utf-8", errors="replace").strip()
    if not raw_out:
        err_msg = (stderr_b or b"").decode("utf-8", errors="replace").strip()[-240:]
        return [], f"本地 ASR 子进程无输出 (rc={proc.returncode}): {err_msg}"

    # 只解析最后一行 JSON，避免底层 C++ 库偶然输出诊断日志干扰
    last_line = raw_out.splitlines()[-1].strip()
    try:
        payload = json.loads(last_line)
    except Exception:
        return [], f"本地 ASR 输出解析失败: {last_line[:160]}"

    if not payload.get("ok"):
        return [], payload.get("error") or "本地 ASR 返回失败"
    return list(payload.get("segments") or []), None


def _compress_wav_to_mp3_sync(wav_path: Path) -> Optional[Path]:
    mp3_path = wav_path.with_suffix(".mp3")
    try:
        res = subprocess.run(
            ["ffmpeg", "-y", "-i", str(wav_path), "-ac", "1", "-ar", "16000", "-b:a", "48k", str(mp3_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if res.returncode == 0 and mp3_path.is_file() and mp3_path.stat().st_size > 512:
            return mp3_path
    except Exception:
        pass
    mp3_path.unlink(missing_ok=True)
    return None


async def _transcribe_openai_api(
    wav_path: Path,
    duration_sec: float,
    timestamped: bool,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if not _cloud_api_ready():
        return [], "未配置云端 ASR_API_BASE / ASR_API_KEY"

    upload_path = wav_path
    temp_mp3: Optional[Path] = None
    if wav_path.stat().st_size > 15 * 1024 * 1024:
        temp_mp3 = await asyncio.to_thread(_compress_wav_to_mp3_sync, wav_path)
        if temp_mp3 is not None:
            upload_path = temp_mp3

    endpoint = f"{ASR_API_BASE.rstrip('/')}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {ASR_API_KEY}"}
    client = _get_asr_http_client(max(30.0, float(ASR_TIMEOUT)))
    mime_type = "audio/mpeg" if upload_path.suffix == ".mp3" else "audio/wav"

    try:
        audio_bytes = upload_path.read_bytes()
        formats_to_try = ["verbose_json", "json"] if timestamped else ["json"]
        last_err = ""

        for fmt in formats_to_try:
            files = {"file": (upload_path.name, audio_bytes, mime_type)}
            data = {"model": ASR_MODEL or "FunAudioLLM/SenseVoiceSmall", "response_format": fmt}
            resp = await client.post(
                endpoint,
                headers=headers,
                data=data,
                files=files,
                timeout=max(30.0, float(ASR_TIMEOUT)),
            )
            if resp.status_code == 200:
                res_json = resp.json()
                raw_segs = res_json.get("segments")
                if isinstance(raw_segs, list) and raw_segs:
                    out_segs = []
                    for s in raw_segs:
                        txt = str(s.get("text", "")).strip()
                        if txt:
                            out_segs.append({
                                "start": round(float(s.get("start", 0.0)), 2),
                                "end": round(float(s.get("end", 0.0)), 2),
                                "text": txt,
                            })
                    if out_segs:
                        return out_segs, None
                txt = str(res_json.get("text", "")).strip()
                if txt:
                    return [{"start": 0.0, "end": round(duration_sec, 2), "text": txt}], None
                return [], None

            last_err = f"云端 ASR HTTP {resp.status_code}: {resp.text[:160]}"
            if resp.status_code == 400 and fmt == "verbose_json":
                continue
            break

        return [], last_err or "云端 ASR 请求失败"
    except Exception as e:
        return [], f"云端 ASR 请求异常: {e}"
    finally:
        if temp_mp3 is not None:
            temp_mp3.unlink(missing_ok=True)


async def transcribe_audio_segments(
    audio_path: str,
    max_seconds: Optional[int] = None,
    timestamped: bool = True,
) -> Tuple[List[Dict[str, Any]], str, Optional[str]]:
    """
    识别本地音/视频文件中的语音内容。
    返回: (segments, engine_label, error_msg)
    """
    if not ASR_ENABLED or ASR_PROVIDER == "off":
        return [], "", "ASR 功能已关闭"

    if not audio_path or not os.path.exists(audio_path):
        return [], "", "音频文件不存在"

    wav_path, dur_sec, conv_err = await asyncio.to_thread(
        _convert_to_16k_mono_wav_sync, audio_path, max_seconds
    )
    if conv_err or wav_path is None:
        return [], "", conv_err or "音频预处理失败"

    try:
        provider = ASR_PROVIDER
        if provider == "openai":
            order = ["openai"]
        elif provider == "local":
            order = ["local"]
        else:
            # auto: 本地零配额引擎优先（低延迟、免外部额度）；若未部署再试云端
            order = []
            if _local_model_ready():
                order.append("local")
            if _cloud_api_ready():
                order.append("openai")
            if not order:
                return [], "", "未检测到可用的本地 SenseVoice 模型或云端 ASR 配置"

        errors: List[str] = []
        for eng in order:
            if eng == "local":
                segs, err = await _transcribe_local_subprocess(wav_path, timestamped=timestamped)
                if err is None:
                    return segs, "SenseVoice 本地ASR", None
                errors.append(err)
            elif eng == "openai":
                segs, err = await _transcribe_openai_api(wav_path, dur_sec, timestamped=timestamped)
                if err is None:
                    return segs, f"云端ASR ({ASR_MODEL})", None
                errors.append(err)

        return [], "", " | ".join(errors) if errors else "ASR 识别失败"
    finally:
        wav_path.unlink(missing_ok=True)


async def transcribe_audio_text(
    audio_path: str,
    max_seconds: Optional[int] = 120,
) -> Tuple[Optional[str], Optional[str]]:
    """便捷接口：适用于 QQ 语音消息，返回拼接后的纯文本与错误信息。"""
    segs, _, err = await transcribe_audio_segments(
        audio_path,
        max_seconds=max_seconds,
        timestamped=False,
    )
    if err:
        return None, err
    joined = " ".join(str(s.get("text", "")).strip() for s in segs if s.get("text")).strip()
    joined = re.sub(r"\s+", " ", joined).strip()
    return (joined or None), None


def format_segments_for_prompt(
    segments: List[Dict[str, Any]],
    max_chars: int = 6000,
) -> str:
    """
    将相邻短句按时间窗（约 8 秒 / 每行不超过 120 字）紧凑合并，生成清爽的 `[MM:SS] 台词` 文本。
    """
    if not segments:
        return ""

    merged_lines: List[str] = []
    cur_start: Optional[float] = None
    cur_end: float = 0.0
    cur_buf: List[str] = []
    cur_len = 0

    for seg in segments:
        txt = str(seg.get("text", "")).strip()
        if not txt:
            continue
        s0 = float(seg.get("start", 0.0))
        s1 = float(seg.get("end", s0))

        if cur_start is None:
            cur_start = s0
            cur_end = s1
            cur_buf = [txt]
            cur_len = len(txt)
            continue

        # 相邻停顿 < 4s、同段累计时间 <= 12s、且总长度 <= 120 字时合并成一行
        if (s0 - cur_end) <= 4.0 and (s1 - cur_start) <= 12.0 and (cur_len + len(txt) + 1) <= 120:
            cur_buf.append(txt)
            cur_end = max(cur_end, s1)
            cur_len += len(txt) + 1
        else:
            merged_lines.append(f"[{_format_ts(cur_start)}] {' '.join(cur_buf)}")
            cur_start = s0
            cur_end = s1
            cur_buf = [txt]
            cur_len = len(txt)

    if cur_start is not None and cur_buf:
        merged_lines.append(f"[{_format_ts(cur_start)}] {' '.join(cur_buf)}")

    out = "\n".join(merged_lines)
    if len(out) > max_chars:
        out = out[:max_chars].rsplit("\n", 1)[0] + "\n...[后续台词因长度限制已省略]"
    return out

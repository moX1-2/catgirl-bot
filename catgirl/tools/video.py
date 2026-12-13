# -*- coding: utf-8 -*-
"""
B站视频多模态视觉深度解析模块
支持双协议模式：
- OpenAI 协议: 下载轻量视频流 (360P)，ffmpeg 均匀抽取关键帧 + 抓取高能弹幕与元信息，提交给多模态大模型分析。
- Google 原生协议: ffmpeg 1fps/360p 瘦身后直传原生视频流。
解析完毕后自动清理所有本地临时视频切片与关键帧目录。
"""

import io
import os
import re
import time
import shutil
import base64
import asyncio
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List
import requests
from PIL import Image, ImageDraw, ImageFont

from ..config import (
    API_KEY,
    BASE_URL,
    MODEL_NAME,
    LLM_PROTOCOL,
    BILIBILI_VIDEO_MAX_FRAMES,
    BILIBILI_VIDEO_MODEL,
    BILIBILI_VIDEO_TIMEOUT,
)
from ..agent.endpoint import build_google_endpoint
from ..agent.client import get_llm_client
from .image import fetch_image_as_base64

CACHE_DIR = Path("/tmp/catgirl_video_cache")
_video_lock = asyncio.Lock()


def _ensure_cache_dir() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR


def _format_ts(seconds: float) -> str:
    sec = max(0, int(seconds))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def extract_bvid_from_url(text: str) -> Optional[str]:
    """从文本中提取 BV号 或 处理 b23.tv 短链"""
    if not text:
        return None
    raw = text.strip()

    m_bv = re.search(r"(BV[0-9a-zA-Z]{10})", raw)
    if m_bv:
        return m_bv.group(1)

    m_short = re.search(r"https?://(?:b23.tv|bili2233.cn)/([a-zA-Z0-9]+)", raw)
    if m_short:
        short_url = m_short.group(0)
        try:
            r = requests.head(short_url, allow_redirects=True, timeout=5)
            m_target = re.search(r"(BV[0-9a-zA-Z]{10})", r.url)
            if m_target:
                return m_target.group(1)
        except Exception as e:
            print(f"[-] 解析 b23 短链重定向失败: {e}")

    m_av = re.search(r"av(\d+)", raw, re.I)
    if m_av:
        aid = m_av.group(1)
        try:
            view_url = os.getenv("BILIBILI_VIEW_URL", "https://api.bilibili.com/x/web-interface/view")
            r_av = requests.get(f"{view_url}?aid={aid}", timeout=5).json()
            if r_av.get("code") == 0 and r_av.get("data", {}).get("bvid"):
                return r_av["data"]["bvid"]
        except Exception:
            pass

    return None


def _get_bilibili_cookies_and_headers() -> Tuple[Dict[str, str], Dict[str, str]]:
    """获取公开游客指纹 Cookie 与标准防盗链请求头"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com",
    }
    cookies = {}
    spi_url = os.getenv("BILIBILI_SPI_URL", "https://api.bilibili.com/x/frontend/finger/spi")
    try:
        r = requests.get(spi_url, headers=headers, timeout=5).json()
        b_3 = r.get("data", {}).get("b_3", "")
        b_4 = r.get("data", {}).get("b_4", "")
        if b_3:
            cookies["buvid3"] = f"{b_3}infoc"
        if b_4:
            cookies["buvid4"] = b_4
    except Exception as e:
        print(f"[-] 获取 B站 指纹失败: {e}")

    return headers, cookies


def _fetch_bilibili_danmaku(cid: Any, headers: Dict[str, str], max_items: int = 40) -> str:
    """抓取并均匀采样视频弹幕，辅助识别梗点与剧情高能"""
    if not cid:
        return ""
    try:
        r = requests.get(f"https://comment.bilibili.com/{cid}.xml", headers=headers, timeout=8)
        if r.status_code != 200 or not r.content:
            return ""
        root = ET.fromstring(r.content)
        entries: List[Tuple[float, str]] = []
        for d in root.findall("d"):
            txt = (d.text or "").strip()
            if not txt:
                continue
            p_attr = d.attrib.get("p", "")
            try:
                t_sec = float(p_attr.split(",", 1)[0])
            except Exception:
                t_sec = 0.0
            entries.append((t_sec, txt.replace("\n", " ")[:60]))

        if not entries:
            return ""
        entries.sort(key=lambda x: x[0])
        if len(entries) > max_items:
            step = len(entries) / max_items
            sampled = [entries[int(i * step)] for i in range(max_items)]
        else:
            sampled = entries
        return "\n".join(f"[{_format_ts(t)}] {txt}" for t, txt in sampled)
    except Exception as e:
        print(f"[-] 抓取弹幕失败(可忽略): {e}")
        return ""


def _fetch_video_info_and_stream(bvid: str) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """获取视频元数据、弹幕摘要并提取低清晰度 (360P) 视频流下载直链"""
    headers, cookies = _get_bilibili_cookies_and_headers()
    view_url = os.getenv("BILIBILI_VIEW_URL", "https://api.bilibili.com/x/web-interface/view")

    try:
        r_v = requests.get(f"{view_url}?bvid={bvid}", headers=headers, cookies=cookies, timeout=8).json()
        if r_v.get("code") != 0:
            return None, None, f"视频不存在或受访问限制: {r_v.get('message')}"

        v_data = r_v.get("data", {})
        cid = v_data.get("cid")
        meta = {
            "bvid": bvid,
            "cid": cid,
            "title": v_data.get("title", ""),
            "owner": v_data.get("owner", {}).get("name", ""),
            "duration": v_data.get("duration", 0),
            "desc": (v_data.get("desc", "") or "")[:500],
            "pic": v_data.get("pic", ""),
            "danmaku": _fetch_bilibili_danmaku(cid, headers),
        }

        play_api = os.getenv("BILIBILI_PLAYURL", "https://api.bilibili.com/x/player/playurl")
        pu_url = f"{play_api}?bvid={bvid}&cid={cid}&qn=16&type=mp4&platform=html5"
        r_p = requests.get(pu_url, headers=headers, cookies=cookies, timeout=8).json()
        if r_p.get("code") != 0:
            return None, meta, f"获取视频流地址失败: {r_p.get('message')}"

        durls = r_p.get("data", {}).get("durl", [])
        if not durls:
            return None, meta, "该视频未返回可用的流媒体直链 (可能为大会员专享或互动视频)"

        return durls[0].get("url"), meta, None

    except Exception as e:
        return None, None, f"请求 B站 接口异常: {e}"


def _download_raw_stream(stream_url: str, raw_path: Path, duration: int) -> Tuple[int, Optional[str]]:
    """流式下载 360P 视频流，限制体积上限 25MB 防止撑爆 2G 服务器"""
    headers, _ = _get_bilibili_cookies_and_headers()
    try:
        print(f"[*] 正在流式下载 B站视频流 (时长: {duration}秒)...")
        resp = requests.get(stream_url, headers=headers, stream=True, timeout=20)
        if resp.status_code >= 400:
            resp.close()
            return 0, f"视频流 HTTP {resp.status_code}"
        total_downloaded = 0
        max_bytes = 25 * 1024 * 1024

        with open(raw_path, "wb") as f_raw:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    break
                f_raw.write(chunk)
                total_downloaded += len(chunk)
                if total_downloaded >= max_bytes:
                    print(f"[*] 已达到防爆上限 {max_bytes // (1024 * 1024)}MB，提前截断")
                    break
        resp.close()
        if total_downloaded < 5000:
            return total_downloaded, "下载的视频流过小或无效"
        return total_downloaded, None
    except Exception as e:
        return 0, f"视频流下载失败: {e}"


def _probe_duration_sec(video_path: Path, fallback_duration: int) -> float:
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            val = float(proc.stdout.strip())
            if val > 0:
                return val
    except Exception:
        pass
    return float(max(1, fallback_duration or 10))


def _compose_storyboard_grids(
    frame_items: List[Tuple[str, Path]],
    cols: int = 3,
    rows: int = 3,
    tile_w: int = 320,
) -> List[Tuple[str, str]]:
    """将多张抽帧按时间顺序拼接成 3x3 紧凑分镜拼图，每格左上角印制 [MM:SS] 时间戳"""
    if not frame_items:
        return []

    gutter = 6
    per_sheet = max(1, cols * rows)
    sheets: List[Tuple[str, str]] = []
    font = ImageFont.load_default()

    for start in range(0, len(frame_items), per_sheet):
        chunk = frame_items[start:start + per_sheet]
        tiles: List[Tuple[str, Image.Image]] = []
        max_tile_h = 200
        for ts_label, fp in chunk:
            with Image.open(fp) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                tile_h = max(1, int(round(h * (tile_w / max(1, w)))))
                resized = rgb.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
                max_tile_h = max(max_tile_h, tile_h)
                tiles.append((ts_label, resized))

        actual_rows = max(1, (len(tiles) + cols - 1) // cols)
        actual_cols = min(cols, len(tiles)) if actual_rows == 1 else cols
        canvas_w = actual_cols * tile_w + (actual_cols + 1) * gutter
        canvas_h = actual_rows * max_tile_h + (actual_rows + 1) * gutter
        canvas = Image.new("RGB", (canvas_w, canvas_h), (20, 22, 28))
        draw = ImageDraw.Draw(canvas)

        for idx, (ts_label, tile_im) in enumerate(tiles):
            r = idx // cols
            c = idx % cols
            x = gutter + c * (tile_w + gutter)
            y = gutter + r * (max_tile_h + gutter)
            canvas.paste(tile_im, (x, y))
            badge_text = f" {ts_label} "
            bbox = draw.textbbox((0, 0), badge_text, font=font)
            bw = (bbox[2] - bbox[0]) + 8
            bh = (bbox[3] - bbox[1]) + 6
            draw.rectangle([x + 4, y + 4, x + 4 + bw, y + 4 + bh], fill=(0, 0, 0))
            draw.text((x + 8, y + 7), badge_text, fill=(255, 230, 120), font=font)

        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=80, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        sheet_idx = (start // per_sheet) + 1
        label = f"分镜拼图 {sheet_idx}（{chunk[0][0]} ~ {chunk[-1][0]}，从左到右、从上到下共 {len(chunk)} 帧）"
        sheets.append((label, f"data:image/jpeg;base64,{b64}"))

    return sheets


def _download_and_extract_keyframes(
    stream_url: str,
    bvid: str,
    duration: int,
    max_frames: int,
) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    """下载轻量视频，均匀抽帧并合成为紧凑分镜拼图 (大幅降低多模态延迟)"""
    cache_dir = _ensure_cache_dir()
    stamp = int(time.time() * 1000)
    raw_path = cache_dir / f"{bvid}_{stamp}_raw.mp4"
    frames_dir = cache_dir / f"{bvid}_{stamp}_frames"

    try:
        total_bytes, dl_err = _download_raw_stream(stream_url, raw_path, duration)
        if dl_err:
            return [], dl_err

        clip_sec = _probe_duration_sec(raw_path, duration)
        target_frames = max(4, min(max_frames, int(clip_sec) if clip_sec >= 4 else 4))
        fps_val = target_frames / max(1.0, clip_sec)
        fps_expr = f"fps={fps_val:.5f}"

        frames_dir.mkdir(parents=True, exist_ok=True)
        print(f"[*] 正在抽取关键帧 (片段 {clip_sec:.1f}s, 目标 {target_frames} 帧, 原体积 {total_bytes} bytes)...")
        cmd = [
            "ffmpeg", "-y", "-i", str(raw_path),
            "-vf", f"scale=480:-2,{fps_expr}",
            "-frames:v", str(max_frames),
            "-q:v", "6",
            str(frames_dir / "frame_%03d.jpg"),
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
        frame_files = sorted(frames_dir.glob("frame_*.jpg"))
        if res.returncode != 0 or not frame_files:
            return [], "ffmpeg 关键帧抽取失败"

        n = len(frame_files)
        frame_items: List[Tuple[str, Path]] = []
        for idx, fp in enumerate(frame_files):
            ts_sec = (idx / max(1, n - 1)) * clip_sec if n > 1 else 0.0
            frame_items.append((_format_ts(ts_sec), fp))

        sheets = _compose_storyboard_grids(frame_items)
        print(f"[+] 分镜拼图合成就绪: {len(frame_items)} 帧 -> {len(sheets)} 张拼图")
        return sheets, None
    except Exception as e:
        return [], f"抽帧处理异常: {e}"
    finally:
        raw_path.unlink(missing_ok=True)
        if frames_dir.exists():
            shutil.rmtree(frames_dir, ignore_errors=True)


def _download_and_slim_video(stream_url: str, bvid: str, duration: int) -> Tuple[Optional[str], Optional[str]]:
    """流式下载并使用 ffmpeg 1fps 极限瘦身 (Google 原生视频协议专用)"""
    cache_dir = _ensure_cache_dir()
    raw_path = cache_dir / f"{bvid}_raw.mp4"
    slim_path = cache_dir / f"{bvid}_slim.mp4"

    try:
        total_downloaded, dl_err = _download_raw_stream(stream_url, raw_path, duration)
        if dl_err:
            return None, dl_err

        print("[*] 正在执行 ffmpeg 极速瘦身抽帧 (1fps, 360p, crf=32)...")
        cmd = [
            "ffmpeg", "-y", "-i", str(raw_path),
            "-vf", "scale=480:-2,fps=1",
            "-c:v", "libx264", "-crf", "32", "-preset", "veryfast", "-an",
            str(slim_path),
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
        if res.returncode == 0 and slim_path.exists() and slim_path.stat().st_size > 5000:
            print(f"[+] 视频瘦身就绪: {slim_path.stat().st_size} bytes (原视频: {total_downloaded} bytes)")
            return str(slim_path), None
        return None, "ffmpeg 视频抽帧压缩处理失败"
    except Exception as e:
        return None, f"视频下载或压制失败: {e}"
    finally:
        raw_path.unlink(missing_ok=True)


def _build_video_analysis_prompt(meta: Dict[str, Any], focus_prompt: Optional[str], degraded_reason: Optional[str] = None) -> str:
    dur_str = _format_ts(meta.get("duration", 0))
    lines = [
        f"你现在是元气、聪颖且观察敏锐的猫娘「阿橘」，请解析这段 B站视频：",
        f"· 标题：《{meta['title']}》",
        f"· UP主：{meta['owner']} | 总时长：{dur_str}",
    ]
    if meta.get("desc"):
        lines.append(f"· 简介：{meta['desc']}")
    if meta.get("danmaku"):
        lines.append(f"\n【采样弹幕（含出现时间点）】:\n{meta['danmaku']}")
    if degraded_reason:
        lines.append(f"\n（注：视频流受限未能直取正片画面：{degraded_reason}，请基于元信息、封面与弹幕客观解析并向群友坦诚说明，不要编造没看到的画面。）")
    else:
        lines.append(
            "\n请结合抽帧画面、画面文字、弹幕与剧情走向，输出清爽的纯文本解析（严禁使用 **加粗** 或 ## 井号等 Markdown 语法）：\n"
            "1. 【全片时间轴与关键分镜】（按 00:00 分秒标注各段场景、动作与文字）；\n"
            "2. 【核心亮点与弹幕名梗】（指出画面细节、弹幕高能或反转）；\n"
            "3. 【阿橘深度观后感】（以自然活泼的猫猫口吻点评）。"
        )
    if focus_prompt:
        lines.append(f"\n【用户特别叮嘱的分析重点】: {focus_prompt}")
    return "\n".join(lines)


async def _analyze_via_openai_vision(
    stream_url: Optional[str],
    meta: Dict[str, Any],
    focus_prompt: Optional[str],
    stream_err: Optional[str],
) -> str:
    frames: List[Tuple[str, str]] = []
    degraded_reason = stream_err

    if stream_url:
        frames, kf_err = await asyncio.to_thread(
            _download_and_extract_keyframes,
            stream_url,
            meta["bvid"],
            int(meta.get("duration") or 0),
            max(4, BILIBILI_VIDEO_MAX_FRAMES),
        )
        if kf_err and not frames:
            degraded_reason = kf_err

    cover_b64 = None
    if not frames and meta.get("pic"):
        cover_b64 = await fetch_image_as_base64(meta["pic"])

    prompt_text = _build_video_analysis_prompt(meta, focus_prompt, degraded_reason=degraded_reason if not frames else None)
    content_parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]

    if frames:
        for ts_label, data_url in frames:
            content_parts.append({"type": "text", "text": f"[{ts_label}]"})
            content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
    elif cover_b64:
        content_parts.append({"type": "text", "text": "[视频封面图]"})
        content_parts.append({"type": "image_url", "image_url": {"url": cover_b64}})

    client = get_llm_client()
    target_model = BILIBILI_VIDEO_MODEL or MODEL_NAME
    resp = await client.chat.completions.create(
        model=target_model,
        messages=[{"role": "user", "content": content_parts}],
        max_tokens=1200,
        temperature=0.8,
        reasoning_effort="low",
        timeout=BILIBILI_VIDEO_TIMEOUT,
    )
    output_text = (resp.choices[0].message.content or "").strip()
    if not output_text:
        return "大模型已审阅完毕，但未生成解析文本喵。"

    header_info = f"🎬 【小橘深度视频视评】: 《{meta['title']}》 (UP主: {meta['owner']})\n------------------------------------\n"
    return header_info + output_text


async def analyze_bilibili_video(url: str, focus_prompt: Optional[str] = None) -> str:
    """B站视频视觉深度解析主函数 (自动适配 OpenAI 关键帧+弹幕 与 Google 原生视频协议)"""
    bvid = await asyncio.to_thread(extract_bvid_from_url, url)
    if not bvid:
        return "未能从你提供的链接中识别到有效的 B站 BV号 或短链喵，请检查链接是否正确~"

    async with _video_lock:
        print(f"[*] 开始解析 B站视频: {bvid}")
        stream_url, meta, err = await asyncio.to_thread(_fetch_video_info_and_stream, bvid)
        if not meta:
            return f"喵呜~ 解析 B站视频失败: {err}"

        if LLM_PROTOCOL != "google":
            try:
                return await _analyze_via_openai_vision(stream_url, meta, focus_prompt, err)
            except Exception as e:
                return f"多模态视频解析链路异常: {e}"

        # Google 原生视频直传路径
        if not stream_url or err:
            return f"喵呜~ 解析 B站视频失败: {err}"

        duration = meta.get("duration", 0)
        slim_path, err_dl = await asyncio.to_thread(_download_and_slim_video, stream_url, bvid, duration)
        if not slim_path or err_dl:
            return f"喵呜~ 视频流抓取或压缩失败: {err_dl}"

        try:
            with open(slim_path, "rb") as f_slim:
                b64_video = base64.b64encode(f_slim.read()).decode("utf-8")

            api_endpoint, api_headers = build_google_endpoint(BASE_URL, API_KEY, MODEL_NAME)
            prompt_text = _build_video_analysis_prompt(meta, focus_prompt)
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt_text},
                            {"inline_data": {"mime_type": "video/mp4", "data": b64_video}},
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.8, "maxOutputTokens": 2048},
            }

            print(f"[*] 正在将瘦身后的视频 ({len(b64_video)} Base64字符) 提交给 {MODEL_NAME} 深度审阅...")
            r_gen = await asyncio.to_thread(
                requests.post,
                api_endpoint,
                json=payload,
                headers=api_headers,
                timeout=max(80, int(BILIBILI_VIDEO_TIMEOUT)),
            )
            if r_gen.status_code != 200:
                return f"视频视觉解析未成功 (状态码 {r_gen.status_code}): {r_gen.text[:200]}"

            res_data = r_gen.json()
            parts = res_data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            output_text = "".join(p.get("text", "") for p in parts if not p.get("thought") and p.get("text"))
            if not output_text:
                return "大模型已观看完毕，但未生成解析文本喵。"

            header_info = f"🎬 【小橘深度视频视评】: 《{meta['title']}》 (UP主: {meta['owner']})\n------------------------------------\n"
            return header_info + output_text
        except Exception as e:
            return f"多模态视频解析链路异常: {e}"
        finally:
            if slim_path and Path(slim_path).exists():
                Path(slim_path).unlink(missing_ok=True)

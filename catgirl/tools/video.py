# -*- coding: utf-8 -*-
"""
B站视频多模态深度解析模块 (字幕/ASR 语音识别 + 切镜/弹幕高能高清关键帧 + 弹幕融合)
支持双协议模式：
- OpenAI 协议:
  1. 优先拉取 B站官方/AI 字幕 (WBI 接口，支持可选 BILIBILI_SESSDATA)；
  2. 下载 360P 视频流 -> 无字幕时通过本地/云端 ASR 提取带时间轴的完整口播台词；
  3. 结合 ffmpeg 场景切换检测 + 弹幕密度波峰抽取 640px 高清关键帧；
  4. 将台词、高能弹幕与高清关键帧融合提交给多模态大模型做深度解析。
- Google 原生协议: ffmpeg 1fps/360p 瘦身后直传原生视频流。
解析完毕后自动清理所有本地临时视频切片与关键帧目录。
"""

import asyncio
import base64
import difflib
import hashlib
import html
import io
import os
import re
import shutil
import statistics
import subprocess
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

from ..agent.client import get_llm_client
from ..agent.endpoint import build_google_endpoint
from ..config import (
    API_KEY,
    ASR_ENABLED,
    ASR_MAX_VIDEO_SECONDS,
    BASE_URL,
    BILIBILI_SESSDATA,
    BILIBILI_VIDEO_MAX_FRAMES,
    BILIBILI_VIDEO_MODEL,
    BILIBILI_VIDEO_TIMEOUT,
    LLM_PROTOCOL,
    MODEL_NAME,
)
from .asr import format_segments_for_prompt, transcribe_audio_segments
from .image import fetch_image_as_base64

CACHE_DIR = Path("/tmp/catgirl_video_cache")
_video_lock = asyncio.Lock()

_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]
_wbi_cache: Tuple[str, float] = ("", 0.0)


def _ensure_cache_dir() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR


def _format_ts(seconds: float) -> str:
    sec = max(0, int(seconds))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _load_badge_font(size: int = 16) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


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
    """获取公开游客指纹 Cookie (可选附加 SESSDATA) 与标准防盗链请求头"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com",
    }
    cookies: Dict[str, str] = {}
    if BILIBILI_SESSDATA:
        cookies["SESSDATA"] = BILIBILI_SESSDATA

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


def _get_wbi_mixin_key(headers: Dict[str, str], cookies: Dict[str, str]) -> str:
    global _wbi_cache
    cached_key, cached_ts = _wbi_cache
    if cached_key and (time.time() - cached_ts) < 3600:
        return cached_key

    try:
        r = requests.get(
            "https://api.bilibili.com/x/web-interface/nav",
            headers=headers,
            cookies=cookies,
            timeout=6,
        ).json()
        wbi_img = r.get("data", {}).get("wbi_img", {})
        img_url = wbi_img.get("img_url", "")
        sub_url = wbi_img.get("sub_url", "")
        if img_url and sub_url:
            img_key = img_url.rsplit("/", 1)[-1].split(".", 1)[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".", 1)[0]
            raw_key = img_key + sub_key
            mixin = "".join(raw_key[i] for i in _MIXIN_KEY_ENC_TAB if i < len(raw_key))[:32]
            if len(mixin) == 32:
                _wbi_cache = (mixin, time.time())
                return mixin
    except Exception as e:
        print(f"[-] 获取 B站 WBI 密钥失败(可忽略): {e}")
    return ""


def _sign_wbi_params(params: Dict[str, Any], mixin_key: str) -> Dict[str, Any]:
    if not mixin_key:
        return dict(params)
    signed = dict(params)
    signed["wts"] = round(time.time())
    signed = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in sorted(signed.items())
    }
    query = urllib.parse.urlencode(signed)
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def _build_wbi_url(base_url: str, params: Dict[str, Any], mixin_key: str) -> str:
    """构造严格遵循 RFC3986 (%20 空格编码) 的 WBI 签名请求 URL"""
    cleaned = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in params.items()
    }
    if not mixin_key:
        return f"{base_url}?{urllib.parse.urlencode(sorted(cleaned.items()), quote_via=urllib.parse.quote)}"
    cleaned["wts"] = str(int(time.time()))
    query = urllib.parse.urlencode(sorted(cleaned.items()), quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return f"{base_url}?{query}&w_rid={w_rid}"


def _norm_match_str(s: str) -> str:
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", "", s)).lower()
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)


def _score_bilibili_candidate(query_title: str, query_uploader: str, cand_title: str, cand_author: str) -> Tuple[float, float, float]:
    """返回 (综合分, 标题相似度, UP主匹配度)"""
    qt = _norm_match_str(query_title)
    ct = _norm_match_str(cand_title)
    if not qt or not ct:
        title_sim = 0.0
    else:
        title_sim = difflib.SequenceMatcher(None, qt, ct).ratio()
        if qt == ct:
            title_sim = 1.0
        elif (len(qt) >= 10 and qt in ct) or (len(ct) >= 10 and ct in qt):
            title_sim = max(title_sim, 0.86)
        elif (len(qt) >= 6 and qt in ct) or (len(ct) >= 6 and ct in qt):
            title_sim = max(title_sim, 0.68)

    qu = _norm_match_str(query_uploader)
    cu = _norm_match_str(cand_author)
    if qu and cu:
        if qu == cu:
            up_sim = 1.0
        elif (len(qu) >= 2 and qu in cu) or (len(cu) >= 2 and cu in qu):
            up_sim = 0.88
        else:
            up_sim = difflib.SequenceMatcher(None, qu, cu).ratio()
        total = title_sim * 0.65 + up_sim * 0.35
    else:
        up_sim = 0.0
        total = title_sim
    return total, title_sim, up_sim


def search_bilibili_videos_by_title(
    title: str,
    uploader: str = "",
    limit: int = 5,
) -> Tuple[Optional[str], List[Dict[str, Any]], Optional[str]]:
    """
    通过 B站 WBI 综合搜索 (search/all/v2) 按标题与 UP主名检索视频。
    返回: (高置信度锁定的 bvid 或 None, 排序后的候选列表, 错误信息或 None)
    """
    clean_title = (title or "").strip()
    clean_up = (uploader or "").strip()
    if not clean_title and not clean_up:
        return None, [], "未提供视频标题或 UP主信息"

    headers, cookies = _get_bilibili_cookies_and_headers()
    headers["Referer"] = "https://search.bilibili.com/"
    mixin_key = _get_wbi_mixin_key(headers, cookies)

    # 构造渐进式检索词：优先标题主段，兼顾超长分段标题
    queries: List[str] = []
    if clean_title:
        first_seg = re.split(r"[|｜丨/\n]", clean_title)[0].strip()
        if len(clean_title) <= 36:
            queries.append(clean_title)
        elif first_seg and len(first_seg) >= 6:
            queries.append(first_seg[:36])
            queries.append(clean_title[:40])
        else:
            queries.append(clean_title[:36])
        if clean_up:
            short_t = (first_seg if len(first_seg) >= 4 else clean_title)[:20]
            q_combo = f"{short_t} {clean_up}".strip()
            if q_combo not in queries:
                queries.append(q_combo)
    elif clean_up:
        queries.append(clean_up)

    seen_bvids = set()
    raw_items: List[Dict[str, Any]] = []
    last_err: Optional[str] = None

    for kw in queries[:2]:
        try:
            url = _build_wbi_url(
                "https://api.bilibili.com/x/web-interface/wbi/search/all/v2",
                {"keyword": kw},
                mixin_key,
            )
            r = requests.get(url, headers=headers, cookies=cookies, timeout=8)
            if r.status_code != 200:
                last_err = f"搜索 HTTP {r.status_code}"
                continue
            payload = r.json()
            if payload.get("code") != 0:
                last_err = payload.get("message") or f"code={payload.get('code')}"
                continue
            blocks = (payload.get("data") or {}).get("result") or []
            for block in blocks:
                if not isinstance(block, dict) or block.get("result_type") != "video":
                    continue
                for it in (block.get("data") or []):
                    bvid = str(it.get("bvid") or "").strip()
                    if not bvid or bvid in seen_bvids:
                        continue
                    seen_bvids.add(bvid)
                    c_title = html.unescape(re.sub(r"<[^>]+>", "", str(it.get("title") or ""))).strip()
                    c_author = str(it.get("author") or "").strip()
                    c_dur = str(it.get("duration") or "").strip()
                    c_play = it.get("play", 0)
                    score, t_sim, u_sim = _score_bilibili_candidate(clean_title, clean_up, c_title, c_author)
                    raw_items.append({
                        "bvid": bvid,
                        "title": c_title,
                        "author": c_author,
                        "duration": c_dur,
                        "play": c_play,
                        "score": score,
                        "title_sim": t_sim,
                        "up_sim": u_sim,
                    })
            # 如果第一轮搜索就已经找到高置信度命中，无需再发第二次请求
            if any(
                (clean_up and x["up_sim"] >= 0.75 and x["title_sim"] >= 0.45)
                or (not clean_up and x["title_sim"] >= 0.85)
                for x in raw_items
            ):
                break
        except Exception as e:
            last_err = str(e)

    if not raw_items:
        return None, [], last_err or "未在 B站 检索到匹配视频"

    raw_items.sort(key=lambda x: x["score"], reverse=True)
    top = raw_items[0]
    second_score = raw_items[1]["score"] if len(raw_items) > 1 else 0.0

    confident = False
    if clean_up:
        if (top["up_sim"] >= 0.75 and top["title_sim"] >= 0.45) or (top["title_sim"] >= 0.85 and top["up_sim"] >= 0.4):
            confident = True
    else:
        if top["title_sim"] >= 0.90 or (top["title_sim"] >= 0.78 and (top["score"] - second_score) >= 0.10):
            confident = True

    return (top["bvid"] if confident else None), raw_items[:limit], None


def _fetch_bilibili_subtitles(
    bvid: str,
    cid: Any,
    headers: Dict[str, str],
    cookies: Dict[str, str],
) -> Tuple[str, str]:
    """
    尝试拉取 B站官方/AI 字幕。
    返回: (formatted_transcript, source_label)；无字幕时均为空字符串。
    """
    if not cid:
        return "", ""
    try:
        mixin_key = _get_wbi_mixin_key(headers, cookies)
        params = _sign_wbi_params({"bvid": bvid, "cid": cid}, mixin_key)
        r = requests.get(
            "https://api.bilibili.com/x/player/wbi/v2",
            params=params,
            headers=headers,
            cookies=cookies,
            timeout=8,
        ).json()
        if r.get("code") != 0:
            return "", ""

        subtitles = r.get("data", {}).get("subtitle", {}).get("subtitles", []) or []
        if not subtitles:
            return "", ""

        # 优先级: 中文普通字幕 -> 中文简体 -> 中文AI字幕 -> 含 zh 的字幕 -> 第一条
        priority_lans = ("zh-CN", "zh-Hans", "ai-zh", "zh-HK", "zh-TW")
        chosen = None
        for lan in priority_lans:
            for item in subtitles:
                if item.get("lan") == lan and item.get("subtitle_url"):
                    chosen = item
                    break
            if chosen:
                break
        if not chosen:
            for item in subtitles:
                if "zh" in str(item.get("lan", "")).lower() and item.get("subtitle_url"):
                    chosen = item
                    break
        if not chosen:
            chosen = subtitles[0]

        sub_url = str(chosen.get("subtitle_url") or "").strip()
        if not sub_url:
            return "", ""
        if sub_url.startswith("//"):
            sub_url = "https:" + sub_url

        sr = requests.get(sub_url, headers=headers, timeout=8).json()
        body = sr.get("body") or []
        if not body:
            return "", ""

        segs = []
        for entry in body:
            txt = str(entry.get("content", "")).strip()
            if not txt:
                continue
            segs.append({
                "start": float(entry.get("from", 0.0)),
                "end": float(entry.get("to", 0.0)),
                "text": txt,
            })
        if not segs:
            return "", ""

        lan_doc = chosen.get("lan_doc") or chosen.get("lan") or "B站字幕"
        label = f"B站字幕 ({lan_doc})"
        return format_segments_for_prompt(segs, max_chars=5500), label
    except Exception as e:
        print(f"[-] 拉取 B站 字幕失败(可忽略): {e}")
        return "", ""


def _fetch_bilibili_danmaku_structured(
    cid: Any,
    duration: int,
    headers: Dict[str, str],
    max_items: int = 45,
) -> Tuple[str, List[Tuple[float, List[str]]]]:
    """
    抓取视频弹幕并计算密度波峰。
    返回: (sampled_danmaku_text, peak_events=[(peak_sec, [sample_danmakus]), ...])
    """
    if not cid:
        return "", []
    try:
        r = requests.get(f"https://comment.bilibili.com/{cid}.xml", headers=headers, timeout=8)
        if r.status_code != 200 or not r.content:
            return "", []
        root = ET.fromstring(r.content)
        entries: List[Tuple[float, str]] = []
        for d in root.findall("d"):
            txt = (d.text or "").strip()
            if not txt:
                continue
            p_attr = d.attrib.get("p", "")
            try:
                t_sec = max(0.0, float(p_attr.split(",", 1)[0]))
            except Exception:
                t_sec = 0.0
            entries.append((t_sec, txt.replace("\n", " ")[:60]))

        if not entries:
            return "", []
        entries.sort(key=lambda x: x[0])

        # 1. 均匀采样弹幕作为全片氛围参考
        if len(entries) > max_items:
            step = len(entries) / max_items
            sampled = [entries[int(i * step)] for i in range(max_items)]
        else:
            sampled = entries
        sampled_text = "\n".join(f"[{_format_ts(t)}] {txt}" for t, txt in sampled)

        # 2. 按时间桶检测弹幕密度波峰
        total_dur = max(float(duration or 0), entries[-1][0], 10.0)
        bucket_sec = max(5.0, min(15.0, total_dur / 20.0))
        buckets: Dict[int, List[Tuple[float, str]]] = {}
        for t_sec, txt in entries:
            b_idx = int(t_sec // bucket_sec)
            buckets.setdefault(b_idx, []).append((t_sec, txt))

        counts = [len(v) for v in buckets.values()]
        if not counts:
            return sampled_text, []
        med = statistics.median(counts)
        threshold = max(3.0, med * 1.6)
        min_gap = max(8.0, total_dur / 12.0)

        ranked_buckets = sorted(
            ((idx, items) for idx, items in buckets.items() if len(items) >= threshold),
            key=lambda kv: len(kv[1]),
            reverse=True,
        )
        peak_events: List[Tuple[float, List[str]]] = []
        for b_idx, items in ranked_buckets:
            center_t = min(total_dur - 1.0, (b_idx + 0.5) * bucket_sec)
            if any(abs(center_t - pt) < min_gap for pt, _ in peak_events):
                continue
            # 去重收集代表性高能弹幕
            seen_txt = set()
            rep_texts: List[str] = []
            for _, dt in items:
                if dt not in seen_txt:
                    seen_txt.add(dt)
                    rep_texts.append(dt)
                if len(rep_texts) >= 3:
                    break
            peak_events.append((round(center_t, 2), rep_texts))
            if len(peak_events) >= 3:
                break

        peak_events.sort(key=lambda x: x[0])
        return sampled_text, peak_events
    except Exception as e:
        print(f"[-] 抓取弹幕失败(可忽略): {e}")
        return "", []


def _fetch_video_info_and_stream(bvid: str) -> Tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """获取视频元数据、官方字幕、弹幕波峰并提取低清晰度 (360P) 视频流下载直链"""
    headers, cookies = _get_bilibili_cookies_and_headers()
    view_url = os.getenv("BILIBILI_VIEW_URL", "https://api.bilibili.com/x/web-interface/view")

    try:
        r_v = requests.get(f"{view_url}?bvid={bvid}", headers=headers, cookies=cookies, timeout=8).json()
        if r_v.get("code") != 0:
            return None, None, f"视频不存在或受访问限制: {r_v.get('message')}"

        v_data = r_v.get("data", {})
        cid = v_data.get("cid")
        duration = int(v_data.get("duration", 0) or 0)
        danmaku_text, peak_events = _fetch_bilibili_danmaku_structured(cid, duration, headers)
        subtitle_text, subtitle_source = _fetch_bilibili_subtitles(bvid, cid, headers, cookies)

        meta = {
            "bvid": bvid,
            "cid": cid,
            "title": v_data.get("title", ""),
            "owner": v_data.get("owner", {}).get("name", ""),
            "duration": duration,
            "desc": (v_data.get("desc", "") or "")[:500],
            "pic": v_data.get("pic", ""),
            "danmaku": danmaku_text,
            "danmaku_peaks": peak_events,
            "subtitle_text": subtitle_text,
            "subtitle_source": subtitle_source,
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
    """流式下载 360P 视频流，限制体积上限 40MB 防止撑爆 2G 服务器"""
    headers, _ = _get_bilibili_cookies_and_headers()
    try:
        print(f"[*] 正在流式下载 B站视频流 (时长: {duration}秒)...")
        resp = requests.get(stream_url, headers=headers, stream=True, timeout=25)
        if resp.status_code >= 400:
            resp.close()
            return 0, f"视频流 HTTP {resp.status_code}"
        total_downloaded = 0
        max_bytes = 40 * 1024 * 1024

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


def _detect_scene_cuts(raw_path: Path, threshold: float = 0.30) -> List[float]:
    """通过 ffmpeg scene filter 检测转场/切镜时间点（秒）"""
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-i", str(raw_path),
                "-vf", f"select='gt(scene,{threshold})',showinfo",
                "-vsync", "vfr",
                "-f", "null",
                "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="ignore",
            timeout=25,
        )
        cuts: List[float] = []
        for m in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", proc.stderr or ""):
            t = float(m.group(1))
            if t > 0.3:
                cuts.append(t)
        return cuts
    except Exception as e:
        print(f"[-] 场景切镜检测异常(回退均匀抽帧): {e}")
        return []


def _select_keyframe_timestamps(
    clip_sec: float,
    max_frames: int,
    scene_cuts: List[float],
    danmaku_peaks: List[Tuple[float, List[str]]],
) -> List[Tuple[float, str]]:
    """
    综合「弹幕高能峰 + 首尾锚点 + 场景切换点 + 空白区间均匀补全」，挑出最有信息量的 N 个关键时间点。
    返回按时间升序排列的 [(ts_sec, tag), ...]
    """
    n_target = max(4, min(int(max_frames), 10))
    safe_max_t = max(0.5, clip_sec - 0.5)
    min_gap = max(2.2, clip_sec / (n_target * 1.8))

    selected: List[Tuple[float, str]] = []

    def _can_add(t: float, gap: float) -> bool:
        return all(abs(t - st) >= gap for st, _ in selected)

    def _add(t: float, tag: str, gap: float) -> bool:
        t_clamped = round(max(0.2, min(safe_max_t, t)), 2)
        if _can_add(t_clamped, gap):
            selected.append((t_clamped, tag))
            return True
        return False

    # 1. 弹幕密度高能点优先保留（最多 2 个）
    for pt, _ in danmaku_peaks[:2]:
        if pt <= clip_sec and len(selected) < n_target:
            _add(pt, "高能", min_gap * 0.7)

    # 2. 首尾锚点（>=12s 时保留开场和结尾画面）
    if len(selected) < n_target:
        _add(min(clip_sec * 0.04, 2.0), "开场", min_gap * 0.6)
    if clip_sec >= 12.0 and len(selected) < n_target:
        _add(max(clip_sec * 0.94, clip_sec - 3.0), "结尾", min_gap * 0.6)

    # 3. 场景切镜点（取切镜后 0.35s 让画面稳定，避开黑场过渡帧）
    for cut_t in scene_cuts:
        if len(selected) >= n_target:
            break
        _add(cut_t + 0.35, "切镜", min_gap)

    # 4. 补足剩余配额：总是挑当前最大的时间空隙中点插入，避免漏掉长时间无切镜片段
    while len(selected) < n_target:
        pts = sorted([0.0] + [t for t, _ in selected] + [clip_sec])
        best_gap = -1.0
        best_mid = clip_sec / 2.0
        for a, b in zip(pts[:-1], pts[1:]):
            if (b - a) > best_gap:
                best_gap = b - a
                best_mid = (a + b) / 2.0
        if best_gap < 1.0:
            break
        if not _add(best_mid, "关键帧", 0.5):
            break

    selected.sort(key=lambda x: x[0])
    return selected[:n_target]


def _extract_smart_keyframes(
    raw_path: Path,
    bvid: str,
    clip_sec: float,
    max_frames: int,
    danmaku_peaks: List[Tuple[float, List[str]]],
) -> Tuple[List[Tuple[str, str]], Optional[str]]:
    """从已下载的 raw_path 中按切镜 + 弹幕高能点精准抽取 640px 高清关键帧并盖时间戳"""
    cache_dir = _ensure_cache_dir()
    stamp = int(time.time() * 1000)
    frames_dir = cache_dir / f"{bvid}_{stamp}_hdframes"
    frames_dir.mkdir(parents=True, exist_ok=True)
    font = _load_badge_font(16)

    try:
        scene_cuts = _detect_scene_cuts(raw_path, threshold=0.30)
        targets = _select_keyframe_timestamps(clip_sec, max_frames, scene_cuts, danmaku_peaks)
        print(f"[*] 智能抽帧计划: 时长 {clip_sec:.1f}s, 检出切镜 {len(scene_cuts)} 处, 抽取 {len(targets)} 张 640px 高清帧")

        frames_out: List[Tuple[str, str]] = []
        for idx, (ts_sec, tag) in enumerate(targets, 1):
            out_fp = frames_dir / f"kf_{idx:02d}.jpg"
            cmd = [
                "ffmpeg", "-y",
                "-ss", f"{ts_sec:.2f}",
                "-i", str(raw_path),
                "-frames:v", "1",
                "-vf", "scale=640:-2",
                "-q:v", "4",
                str(out_fp),
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            if res.returncode != 0 or not out_fp.is_file() or out_fp.stat().st_size < 1024:
                continue

            with Image.open(out_fp) as im:
                rgb = im.convert("RGB")
                draw = ImageDraw.Draw(rgb)
                ts_str = _format_ts(ts_sec)
                badge_text = f" {ts_str} {tag} " if tag == "高能" else f" {ts_str} "
                bbox = draw.textbbox((0, 0), badge_text, font=font)
                bw = (bbox[2] - bbox[0]) + 10
                bh = (bbox[3] - bbox[1]) + 8
                bg_color = (180, 35, 35) if tag == "高能" else (15, 18, 24)
                txt_color = (255, 255, 255) if tag == "高能" else (255, 232, 130)
                draw.rectangle([8, 8, 8 + bw, 8 + bh], fill=bg_color)
                draw.text((13, 12), badge_text, fill=txt_color, font=font)

                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=82, optimize=True)
                b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
                label = f"关键帧 {len(frames_out) + 1} | {ts_str} ({tag})"
                frames_out.append((label, f"data:image/jpeg;base64,{b64}"))

        if not frames_out:
            return [], "ffmpeg 智能关键帧抽取失败"

        print(f"[+] 智能高清关键帧就绪: {len(frames_out)} 张 (640px)")
        return frames_out, None
    except Exception as e:
        return [], f"关键帧抽取异常: {e}"
    finally:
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


def _build_video_analysis_prompt(
    meta: Dict[str, Any],
    focus_prompt: Optional[str],
    transcript_text: str = "",
    transcript_source: str = "",
    degraded_reason: Optional[str] = None,
) -> str:
    dur_str = _format_ts(meta.get("duration", 0))
    lines = [
        f"你现在是元气、聪颖且观察敏锐的猫娘「阿橘」，请解析这段 B站视频：",
        f"· 标题：《{meta['title']}》",
        f"· UP主：{meta['owner']} | 总时长：{dur_str}",
    ]
    if meta.get("desc"):
        lines.append(f"· 简介：{meta['desc']}")
    if transcript_text:
        src_note = f"（来源: {transcript_source}）" if transcript_source else ""
        lines.append(f"\n【完整时间轴台词 / 字幕{src_note}】:\n{transcript_text}")
    peaks = meta.get("danmaku_peaks") or []
    if peaks:
        peak_lines = [
            f"- [{_format_ts(pt)}] {' / '.join(msgs)}"
            for pt, msgs in peaks
        ]
        lines.append(f"\n【弹幕高能波峰】:\n" + "\n".join(peak_lines))
    if meta.get("danmaku"):
        lines.append(f"\n【全片采样弹幕（含出现时间点）】:\n{meta['danmaku']}")
    if degraded_reason:
        lines.append(
            f"\n（注：视频流受限未能直取正片画面：{degraded_reason}，请基于元信息、字幕、封面与弹幕客观解析并向群友坦诚说明，不要编造没看到的画面。）"
        )
    else:
        lines.append(
            "\n请融合【台词字幕/语音识别】、【关键帧高清画面】与【高能弹幕】，输出清爽的纯文本解析（严禁使用 **加粗** 或 ## 井号等 Markdown 语法）：\n"
            "1. 【全片时间轴与核心内容】（按 00:00 分秒梳理 UP 主讲了什么、各段画面场景与核心观点）；\n"
            "2. 【高能亮点与名梗】（结合关键帧细节与弹幕波峰指出名场面或反转）；\n"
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
    transcript_text = meta.get("subtitle_text", "") or ""
    transcript_source = meta.get("subtitle_source", "") or ""

    if stream_url:
        cache_dir = _ensure_cache_dir()
        raw_path = cache_dir / f"{meta['bvid']}_{int(time.time() * 1000)}_raw.mp4"
        try:
            total_bytes, dl_err = await asyncio.to_thread(
                _download_raw_stream, stream_url, raw_path, int(meta.get("duration") or 0)
            )
            if dl_err:
                degraded_reason = dl_err
            else:
                clip_sec = await asyncio.to_thread(
                    _probe_duration_sec, raw_path, int(meta.get("duration") or 0)
                )
                print(f"[+] B站视频流就绪: {total_bytes} bytes (片段时长 {clip_sec:.1f}s)")

                # 1. 无官方/AI字幕时，从音轨走 SenseVoice / 云端 ASR 提取带时间轴完整口播
                if not transcript_text and ASR_ENABLED:
                    print("[*] 未命中官方/AI字幕，正在抽取音轨执行 ASR 语音识别...")
                    segs, eng_label, asr_err = await transcribe_audio_segments(
                        str(raw_path),
                        max_seconds=ASR_MAX_VIDEO_SECONDS,
                        timestamped=True,
                    )
                    if segs:
                        transcript_text = format_segments_for_prompt(segs, max_chars=5500)
                        transcript_source = eng_label
                        print(f"[+] 视频音轨 ASR 完成 ({eng_label}): {len(segs)} 段台词, {len(transcript_text)} 字符")
                    elif asr_err:
                        print(f"[-] 视频音轨 ASR 未出结果(继续视觉解析): {asr_err}")

                # 2. 基于切镜 + 弹幕密度峰抽取 640px 高清关键帧
                frames, kf_err = await asyncio.to_thread(
                    _extract_smart_keyframes,
                    raw_path,
                    meta["bvid"],
                    clip_sec,
                    max(4, BILIBILI_VIDEO_MAX_FRAMES),
                    meta.get("danmaku_peaks") or [],
                )
                if kf_err and not frames:
                    degraded_reason = kf_err
        finally:
            raw_path.unlink(missing_ok=True)

    cover_b64 = None
    if not frames and meta.get("pic"):
        cover_b64 = await fetch_image_as_base64(meta["pic"])

    prompt_text = _build_video_analysis_prompt(
        meta,
        focus_prompt,
        transcript_text=transcript_text,
        transcript_source=transcript_source,
        degraded_reason=degraded_reason if not frames else None,
    )
    content_parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]

    if frames:
        for label, data_url in frames:
            content_parts.append({"type": "text", "text": f"[{label}]"})
            content_parts.append({"type": "image_url", "image_url": {"url": data_url}})
    elif cover_b64:
        content_parts.append({"type": "text", "text": "[视频封面图]"})
        content_parts.append({"type": "image_url", "image_url": {"url": cover_b64}})

    client = get_llm_client()
    target_model = BILIBILI_VIDEO_MODEL or MODEL_NAME
    resp = await client.chat.completions.create(
        model=target_model,
        messages=[{"role": "user", "content": content_parts}],
        max_tokens=1600,
        temperature=0.8,
        reasoning_effort="low",
        timeout=BILIBILI_VIDEO_TIMEOUT,
    )
    output_text = (resp.choices[0].message.content or "").strip()
    if not output_text:
        return "大模型已审阅完毕，但未生成解析文本喵。"

    header_info = f"🎬 【小橘深度视频视评】: 《{meta['title']}》 (UP主: {meta['owner']})\n------------------------------------\n"
    return header_info + output_text


async def analyze_bilibili_video(
    url: str = "",
    focus_prompt: Optional[str] = None,
    title: Optional[str] = None,
    uploader: Optional[str] = None,
) -> str:
    """B站视频多模态深度解析主函数 (支持链接/BV号直接解析，或按截图标题+UP主自动检索锁定后解析)"""
    bvid = await asyncio.to_thread(extract_bvid_from_url, url) if url else None

    if not bvid:
        search_title = (title or "").strip()
        # 容错：若模型把纯标题误传到了 url 字段里，自动当作标题检索
        if not search_title and url and not re.search(r"https?://", url, re.I):
            search_title = url.strip()
        search_up = (uploader or "").strip()

        if search_title or search_up:
            print(f"[*] 未直接检测到 BV号，尝试按标题/UP主检索 B站视频: title={search_title[:30]!r}, up={search_up!r}")
            matched_bvid, candidates, s_err = await asyncio.to_thread(
                search_bilibili_videos_by_title, search_title, search_up, 5
            )
            if matched_bvid:
                bvid = matched_bvid
                print(f"[+] B站标题检索精准锁定视频: {bvid}")
            elif candidates:
                lines = ["未能百分百锁定唯一视频，请核对以下 B站 搜索候选，确认后传入具体 BV号 重新调用 analyze_bilibili_video:"]
                for idx, c in enumerate(candidates, 1):
                    lines.append(
                        f"{idx}. {c['bvid']} | UP主: {c['author']} | 时长: {c['duration']} | 标题: {c['title']}"
                    )
                return "\n".join(lines)
            else:
                return f"未能通过标题/UP主在 B站 搜到对应视频（{s_err or '无匹配结果'}），请提供视频链接或 BV号 喵~"
        else:
            return "未能从你提供的信息中识别到有效的 B站 BV号、短链或视频标题喵，请检查输入~"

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
            prompt_text = _build_video_analysis_prompt(
                meta,
                focus_prompt,
                transcript_text=meta.get("subtitle_text", "") or "",
                transcript_source=meta.get("subtitle_source", "") or "",
            )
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

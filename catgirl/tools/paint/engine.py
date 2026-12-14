# -*- coding: utf-8 -*-
"""
AI 生图与参考图编辑引擎 (MiniMax-H3-Image 2K 标准版为主 + 兼容 OpenAI Chat 备选)
特性：
- 文生图: POST /v1/images/generations
- 参考图改图/特征迁移/多图融合: POST /v1/images/edits (最多 3 张参考图，支持 Base64 直传防防盗链)
- 严格禁止重试 (retries=0)，避免 MiniMax 非幂等生图接口超时重复扣费
- 生成 2K 原图用于 QQ 下发，同时生成 1024px 缩略图供主模型视觉自检
"""

import asyncio
import base64
import io
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from PIL import Image

from ...agent.endpoint import build_openai_headers
from ...config import (
    API_KEY,
    BASE_URL,
    IMAGE_GEN_API_KEY,
    IMAGE_GEN_AREA,
    IMAGE_GEN_BASE_URL,
    IMAGE_GEN_CANDIDATES,
    IMAGE_GEN_MAX_REF_IMAGES,
    IMAGE_GEN_MODEL,
    IMAGE_GEN_OUTPUT_FORMAT,
    IMAGE_GEN_PROVIDER,
    IMAGE_GEN_TIMEOUT,
)
from ...limiter import image_limiter
from ..image import fetch_image_as_base64
from .composer import compose_generation_payload

VALID_ASPECT_RATIOS = {"auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"}
VALID_AREAS = {"1K", "2K", "4K"}

_h3_client: Optional[httpx.AsyncClient] = None


def _get_h3_client(timeout: float) -> httpx.AsyncClient:
    global _h3_client
    if _h3_client is None or _h3_client.is_closed:
        # retries=0 严格禁用连接层重试，防止非幂等生图接口重复计费
        transport = httpx.AsyncHTTPTransport(retries=0)
        _h3_client = httpx.AsyncClient(timeout=timeout, transport=transport, verify=False)
    return _h3_client


def _strip_data_uri_prefix(b64_or_uri: str) -> str:
    if not b64_or_uri:
        return ""
    return re.sub(r"^data:image/[^;]+;base64,", "", b64_or_uri.strip(), flags=re.I)


def make_review_thumbnail_sync(full_b64: str, max_side: int = 1024) -> str:
    """将 2K 生成原图缩放为 <=1024px 的轻量预览图，专供主模型视觉自检（大幅节省视觉 token 与延迟）"""
    clean_b64 = _strip_data_uri_prefix(full_b64)
    if not clean_b64:
        return ""
    try:
        raw_bytes = base64.b64decode(clean_b64)
        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                rgb = rgb.resize(
                    (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                    Image.Resampling.LANCZOS,
                )
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        return clean_b64


async def make_review_thumbnail_b64(full_b64: str, max_side: int = 1024) -> str:
    return await asyncio.to_thread(make_review_thumbnail_sync, full_b64, max_side)


def _extract_prompt_text(prompt_or_args: Any) -> str:
    """将文本或旧版结构化字典整理为纯净自然语言 prompt，不额外强加二次元滤镜"""
    if isinstance(prompt_or_args, str):
        return prompt_or_args.strip()
    if isinstance(prompt_or_args, dict):
        direct_p = str(prompt_or_args.get("prompt", "") or "").strip()
        subject = str(prompt_or_args.get("subject", "") or "").strip()
        action = str(prompt_or_args.get("action_and_pose", "") or "").strip()
        setting = str(prompt_or_args.get("setting_and_scene", "") or "").strip()
        parts = [x for x in (subject, action, setting, direct_p) if x]
        return "，".join(parts).strip()
    return str(prompt_or_args or "").strip()


async def _prepare_reference_images(ref_inputs: List[str], max_refs: int) -> List[str]:
    """去重、截断并把外链参考图本地下载转为 Base64 data URI（解决 QQ 图片防盗链）"""
    candidates: List[str] = []
    seen = set()
    for raw in ref_inputs:
        if not raw or not isinstance(raw, str):
            continue
        u = raw.strip()
        if not u or u in seen:
            continue
        if u.startswith("data:image/") or u.startswith("http://") or u.startswith("https://"):
            seen.add(u)
            candidates.append(u)
        if len(candidates) >= max(1, int(max_refs)):
            break

    if not candidates:
        return []

    async def _resolve_one(entry: str) -> Optional[str]:
        if entry.startswith("data:image/"):
            return entry
        b64_uri = await fetch_image_as_base64(entry)
        if b64_uri:
            return b64_uri
        return entry if entry.startswith("http") else None

    resolved = await asyncio.gather(*[_resolve_one(c) for c in candidates], return_exceptions=True)
    out: List[str] = []
    for item in resolved:
        if isinstance(item, str) and item:
            out.append(item)
    return out


async def generate_image_minimax(
    prompt: Any,
    reference_images: Optional[List[str]] = None,
    aspect_ratio: str = "auto",
    user_id: Optional[str] = None,
    is_revision: bool = False,
    timeout: Optional[float] = None,
) -> Tuple[Optional[str], Dict[str, Any], str]:
    """
    调用 MiniMax-H3-Image 官方 REST API 生成 2K 高清图（无图走 generations，有图走 edits）。
    返回: (full_base64_str, metadata_dict, error_message)
    """
    clean_prompt = _extract_prompt_text(prompt)
    if not clean_prompt:
        return None, {}, "绘画提示词为空喵。"

    if not IMAGE_GEN_API_KEY:
        return None, {}, "未配置 IMAGE_GEN_API_KEY 或 MINIMAX_API_KEY，无法调用生图服务喵。"

    allowed, reason = image_limiter.allow(count=1, user_id=user_id, is_revision=is_revision)
    if not allowed:
        return None, {}, f"[绘图限额保护] {reason}"

    req_timeout = float(timeout or IMAGE_GEN_TIMEOUT or 240.0)
    ar_clean = str(aspect_ratio or "auto").strip()
    if ar_clean not in VALID_ASPECT_RATIOS:
        ar_clean = "auto"

    area_clean = str(IMAGE_GEN_AREA or "2K").strip().upper()
    if area_clean not in VALID_AREAS:
        area_clean = "2K"

    out_fmt = str(IMAGE_GEN_OUTPUT_FORMAT or "jpeg").strip().lower()
    if out_fmt not in ("jpeg", "jpg", "png", "webp"):
        out_fmt = "jpeg"

    prepared_refs = await _prepare_reference_images(
        reference_images or [],
        max_refs=max(1, int(IMAGE_GEN_MAX_REF_IMAGES)),
    )

    base = IMAGE_GEN_BASE_URL.rstrip("/")
    is_edit = bool(prepared_refs)
    endpoint = f"{base}/images/edits" if is_edit else f"{base}/images/generations"

    payload: Dict[str, Any] = {
        "model": IMAGE_GEN_MODEL or "MiniMax-H3-Image",
        "prompt": clean_prompt[:32000],
        "area": area_clean,
        "aspect_ratio": ar_clean,
        "n": 1,
        "output_format": out_fmt,
        "response_format": "b64_json",
    }
    if is_edit:
        payload["images"] = [{"image_url": u} for u in prepared_refs]

    headers = {
        "Authorization": f"Bearer {IMAGE_GEN_API_KEY}",
        "Content-Type": "application/json",
    }

    mode_label = f"改图/参考编辑 ({len(prepared_refs)}图)" if is_edit else "文生图"
    print(f"[*] MiniMax-H3-Image 启动 [{mode_label} | {area_clean} | ratio={ar_clean} | revise={is_revision}]...")

    client = _get_h3_client(req_timeout)
    try:
        resp = await client.post(endpoint, json=payload, headers=headers, timeout=req_timeout)
    except httpx.TimeoutException:
        # 严格遵循官方文档非幂等提示：超时不自动重试，也不随意退回额度以免超支
        return None, {}, f"绘画请求等待超时 (>{int(req_timeout)}s)，上游可能仍在处理，请稍后再试喵~"
    except Exception as e:
        return None, {}, f"生图服务网络异常: {e}"

    if 400 <= resp.status_code < 500:
        image_limiter.refund(count=1, user_id=user_id, is_revision=is_revision)
        err_msg = resp.text[:240]
        try:
            err_json = resp.json()
            err_msg = err_json.get("error", {}).get("message") or err_json.get("base_resp", {}).get("status_msg") or err_msg
        except Exception:
            pass
        print(f"[-] MiniMax 生图被拒绝 (HTTP {resp.status_code}，已退回配额): {err_msg}")
        return None, {}, f"生图参数或请求未通过 ({resp.status_code}): {err_msg}"

    if resp.status_code != 200:
        print(f"[-] MiniMax 生图服务端异常 (HTTP {resp.status_code}): {resp.text[:200]}")
        return None, {}, f"生图服务暂时异常 (HTTP {resp.status_code})，请稍后再试喵~"

    try:
        res_data = resp.json()
    except Exception:
        return None, {}, "生图返回数据格式异常。"

    data_list = res_data.get("data") or []
    if not isinstance(data_list, list) or not data_list:
        return None, {}, "生图接口未返回图像内容喵。"

    item = data_list[0] if isinstance(data_list[0], dict) else {}
    b64_raw = str(item.get("b64_json") or "").strip()
    img_b64 = _strip_data_uri_prefix(b64_raw)

    if not img_b64 and item.get("url"):
        dl_uri = await fetch_image_as_base64(str(item["url"]))
        if dl_uri:
            img_b64 = _strip_data_uri_prefix(dl_uri)

    if not img_b64 or len(img_b64) < 200:
        return None, {}, "生图返回图像数据为空或损坏喵。"

    is_adm = image_limiter.is_admin(user_id)
    meta_info: Dict[str, Any] = {
        "mode": "edits" if is_edit else "generations",
        "ref_count": len(prepared_refs),
        "area": area_clean,
        "size": item.get("size", ""),
        "revised_prompt": str(item.get("revised_prompt") or "").strip(),
        "usage": res_data.get("usage") or {},
        "quota_text": image_limiter.format_status_text(is_admin_viewer=is_adm),
    }
    print(f"[+] MiniMax-H3-Image 出图成功！size={meta_info['size'] or area_clean}, base64={len(img_b64)} chars")
    return img_b64, meta_info, ""


async def _fetch_single_candidate_chat(user_parts: Any, variation_tag: str, timeout: float = 95.0) -> Optional[str]:
    """兼容旧版 OpenAI Chat 格式的多模态生图备选通路"""
    parts = list(user_parts) if isinstance(user_parts, list) else user_parts
    if isinstance(parts, list) and parts and parts[0].get("type") == "text":
        parts = [
            {"type": "text", "text": parts[0]["text"] + f"\nCamera & Composition Variation: {variation_tag}"}
        ] + parts[1:]
    elif isinstance(parts, str):
        parts = parts + f"\nCamera & Composition Variation: {variation_tag}"

    clean_base = BASE_URL.rstrip("/")
    url = f"{clean_base}/chat/completions" if clean_base.endswith("/v1") else f"{clean_base}/v1/chat/completions"
    headers = build_openai_headers(API_KEY)
    headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    payload = {
        "model": IMAGE_GEN_MODEL,
        "messages": [{"role": "user", "content": parts}],
        "temperature": 0.95,
    }

    try:
        client = _get_h3_client(timeout)
        resp = await client.post(url, json=payload, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                content = choices[0].get("message", {}).get("content", "")
                m = re.search(r"data:image/(?:jpeg|png|webp|jpg);base64,([A-Za-z0-9+/=]+)", content)
                if m:
                    return m.group(1)
                m_url = re.search(r"https?://[^\s\)\"\']+\.(?:png|jpg|jpeg|webp)", content)
                if m_url:
                    b64_from_url = await fetch_image_as_base64(m_url.group(0))
                    if b64_from_url:
                        return _strip_data_uri_prefix(b64_from_url)
    except Exception as e:
        print(f"[-] 候选图生成异常 ({variation_tag}): {e}")
    return None


async def generate_picture_gemini(
    prompt_or_args: Any,
    reference_image_url: Optional[str] = None,
    candidate_count: int = IMAGE_GEN_CANDIDATES,
    timeout: float = 95.0,
    user_id: Optional[str] = None,
    is_revision: bool = False,
) -> Tuple[List[str], str]:
    """向后兼容封装：minimax 模式下直走 MiniMax-H3-Image；否则走旧 Chat 通路"""
    if IMAGE_GEN_PROVIDER == "minimax":
        refs = [reference_image_url] if reference_image_url else []
        b64_img, _, err = await generate_image_minimax(
            prompt=prompt_or_args,
            reference_images=refs,
            user_id=user_id,
            is_revision=is_revision,
            timeout=timeout,
        )
        return ([b64_img], "") if b64_img else ([], err)

    if not prompt_or_args:
        return [], "绘画提示词为空喵。"

    allowed, reason = image_limiter.allow(count=candidate_count, user_id=user_id, is_revision=is_revision)
    if not allowed:
        return [], f"[绘图限频保护] {reason}"

    user_payload = compose_generation_payload(prompt_or_args, reference_image_url)
    variations = [
        "Variation A: Dynamic three-quarter cinematic view with atmospheric rim light",
        "Variation B: Intimate side profile view with shallow depth of field and soft romantic bokeh",
    ]
    tasks = [
        _fetch_single_candidate_chat(user_payload, variations[i % len(variations)], timeout)
        for i in range(max(1, candidate_count))
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    valid_candidates = [r for r in results if isinstance(r, str) and len(r) > 100]
    if valid_candidates:
        return valid_candidates, ""
    return [], "未能生成有效候选图像，上游服务暂时未响应图像数据。"

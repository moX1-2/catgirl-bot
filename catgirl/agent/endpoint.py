# -*- coding: utf-8 -*-
"""
Google Generative Language 端点与鉴权头统一构造器

屏蔽不同上游网关的鉴权方言差异 (?key= / Authorization: Bearer) 与额外会话路由头,
使同一套原生协议驱动可无缝切换 Gemini 官方、各类中转以及 opencode zen / go 网关。
所有敏感值均来自环境变量, 仓库内不落任何明文凭据。
"""

import json
from typing import Dict, Tuple

from ..config import (
    LLM_AUTH_STYLE,
    LLM_SESSION_HEADER,
    LLM_EXTRA_HEADERS,
    LLM_SESSION_ID,
)


def _parse_extra_headers(raw: str) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception as e:
        print(f"[-] LLM_EXTRA_HEADERS 解析失败(已忽略): {e}")
    return {}


_EXTRA_HEADERS_CACHE = _parse_extra_headers(LLM_EXTRA_HEADERS)


def normalize_google_base(base_url: str) -> str:
    """把各种形态的 base_url 归一化为 Google 原生根路径 (去掉 /v1 /v1beta 冗余后缀)"""
    b = (base_url or "").rstrip("/")
    for suffix in ("/v1beta", "/v1"):
        if b.endswith(suffix):
            b = b[: -len(suffix)]
            break
    return b


def build_google_endpoint(base_url: str, api_key: str, model: str) -> Tuple[str, Dict[str, str]]:
    """构造 generateContent 的请求 URL 与鉴权/路由头"""
    base = normalize_google_base(base_url)
    url = f"{base}/v1beta/models/{model}:generateContent"
    headers: Dict[str, str] = {"Content-Type": "application/json"}

    if LLM_AUTH_STYLE == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        url = f"{url}?key={api_key}"

    if LLM_SESSION_HEADER:
        headers[LLM_SESSION_HEADER] = LLM_SESSION_ID
    headers.update(_EXTRA_HEADERS_CACHE)
    return url, headers


def build_openai_headers(api_key: str) -> Dict[str, str]:
    """OpenAI 兼容协议的鉴权头 (含上游强制要求的额外会话头)"""
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    if LLM_SESSION_HEADER:
        headers[LLM_SESSION_HEADER] = LLM_SESSION_ID
    headers.update(_EXTRA_HEADERS_CACHE)
    return headers

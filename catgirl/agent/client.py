# -*- coding: utf-8 -*-
"""
大模型客户端单例与双协议驱动引擎
支持 Google Generative Language REST 原生协议 与 OpenAI 兼容协议 无缝平滑切换。
可通过环境变量 LLM_PROTOCOL="google" (推荐: 支持原生视频/原生音频/思维链) 或 "openai" (通用兼容) 控制。
"""

import os
import json
import base64
import html
import asyncio
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List, Dict, Any, Optional, Tuple

import httpx
from openai import AsyncOpenAI
from ..config import (
    API_KEY,
    BASE_URL,
    MODEL_NAME,
    LLM_TIMEOUT,
    LLM_STREAM,
    LLM_STREAM_IDLE_TIMEOUT,
    LLM_STREAM_MAX_TOTAL_TIMEOUT,
    LLM_MAX_RETRIES,
    LLM_REASONING_EFFORT,
    LLM_PROTOCOL,
    LLM_RATE_LIMIT_RETRIES,
    LLM_RETRY_BASE_DELAY,
    LLM_RETRY_MAX_DELAY,
    LLM_RETRY_JITTER,
    LLM_MAX_CONCURRENCY,
    LLM_FALLBACK_ENABLED,
    LLM_FALLBACK_API_KEY,
    LLM_FALLBACK_BASE_URL,
    LLM_FALLBACK_MODEL,
    LLM_FALLBACK_COOLDOWN,
)
from .endpoint import build_google_endpoint, build_openai_headers


class UnifiedFunction:
    def __init__(self, name: str, arguments: str):
        self.name = name
        self.arguments = arguments


class UnifiedToolCall:
    def __init__(self, call_id: str, name: str, arguments: str, thought_signature: Optional[str] = None):
        self.id = call_id
        self.function = UnifiedFunction(name, arguments)
        self.type = "function"
        # Gemini 4 等新型模型要求回传工具调用时必须带上 thought_signature, 否则 400
        self.thought_signature = thought_signature


class UnifiedMessage:
    def __init__(
        self,
        content: Optional[str] = None,
        tool_calls: Optional[List[UnifiedToolCall]] = None,
        thought: Optional[str] = None,
        thought_signature: Optional[str] = None
    ):
        self.content = content or ""
        self.tool_calls = tool_calls
        self.thought = thought
        self.thought_signature = thought_signature
        self.role = "assistant"


class UnifiedChoice:
    def __init__(self, message: UnifiedMessage):
        self.message = message


class UnifiedResponse:
    def __init__(self, message: UnifiedMessage):
        self.choices = [UnifiedChoice(message)]


def _convert_schema_to_google(schema: Any) -> Any:
    """递归将 JSON Schema 类型转为 Google 原生的大写枚举"""
    if not isinstance(schema, dict):
        return schema
    res = dict(schema)
    if "type" in res and isinstance(res["type"], str):
        res["type"] = res["type"].upper()
    if "properties" in res and isinstance(res["properties"], dict):
        res["properties"] = {k: _convert_schema_to_google(v) for k, v in res["properties"].items()}
    if "items" in res and isinstance(res["items"], dict):
        res["items"] = _convert_schema_to_google(res["items"])
    return res


def _convert_tools_to_google(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    """将 OpenAI 格式的 tools 转换为 Google functionDeclarations"""
    if not tools:
        return None
    declarations = []
    for t in tools:
        fn = t.get("function", {})
        if not fn:
            continue
        declarations.append({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": _convert_schema_to_google(fn.get("parameters", {"type": "object", "properties": {}}))
        })
    return [{"functionDeclarations": declarations}] if declarations else None


async def _convert_messages_to_google(messages: List[Any]) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    将 OpenAI 格式的消息列表转换为 Google Generative Language 原生结构:
    支持自动下载与转换 HTTP/HTTPS 图片为 inline_data (解决'图片直链肉眼看不了'Bug)
    返回 (system_instruction, contents)
    """
    system_parts = []
    contents = []

    # Gemini 4 要求: 一轮模型返回 N 个 functionCall 时, 下一轮必须在同一条消息里
    # 回传 N 个 functionResponse。这里累积连续的工具结果, 遇到非工具消息时统一 flush。
    pending_tool_parts: List[Dict[str, Any]] = []
    # 用于按 tool_call_id 精确回溯函数名 (OpenAI 协议里工具结果只带 tool_call_id)
    tool_name_by_id: Dict[str, str] = {}

    def _flush_tool_results() -> None:
        if pending_tool_parts:
            contents.append({"role": "user", "parts": list(pending_tool_parts)})
            pending_tool_parts.clear()

    for msg in messages:
        # 非工具消息出现时, 先把累积的工具结果合并成一条消息
        _msg_role = msg.role if hasattr(msg, "role") else msg.get("role")
        if _msg_role != "tool":
            _flush_tool_results()

        # 兼容字典对象与 UnifiedMessage 对象
        if hasattr(msg, "role"):
            role = msg.role
            content = msg.content
            tool_calls = getattr(msg, "tool_calls", None)
            thought_signature = getattr(msg, "thought_signature", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
        else:
            role = msg.get("role")
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            thought_signature = msg.get("thought_signature")
            tool_call_id = msg.get("tool_call_id")

        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append({"text": content.strip()})
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("text"):
                        system_parts.append({"text": p["text"]})

        elif role == "user":
            user_parts = []
            if isinstance(content, str):
                if content:
                    user_parts.append({"text": content})
            elif isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    p_type = p.get("type")
                    if p_type == "text":
                        t_val = p.get("text", "")
                        if t_val:
                            user_parts.append({"text": t_val})
                    elif p_type == "image_url":
                        url_val = p.get("image_url", {}).get("url", "")
                        if url_val.startswith("data:"):
                            try:
                                header, b64_data = url_val.split(",", 1)
                                mime = header.split(";")[0].replace("data:", "").strip()
                                user_parts.append({
                                    "inline_data": {
                                        "mime_type": mime,
                                        "data": b64_data
                                    }
                                })
                            except Exception:
                                pass
                        elif url_val.startswith("base64://"):
                            user_parts.append({
                                "inline_data": {
                                    "mime_type": "image/jpeg",
                                    "data": url_val.replace("base64://", "")
                                }
                            })
                        elif url_val.startswith("http"):
                            # 核心修复：纯 HTTP 图片自动经由 fetch_image_as_base64 异步下载并转为 inline_data!
                            try:
                                from ..tools.image import fetch_image_as_base64
                                b64 = await fetch_image_as_base64(url_val)
                                if b64 and b64.startswith("data:"):
                                    header, b64_data = b64.split(",", 1)
                                    mime = header.split(";")[0].replace("data:", "").strip()
                                    user_parts.append({
                                        "inline_data": {
                                            "mime_type": mime,
                                            "data": b64_data
                                        }
                                    })
                                else:
                                    user_parts.append({"text": f"[图片直链]: {url_val}"})
                            except Exception as e_dl:
                                print(f"[-] 转换 HTTP 图片为 inline_data 失败: {e_dl}")
                                user_parts.append({"text": f"[图片直链]: {url_val}"})
                    elif p_type == "video_data":
                        # 原生视频直传
                        user_parts.append({
                            "inline_data": {
                                "mime_type": p.get("mime_type", "video/mp4"),
                                "data": p.get("data", "")
                            }
                        })
            if user_parts:
                contents.append({"role": "user", "parts": user_parts})

        elif role in ("assistant", "model"):
            model_parts = []
            if content and isinstance(content, str) and content.strip():
                text_part = {"text": content.strip()}
                if thought_signature:
                    text_part["thoughtSignature"] = thought_signature
                model_parts.append(text_part)
            if tool_calls:
                for tc in tool_calls:
                    fn_name = tc.function.name if hasattr(tc, "function") else tc.get("function", {}).get("name")
                    fn_args_raw = tc.function.arguments if hasattr(tc, "function") else tc.get("function", {}).get("arguments", "{}")
                    tc_id = getattr(tc, "id", None) or (tc.get("id") if isinstance(tc, dict) else None)
                    if tc_id and fn_name:
                        tool_name_by_id[str(tc_id)] = fn_name
                    tc_sig = getattr(tc, "thought_signature", None) or (
                        tc.get("thought_signature") if isinstance(tc, dict) else None
                    )
                    try:
                        parsed_args = json.loads(fn_args_raw) if isinstance(fn_args_raw, str) else fn_args_raw
                    except Exception:
                        parsed_args = {}
                    fc_part = {
                        "functionCall": {
                            "name": fn_name,
                            "args": parsed_args
                        }
                    }
                    # 关键: Gemini 4 系列要求 functionCall 回传 thoughtSignature, 缺失会直接 400
                    if tc_sig:
                        fc_part["thoughtSignature"] = tc_sig
                    model_parts.append(fc_part)
            if model_parts:
                contents.append({"role": "model", "parts": model_parts})

        elif role == "tool":
            # 工具执行结果回显
            t_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            tool_name = None
            if tool_call_id and str(tool_call_id) in tool_name_by_id:
                tool_name = tool_name_by_id[str(tool_call_id)]
            if not tool_name:
                # 兜底: 回溯最近一条 model 消息里的 functionCall 名称
                for prev in reversed(contents):
                    if prev.get("role") != "model":
                        continue
                    for part in prev.get("parts", []):
                        if "functionCall" in part:
                            tool_name = part["functionCall"].get("name")
                            break
                    if tool_name:
                        break
            pending_tool_parts.append({
                "functionResponse": {
                    "name": tool_name or "tool_response",
                    "response": {"content": t_content}
                }
            })

    _flush_tool_results()
    sys_instruction = {"parts": system_parts} if system_parts else None
    return sys_instruction, contents


class GoogleCompletionsAdapter:
    """基于 Google Generative Language REST 协议的异步适配器"""

    def __init__(self, api_key: str, base_url: str, timeout: float):
        self.api_key = api_key
        # base_url 的归一化与鉴权方言统一由 endpoint 构造器处理
        self.base_url = base_url
        self.timeout = timeout
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=timeout, write=30.0, pool=40.0)
        )
        self.max_retries = max(0, LLM_RATE_LIMIT_RETRIES)
        self.retry_base_delay = max(0.1, LLM_RETRY_BASE_DELAY)
        self.retry_max_delay = max(self.retry_base_delay, LLM_RETRY_MAX_DELAY)
        self.retry_jitter = min(1.0, max(0.0, LLM_RETRY_JITTER))
        self._request_semaphore = asyncio.Semaphore(max(1, LLM_MAX_CONCURRENCY))
        self._cooldown_until = 0.0

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
        """解析上游 Retry-After，支持秒数与 HTTP 日期两种格式。"""
        raw = (response.headers.get("retry-after") or "").strip()
        if not raw:
            return None
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
        try:
            retry_at = parsedate_to_datetime(raw)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _response_error_preview(response: httpx.Response) -> str:
        """提取不含请求头的上游错误摘要，便于定位限流或配额问题。"""
        text = response.text.strip()
        if not text:
            return ""
        try:
            data = response.json()
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):
                message = error.get("message") or error.get("status")
                if message:
                    text = str(message)
        except ValueError:
            pass
        return " ".join(text.split())[:500]

    def _backoff_delay(self, retry_index: int, response: Optional[httpx.Response] = None) -> float:
        """指数退避 + 随机抖动；上游 Retry-After 更长时优先尊重上游。"""
        exponential = self.retry_base_delay * (2 ** retry_index)
        delay = min(self.retry_max_delay, exponential)
        if self.retry_jitter:
            jitter = delay * self.retry_jitter
            delay = max(0.1, delay + random.uniform(-jitter, jitter))
        if response is not None:
            retry_after = self._retry_after_seconds(response)
            if retry_after is not None:
                delay = max(delay, min(self.retry_max_delay, retry_after))
        return min(self.retry_max_delay, delay)

    async def _post_with_retry(
        self,
        endpoint_url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
    ) -> httpx.Response:
        retryable_statuses = {408, 425, 429, 500, 502, 503, 504}

        async with self._request_semaphore:
            for attempt in range(self.max_retries + 1):
                loop = asyncio.get_running_loop()
                cooldown = self._cooldown_until - loop.time()
                if cooldown > 0:
                    print(f"[LLM 冷却] 上游仍在限流，等待 {cooldown:.1f} 秒后继续")
                    await asyncio.sleep(cooldown)

                try:
                    response = await self.client.post(
                        endpoint_url,
                        json=payload,
                        headers=headers,
                    )
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                    if attempt >= self.max_retries:
                        raise
                    delay = self._backoff_delay(attempt)
                    print(
                        f"[LLM 重试] {type(exc).__name__}，"
                        f"{delay:.1f} 秒后进行第 {attempt + 1}/{self.max_retries} 次重试"
                    )
                    await asyncio.sleep(delay)
                    continue

                if response.status_code not in retryable_statuses:
                    return response
                if attempt >= self.max_retries:
                    preview = self._response_error_preview(response)
                    suffix = f"：{preview}" if preview else ""
                    print(
                        f"[-] LLM 上游请求失败: HTTP {response.status_code}，"
                        f"已重试 {self.max_retries} 次{suffix}"
                    )
                    response.raise_for_status()

                delay = self._backoff_delay(attempt, response)
                self._cooldown_until = max(self._cooldown_until, loop.time() + delay)
                preview = self._response_error_preview(response)
                suffix = f"：{preview}" if preview else ""
                print(
                    f"[LLM 限流] HTTP {response.status_code}，{delay:.1f} 秒后进行"
                    f"第 {attempt + 1}/{self.max_retries} 次重试{suffix}"
                )
                await asyncio.sleep(delay)

        raise RuntimeError("LLM 上游请求未返回响应")

    async def create(
        self,
        model: str,
        messages: List[Any],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        max_tokens: int = 700,
        temperature: float = 0.85,
        **kwargs
    ) -> UnifiedResponse:
        system_instruction, contents = await _convert_messages_to_google(messages)
        google_tools = _convert_tools_to_google(tools)

        payload: Dict[str, Any] = {"contents": contents}
        if system_instruction:
            payload["system_instruction"] = system_instruction
        if google_tools:
            payload["tools"] = google_tools

        payload["generationConfig"] = {
            "temperature": temperature,
            "maxOutputTokens": max_tokens
        }

        endpoint_url, req_headers = build_google_endpoint(self.base_url, self.api_key, model)

        response = await self._post_with_retry(endpoint_url, payload, req_headers)
        response.raise_for_status()
        data = response.json()

        candidates = data.get("candidates", [])
        if not candidates:
            return UnifiedResponse(UnifiedMessage(content=""))

        cand = candidates[0]
        parts = cand.get("content", {}).get("parts", [])

        content_text = ""
        thought_text = ""
        text_signature = None
        tool_calls = []

        for p in parts:
            if p.get("thought"):
                thought_text += p.get("text", "")
            elif p.get("text"):
                content_text += p.get("text", "")
                if p.get("thoughtSignature"):
                    text_signature = p.get("thoughtSignature")
            elif p.get("functionCall"):
                fc = p["functionCall"]
                fn_name = fc.get("name", "")
                fn_args = json.dumps(fc.get("args", {}), ensure_ascii=False)
                call_id = fc.get("id") or f"call_{len(tool_calls)+1}"
                # 捕获思维签名, 供下一轮回传, 否则 Gemini 4 系列会 400
                tool_calls.append(
                    UnifiedToolCall(call_id, fn_name, fn_args, thought_signature=p.get("thoughtSignature"))
                )

        msg = UnifiedMessage(
            content=content_text,
            tool_calls=tool_calls if tool_calls else None,
            thought=thought_text if thought_text else None,
            thought_signature=text_signature
        )
        return UnifiedResponse(msg)


class DualProtocolChat:
    def __init__(self, completions_impl):
        self.completions = completions_impl


def _normalize_messages_for_openai(messages: List[Any]) -> List[Dict[str, Any]]:
    """把 Google 统一消息、OpenAI SDK 消息统一转换为可序列化的 OpenAI 消息。"""
    normalized: List[Dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, dict):
            role = msg.get("role")
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id")
            reasoning = msg.get("reasoning_content") or msg.get("thought")
            name = msg.get("name")
        else:
            role = getattr(msg, "role", "user")
            content = getattr(msg, "content", None)
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
            reasoning = (
                getattr(msg, "reasoning_content", None)
                or getattr(msg, "thought", None)
            )
            name = getattr(msg, "name", None)

        if hasattr(content, "model_dump"):
            content = content.model_dump(exclude_none=True)
        elif isinstance(content, list):
            content = [
                p.model_dump(exclude_none=True) if hasattr(p, "model_dump") else p
                for p in content
            ]

        item: Dict[str, Any] = {"role": role}
        if content is not None:
            item["content"] = content
        elif role == "assistant" and tool_calls:
            item["content"] = None
        else:
            item["content"] = ""

        if tool_calls:
            plain_calls = []
            for tc in tool_calls:
                if isinstance(tc, dict):
                    call_id = tc.get("id")
                    function = tc.get("function", {})
                    fn_name = function.get("name")
                    fn_args = function.get("arguments", "{}")
                else:
                    call_id = getattr(tc, "id", None)
                    function = getattr(tc, "function", None)
                    fn_name = getattr(function, "name", None)
                    fn_args = getattr(function, "arguments", "{}")
                plain_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": fn_args if isinstance(fn_args, str) else json.dumps(fn_args, ensure_ascii=False),
                    },
                })
            item["tool_calls"] = plain_calls

        if tool_call_id:
            item["tool_call_id"] = str(tool_call_id)
        if reasoning:
            item["reasoning_content"] = str(reasoning)
        if name:
            item["name"] = str(name)
        normalized.append(item)
    return normalized


class OpenAICompletionsAdapter:
    """OpenAI 兼容协议适配器，统一切换与 fallback 的调用接口；默认启用流式聚合避免长生成误超时。"""

    def __init__(self, api_key: str, base_url: str, timeout: float):
        self.timeout = float(timeout)
        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=LLM_MAX_RETRIES,
            default_headers=build_openai_headers(api_key),
        )

    async def _consume_stream(
        self,
        stream: Any,
        first_chunk_timeout: float,
        idle_timeout: float,
        max_total_timeout: float,
    ) -> UnifiedResponse:
        """
        逐块消费 SSE 流并聚合为 UnifiedResponse：
        只要上游持续吐出任意 chunk（文本/思考/tool_calls），就重置静默计时器不算超时；
        仅在长时间无任何 chunk 或超出总时长硬上限时抛出 asyncio.TimeoutError。
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        content_parts: List[str] = []
        thought_parts: List[str] = []
        tool_acc: Dict[int, Dict[str, Any]] = {}
        got_any_chunk = False

        aiter = stream.__aiter__()
        try:
            while True:
                elapsed = loop.time() - started
                remaining_total = max_total_timeout - elapsed
                if remaining_total <= 0:
                    raise asyncio.TimeoutError(
                        f"流式生成超过总时长上限 ({max_total_timeout:.0f}s)"
                    )
                step_timeout = min(
                    idle_timeout if got_any_chunk else first_chunk_timeout,
                    remaining_total,
                )
                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=step_timeout)
                except StopAsyncIteration:
                    break

                got_any_chunk = True
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0], "delta", None)
                if delta is None:
                    continue

                c_piece = getattr(delta, "content", None)
                if isinstance(c_piece, str) and c_piece:
                    content_parts.append(c_piece)

                r_piece = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if isinstance(r_piece, str) and r_piece:
                    thought_parts.append(r_piece)

                delta_tcs = getattr(delta, "tool_calls", None) or []
                for tc in delta_tcs:
                    idx = getattr(tc, "index", None)
                    if idx is None:
                        idx = len(tool_acc)
                    entry = tool_acc.setdefault(idx, {"id": "", "name": "", "args": [], "sig": None})
                    tc_id = getattr(tc, "id", None)
                    if tc_id:
                        entry["id"] = str(tc_id)
                    tc_sig = getattr(tc, "thought_signature", None)
                    if tc_sig:
                        entry["sig"] = tc_sig
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        fn_name = getattr(fn, "name", None)
                        if fn_name:
                            entry["name"] += str(fn_name)
                        fn_args = getattr(fn, "arguments", None)
                        if fn_args:
                            entry["args"].append(str(fn_args))
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass

        tool_calls: Optional[List[UnifiedToolCall]] = None
        if tool_acc:
            tool_calls = []
            for idx in sorted(tool_acc.keys()):
                entry = tool_acc[idx]
                call_id = entry["id"] or f"call_stream_{idx}"
                args_str = "".join(entry["args"]) or "{}"
                tool_calls.append(
                    UnifiedToolCall(
                        call_id=call_id,
                        name=entry["name"],
                        arguments=args_str,
                        thought_signature=entry["sig"],
                    )
                )

        return UnifiedResponse(
            UnifiedMessage(
                content="".join(content_parts),
                tool_calls=tool_calls,
                thought="".join(thought_parts) or None,
            )
        )

    async def _invoke_once(self, model: str, normalized_msgs: List[Dict[str, Any]], call_kwargs: Dict[str, Any]) -> Any:
        use_stream = call_kwargs.pop("stream", LLM_STREAM)
        if not use_stream:
            return await self.client.chat.completions.create(
                model=model,
                messages=normalized_msgs,
                **call_kwargs
            )

        caller_timeout = call_kwargs.get("timeout")
        first_timeout = max(
            float(LLM_STREAM_IDLE_TIMEOUT),
            float(caller_timeout) if caller_timeout else self.timeout,
        )
        idle_timeout = max(15.0, float(LLM_STREAM_IDLE_TIMEOUT))
        max_total = max(first_timeout, float(LLM_STREAM_MAX_TOTAL_TIMEOUT))

        stream = await self.client.chat.completions.create(
            model=model,
            messages=normalized_msgs,
            stream=True,
            **call_kwargs
        )
        return await self._consume_stream(
            stream,
            first_chunk_timeout=first_timeout,
            idle_timeout=idle_timeout,
            max_total_timeout=max_total,
        )

    async def create(
        self,
        model: str,
        messages: List[Any],
        reasoning_effort: Optional[str] = None,
        **kwargs
    ) -> Any:
        effort = (
            LLM_REASONING_EFFORT
            if reasoning_effort is None
            else str(reasoning_effort).strip().lower()
        )
        call_kwargs = dict(kwargs)
        extra_body = dict(call_kwargs.pop("extra_body", None) or {})
        applied_effort = False
        if effort and effort not in ("none", "off", "default"):
            extra_body["reasoning_effort"] = effort
            applied_effort = True
        if extra_body:
            call_kwargs["extra_body"] = extra_body

        normalized_msgs = _normalize_messages_for_openai(messages)
        try:
            return await self._invoke_once(model, normalized_msgs, dict(call_kwargs))
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if applied_effort and status_code == 400 and "reasoning_effort" in str(exc).lower():
                extra_body.pop("reasoning_effort", None)
                if extra_body:
                    call_kwargs["extra_body"] = extra_body
                else:
                    call_kwargs.pop("extra_body", None)
                return await self._invoke_once(model, normalized_msgs, dict(call_kwargs))
            raise


class FallbackCompletionsAdapter:
    """主模型不可用时自动切换到备用模型，兼容 Google 与 OpenAI 两种协议。"""

    def __init__(
        self,
        primary: Any,
        fallback: Any,
        primary_model: str,
        fallback_model: str,
        cooldown_seconds: float,
    ):
        self.primary = primary
        self.fallback = fallback
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self._primary_blocked_until = 0.0

    @staticmethod
    def _should_fallback(exc: Exception) -> bool:
        status_code = getattr(exc, "status_code", None)
        response = getattr(exc, "response", None)
        if status_code is None and response is not None:
            status_code = getattr(response, "status_code", None)
        if status_code in {404, 408, 410, 425, 429, 500, 502, 503, 504}:
            return True
        if isinstance(
            exc,
            (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
                asyncio.TimeoutError,
            ),
        ):
            return True
        return type(exc).__name__ in {
            "APIConnectionError",
            "APITimeoutError",
            "InternalServerError",
            "RateLimitError",
        }

    @staticmethod
    def _is_timeout_error(exc: Exception) -> bool:
        if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
            return True
        return type(exc).__name__ == "APITimeoutError"

    async def create(
        self,
        model: str,
        messages: List[Any],
        **kwargs
    ) -> Any:
        loop = asyncio.get_running_loop()
        now = loop.time()
        fallback_messages = _normalize_messages_for_openai(messages)

        if now >= self._primary_blocked_until:
            try:
                return await self.primary.create(
                    model=model or self.primary_model,
                    messages=messages,
                    **kwargs
                )
            except Exception as exc:
                if not self._should_fallback(exc):
                    raise
                # 单次请求超时 (如超大图片/长推理) 仅对本次请求切备用模型，不把主模型拉入全局冷却，避免误伤其他并发会话
                if self._is_timeout_error(exc):
                    print(
                        f"[LLM 切换] 本次请求主模型 {self.primary_model} 超时，"
                        f"单次降级到 {self.fallback_model} (不触发全局冷却)"
                    )
                else:
                    self._primary_blocked_until = loop.time() + self.cooldown_seconds
                    print(
                        f"[LLM 切换] 主模型 {self.primary_model} 不可用: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    print(
                        f"[LLM 切换] 自动切换到 {self.fallback_model}，"
                        f"主模型冷却 {self.cooldown_seconds:.0f} 秒"
                    )
        else:
            remaining = max(0.0, self._primary_blocked_until - now)
            print(
                f"[LLM 切换] 主模型冷却中，剩余 {remaining:.0f} 秒，"
                f"直接使用 {self.fallback_model}"
            )

        try:
            return await self.fallback.create(
                model=self.fallback_model,
                messages=fallback_messages,
                **kwargs
            )
        except Exception as exc:
            print(
                f"[-] Fallback 模型 {self.fallback_model} 也失败了: "
                f"{type(exc).__name__}: {exc}"
            )
            raise


class DualProtocolClient:
    """双协议客户端代理：透明支持 client.chat.completions.create(...) 调用"""
    def __init__(self, completions_impl):
        self.chat = DualProtocolChat(completions_impl)


_dual_client: Optional[DualProtocolClient] = None


def get_llm_client() -> Any:
    """获取大模型驱动客户端 (根据 LLM_PROTOCOL 自动选择 Google 或 OpenAI 协议)"""
    global _dual_client
    if _dual_client is None:
        if LLM_PROTOCOL == "google":
            print(f"[+] 正在初始化 Google Generative Language 原生协议驱动 (端点: {BASE_URL}, 模型: {MODEL_NAME})")
            primary = GoogleCompletionsAdapter(
                api_key=API_KEY,
                base_url=BASE_URL,
                timeout=LLM_TIMEOUT
            )
        else:
            print(f"[+] 正在初始化 OpenAI 兼容协议客户端 (端点: {BASE_URL}, 模型: {MODEL_NAME})")
            primary = OpenAICompletionsAdapter(
                api_key=API_KEY,
                base_url=BASE_URL,
                timeout=LLM_TIMEOUT
            )

        if LLM_FALLBACK_ENABLED and LLM_FALLBACK_MODEL:
            print(f"[+] 已启用模型 fallback (端点: {LLM_FALLBACK_BASE_URL}, 模型: {LLM_FALLBACK_MODEL})")
            fallback = OpenAICompletionsAdapter(
                api_key=LLM_FALLBACK_API_KEY,
                base_url=LLM_FALLBACK_BASE_URL,
                timeout=LLM_TIMEOUT
            )
            primary = FallbackCompletionsAdapter(
                primary=primary,
                fallback=fallback,
                primary_model=MODEL_NAME,
                fallback_model=LLM_FALLBACK_MODEL,
                cooldown_seconds=LLM_FALLBACK_COOLDOWN,
            )
        _dual_client = DualProtocolClient(primary)

    return _dual_client

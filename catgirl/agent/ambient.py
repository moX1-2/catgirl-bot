# -*- coding: utf-8 -*-
"""
定时群聊主动冒泡 ("水群") 调度模块
在 UTC+8 指定时段（默认 12:00 ~ 次日 01:00）内，每分钟按设定概率在活跃群聊冒泡一句，
并与该群的普通回复/主动发言共享冷却时间窗口（默认 3 分钟），防止自言自语刷屏。
"""

import os
import html
import json
import time
import random
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import (
    BOT_QQ,
    MODEL_NAME,
    IMAGE_GEN_ENABLED,
    BILIBILI_VIDEO_ENABLED,
    AMBIENT_CHAT_ENABLED,
    AMBIENT_CHAT_START_HOUR,
    AMBIENT_CHAT_END_HOUR,
    AMBIENT_CHAT_INTERVAL_SECONDS,
    AMBIENT_CHAT_PROBABILITY,
    AMBIENT_CHAT_COOLDOWN_SECONDS,
    AMBIENT_CHAT_GROUPS,
)
from ..clock import get_utc8_wall_clock
from ..prompts import build_system_prompt
from ..onebot.client import ws_send, call_api
from ..onebot.context import fetch_recent_group_context, group_recent_messages
from ..onebot.parser import clean_markdown_for_qq
from ..tools.image import fetch_image_as_base64, is_image_rejection_error, strip_rejected_image_part
from .client import get_llm_client

_TZ_UTC8 = timezone(timedelta(hours=8))

# 每个群最近一次由本 Bot 发消息的时间戳（普通回复 + 主动水群共用），用于严格执行 3 分钟冷却
_last_group_speak_time: Dict[str, float] = {}
# 最近一次发消息是否尚未有人类接话（防止连续自言自语）
_awaiting_human_reply: Dict[str, bool] = {}


def is_in_ambient_window(
    now_utc8: Optional[datetime] = None,
    start_hour: int = AMBIENT_CHAT_START_HOUR,
    end_hour: int = AMBIENT_CHAT_END_HOUR,
) -> bool:
    """判断当前 UTC+8 时间是否处于允许水群的时间窗口 [start_hour, end_hour)（支持跨零点）"""
    dt = now_utc8 or datetime.now(_TZ_UTC8)
    h = dt.hour
    if start_hour == end_hour:
        return True
    if start_hour < end_hour:
        return start_hour <= h < end_hour
    return h >= start_hour or h < end_hour


def record_group_bot_activity(group_id: Any, awaiting_human: bool = True) -> None:
    """记录本 Bot 在群内的发言时间，重置水群冷却"""
    if not group_id:
        return
    gid = str(group_id).strip()
    _last_group_speak_time[gid] = time.time()
    _awaiting_human_reply[gid] = awaiting_human


def record_group_human_activity(group_id: Any) -> None:
    """记录群内有人类发言，解除自言自语防护标记"""
    if not group_id:
        return
    _awaiting_human_reply[str(group_id).strip()] = False


def get_group_cooldown_remaining(
    group_id: Any,
    cooldown_seconds: int = AMBIENT_CHAT_COOLDOWN_SECONDS,
    now_ts: Optional[float] = None,
) -> float:
    gid = str(group_id).strip()
    last_ts = _last_group_speak_time.get(gid, 0.0)
    if last_ts <= 0:
        return 0.0
    now = now_ts if now_ts is not None else time.time()
    return max(0.0, cooldown_seconds - (now - last_ts))


class AmbientChatManager:
    """持久化水群开关与分群白/黑名单管理"""

    def __init__(self, file_path: Optional[str] = None):
        if file_path is None:
            file_path = os.getenv(
                "AMBIENT_CONFIG_FILE",
                os.path.join(os.path.dirname(os.path.dirname(__file__)), "ambient_config.json"),
            )
        self.file_path = file_path
        self.global_enabled: bool = AMBIENT_CHAT_ENABLED
        self.disabled_groups: Set[str] = set()
        self._cached_groups: List[str] = []
        self._last_group_sync: float = 0.0
        self.load()

    def load(self) -> None:
        if os.path.isfile(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    if "global_enabled" in data:
                        self.global_enabled = bool(data["global_enabled"])
                    disabled = data.get("disabled_groups", [])
                    if isinstance(disabled, list):
                        self.disabled_groups = {str(x).strip() for x in disabled if str(x).strip()}
            except Exception as e:
                print(f"[-] 读取水群配置失败: {e}")

    def save(self) -> None:
        try:
            payload = {
                "global_enabled": self.global_enabled,
                "disabled_groups": sorted(self.disabled_groups),
            }
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[-] 保存水群配置失败: {e}")

    def set_global_enabled(self, enabled: bool) -> None:
        self.global_enabled = bool(enabled)
        self.save()

    def is_group_enabled(self, group_id: Any) -> bool:
        gid = str(group_id).strip()
        if not gid or gid in self.disabled_groups:
            return False
        if AMBIENT_CHAT_GROUPS and gid not in AMBIENT_CHAT_GROUPS:
            return False
        return True

    def set_group_enabled(self, group_id: Any, enabled: bool) -> None:
        gid = str(group_id).strip()
        if not gid:
            return
        if enabled:
            self.disabled_groups.discard(gid)
        else:
            self.disabled_groups.add(gid)
        self.save()

    async def get_eligible_groups(self, ws) -> List[str]:
        if not self.global_enabled:
            return []
        if AMBIENT_CHAT_GROUPS:
            return [g for g in AMBIENT_CHAT_GROUPS if self.is_group_enabled(g)]

        now = time.time()
        if not self._cached_groups or (now - self._last_group_sync > 600):
            try:
                resp = await call_api(ws, "get_group_list", {}, timeout=5.0)
                if resp and isinstance(resp.get("data"), list):
                    self._cached_groups = [
                        str(item["group_id"])
                        for item in resp["data"]
                        if item.get("group_id")
                    ]
                    self._last_group_sync = now
            except Exception as e:
                print(f"[-] 同步水群列表异常: {e}")

        return [g for g in self._cached_groups if self.is_group_enabled(g)]

    def get_status_text(self, group_id: Optional[Any] = None) -> str:
        in_win = is_in_ambient_window()
        lines = [
            f"💬 【定时水群状态】",
            f"· 全局开关: {'开启' if self.global_enabled else '关闭'}",
            f"· 活跃时段 (UTC+8): {AMBIENT_CHAT_START_HOUR:02d}:00 ~ 次日 {AMBIENT_CHAT_END_HOUR:02d}:00 ({'当前在时段内' if in_win else '当前休眠中'})",
            f"· 触发频率: 每 {AMBIENT_CHAT_INTERVAL_SECONDS}s 掷骰，单群概率 {AMBIENT_CHAT_PROBABILITY:.4f} (~1/{round(1 / max(AMBIENT_CHAT_PROBABILITY, 1e-6))})",
            f"· 发言冷却: {AMBIENT_CHAT_COOLDOWN_SECONDS} 秒",
            f"· 已禁用群数量: {len(self.disabled_groups)} 个",
        ]
        if group_id:
            gid = str(group_id).strip()
            cd = get_group_cooldown_remaining(gid)
            lines.append(f"· 本群状态: {'开启' if self.is_group_enabled(gid) else '已关闭'} (剩余冷却 {int(cd)}s)")
        return "\n".join(lines)


ambient_manager = AmbientChatManager()


async def _last_message_is_self(ws, group_id: str) -> bool:
    """双重校验最近一条群消息是否由本 Bot 发出，杜绝在冷场群里连发刷屏"""
    if _awaiting_human_reply.get(group_id):
        return True
    try:
        resp = await call_api(ws, "get_group_msg_history", {"group_id": int(group_id), "count": 2}, timeout=3.0)
        if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
            msgs = resp["data"].get("messages") or []
            if msgs:
                last_uid = str(msgs[-1].get("user_id", ""))
                if last_uid and last_uid == str(BOT_QQ):
                    return True
    except Exception:
        pass
    return False


async def generate_ambient_message(
    recent_ctx: str = "",
    image_urls: Optional[List[str]] = None,
) -> str:
    """生成一句自然、简短、不触发工具的群聊冒泡文案 (支持吃进群聊上下文及合并转发图片，复用静态 system 提示词命中缓存)"""
    client = get_llm_client()
    system_content = build_system_prompt(IMAGE_GEN_ENABLED, BILIBILI_VIDEO_ENABLED)

    valid_images: List[str] = []
    if image_urls:
        target_urls = [html.unescape(u).strip() for u in image_urls[:6] if isinstance(u, str) and u.strip()]

        async def _load_one_image(clean_u: str) -> Optional[str]:
            if clean_u.startswith("data:image"):
                return clean_u
            b64 = await fetch_image_as_base64(clean_u)
            if b64:
                return b64
            if clean_u.startswith("http"):
                return clean_u
            return None

        loaded = await asyncio.gather(*[_load_one_image(u) for u in target_urls], return_exceptions=True)
        for item in loaded:
            if isinstance(item, str) and item:
                valid_images.append(item)

    parts = []
    if recent_ctx:
        parts.append(recent_ctx)
        if valid_images:
            parts.append(
                "【主动冒泡指令】请结合上面群友的聊天上下文以及附带的群聊/合并转发图片内容，自然顺着话题插一句话（如果图文都没啥可接的，就结合当前时间随便发一句慵懒可爱的猫猫日常碎碎念）。"
            )
        else:
            parts.append(
                "【主动冒泡指令】请顺着上面群友正在聊的话题自然插一句话（如果前面没啥话题，就结合当前时间随便发一句慵懒可爱的猫猫日常碎碎念）。"
            )
    elif valid_images:
        parts.append(
            "【主动冒泡指令】群友刚发了图片/合并转发图包，请结合附带的图片内容自然插一句话吐槽或搭话。"
        )
    else:
        parts.append(
            "【主动冒泡指令】群里这会儿比较安静，请结合当前时间随便发一句自然可爱的猫猫日常冒泡/摸鱼吐槽。"
        )
    parts.append("要求：仅输出 1~2 句短话（50 字以内），口语自然，严禁 Markdown 符号，严禁发长文。")
    parts.append(get_utc8_wall_clock())

    user_prompt = "\n\n".join(parts)
    if valid_images:
        user_content: Any = [{"type": "text", "text": user_prompt}]
        for img_idx, img_entry in enumerate(valid_images, 1):
            user_content.append({"type": "text", "text": f"[群聊上下文图 {img_idx}]"})
            user_content.append({"type": "image_url", "image_url": {"url": img_entry}})
    else:
        user_content = user_prompt

    messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]
    resp = None
    for _img_attempt in range(4):
        try:
            resp = await client.chat.completions.create(
                model=MODEL_NAME,
                messages=messages,
                max_tokens=256,
                temperature=0.95,
                reasoning_effort="low",
            )
            break
        except Exception as e_first:
            if valid_images and is_image_rejection_error(e_first):
                cur_content = messages[-1].get("content")
                trimmed = strip_rejected_image_part(cur_content, e_first) if _img_attempt < 3 else None
                if trimmed is not None:
                    print(f"[-] [水群冒泡] 检测到单张上下文图片被拒/敏感，精准剔除后重试: {e_first}")
                    messages[-1] = {"role": "user", "content": trimmed}
                    valid_images = [
                        p["image_url"]["url"]
                        for p in trimmed
                        if isinstance(p, dict) and p.get("type") == "image_url"
                    ]
                    continue
                print(f"[-] [水群冒泡] 检测到失效或敏感上下文图片，自动降级为纯文本重试: {e_first}")
                messages[-1] = {"role": "user", "content": user_prompt}
                valid_images = []
                continue
            raise e_first

    raw_text = (resp.choices[0].message.content or "").strip()
    cleaned = clean_markdown_for_qq(raw_text).strip()
    if len(cleaned) > 160:
        cleaned = cleaned[:160].rstrip()
    return cleaned


async def ambient_chat_tick(ws) -> int:
    """执行单次分钟级水群巡检，返回本轮实际发送条数"""
    if not ambient_manager.global_enabled:
        return 0
    if not is_in_ambient_window():
        return 0

    groups = await ambient_manager.get_eligible_groups(ws)
    if not groups:
        return 0

    sent_count = 0
    now_ts = time.time()
    for gid in groups:
        if get_group_cooldown_remaining(gid, AMBIENT_CHAT_COOLDOWN_SECONDS, now_ts) > 0:
            continue
        if random.random() >= AMBIENT_CHAT_PROBABILITY:
            continue
        if await _last_message_is_self(ws, gid):
            continue

        try:
            recent_ctx, context_images = await fetch_recent_group_context(
                ws, int(gid), limit=8, max_context_images=6
            )
            if not recent_ctx and int(gid) in group_recent_messages:
                cached = list(group_recent_messages[int(gid)])[-6:]
                if cached:
                    recent_ctx = "【群聊最近上下文背景】:\n" + "\n".join(
                        f"- {m['sender_name']}: {m['text']}" for m in cached
                    )
                    if not context_images:
                        for m in cached:
                            for img_u in m.get("image_urls", []):
                                if img_u not in context_images:
                                    context_images.append(img_u)
                        context_images = context_images[-6:]

            text = await generate_ambient_message(recent_ctx, image_urls=context_images)
            if not text:
                continue

            await ws_send(ws, {
                "action": "send_group_msg",
                "params": {
                    "group_id": int(gid),
                    "message": [{"type": "text", "data": {"text": text}}],
                },
            })
            record_group_bot_activity(gid, awaiting_human=True)
            sent_count += 1
            print(f"[+] [水群冒泡] 已向群 {gid} 发送 (上下文附图 {len(context_images)} 张): {text}")
        except Exception as e:
            print(f"[-] [水群冒泡] 群 {gid} 发送异常: {e}")

    return sent_count


async def ambient_chat_worker(ws) -> None:
    """定时群聊主动冒泡后台协程"""
    interval = max(15, int(AMBIENT_CHAT_INTERVAL_SECONDS))
    print(
        f"[+] 定时水群协程已启动 (UTC+8 {AMBIENT_CHAT_START_HOUR:02d}:00~{AMBIENT_CHAT_END_HOUR:02d}:00, "
        f"每 {interval}s 概率 {AMBIENT_CHAT_PROBABILITY:.4f}, 冷却 {AMBIENT_CHAT_COOLDOWN_SECONDS}s)"
    )
    while True:
        await asyncio.sleep(interval)
        try:
            await ambient_chat_tick(ws)
        except Exception as e:
            print(f"[-] 水群巡检异常: {e}")

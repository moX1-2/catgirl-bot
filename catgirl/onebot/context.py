# -*- coding: utf-8 -*-
"""
群聊上下文流动记忆管理器与多模态表情包视觉缓冲池
"""

import re
import html
import time
from collections import defaultdict, deque
from typing import Tuple, List, Optional
from ..config import BOT_QQ
from .client import call_api
from .parser import extract_clean_text, get_forward_content, parse_forward_nodes

# 群聊实时消息环形缓冲区 (内存中每个群最多保留 30 条)
group_recent_messages = defaultdict(lambda: deque(maxlen=30))


def _extract_forward_refs(raw_msg, raw_str=""):
    """提取单条消息中携带的合并转发引用，返回 [(fid, inline_nodes), ...]（按 fid 去重）"""
    refs = []
    seen_fids = set()
    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if not isinstance(seg, dict) or seg.get("type") != "forward":
                continue
            sd = seg.get("data", {}) or {}
            fid = str(sd.get("id") or "").strip()
            inline_nodes = sd.get("content") if isinstance(sd.get("content"), list) else None
            if fid:
                if fid in seen_fids:
                    continue
                seen_fids.add(fid)
            if fid or inline_nodes:
                refs.append((fid, inline_nodes))
    if raw_str:
        for m in re.finditer(r"\[CQ:forward,id=([^,\]]+)\]", raw_str):
            fid = html.unescape(m.group(1)).strip()
            if fid and fid not in seen_fids:
                seen_fids.add(fid)
                refs.append((fid, None))
    return refs


def _compact_forward_summary(lines: List[str], max_chars: int = 320) -> str:
    """将合并转发节点行压缩为紧凑的单行摘要，便于塞入群聊上下文背景"""
    if not lines:
        return ""
    joined = " | ".join(line.replace("\n", " ").strip() for line in lines if line and line.strip())
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip() + "..."
    return f"[合并转发: {joined}]"


async def _expand_forward_refs(ws, forward_refs) -> Tuple[str, List[str]]:
    """展开单条消息中的合并转发引用，返回 (紧凑摘要文本, 提取出的图片直链列表)"""
    summary_parts: List[str] = []
    imgs: List[str] = []
    for fid, inline_nodes in forward_refs[:2]:
        lines: List[str] = []
        f_imgs: List[str] = []
        if inline_nodes:
            lines, f_imgs = await parse_forward_nodes(
                ws,
                inline_nodes,
                depth=0,
                max_depth=2,
                root_forward_id=fid or None,
                max_nodes=12,
                voice_quota_limit=0,
            )
        if not lines and not f_imgs and fid:
            f_txt, f_imgs = await get_forward_content(
                ws,
                fid,
                depth=0,
                max_depth=2,
                max_nodes=12,
                voice_quota_limit=0,
            )
            if f_txt:
                raw_lines = [ln.strip() for ln in f_txt.splitlines() if ln.strip()]
                if raw_lines and raw_lines[0].startswith("【"):
                    raw_lines = raw_lines[1:]
                lines = raw_lines
        for u in f_imgs:
            if u not in imgs:
                imgs.append(u)
        compact = _compact_forward_summary(lines)
        if compact:
            summary_parts.append(compact)
    return " ".join(summary_parts).strip(), imgs


def record_recent_group_message(event):
    group_id = event.get("group_id")
    if not group_id: return
    user_id = event.get("user_id")
    sender_name = event.get("sender", {}).get("card") or event.get("sender", {}).get("nickname") or f"QQ{user_id}"
    msg_id = event.get("message_id")
    raw_msg = event.get("message", [])
    raw_str = event.get("raw_message", "")
    
    img_urls = []
    record_items = []
    forward_refs = _extract_forward_refs(raw_msg, raw_str)
    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if isinstance(seg, dict):
                st = seg.get("type")
                sd = seg.get("data", {}) or {}
                if st in ["image", "mface", "marketface", "bface"]:
                    u = sd.get("url") or sd.get("file") or ""
                    if isinstance(u, str) and u.startswith("http"):
                        clean_u = html.unescape(u).strip()
                        if clean_u not in img_urls: img_urls.append(clean_u)
                elif st == "record":
                    rf = str(sd.get("file") or "").strip()
                    ru = str(sd.get("url") or "").strip()
                    if (rf or ru) and (rf, ru) not in record_items:
                        record_items.append((rf, ru))
    if raw_str:
        for m in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*url=([^,\]]+)", raw_str):
            clean_u = html.unescape(m.group(1)).strip()
            if clean_u not in img_urls: img_urls.append(clean_u)
        for m in re.finditer(r"\[CQ:record,[^\]]+\]", raw_str):
            cq_seg = m.group(0)
            f_m = re.search(r"file=([^,\]]+)", cq_seg)
            u_m = re.search(r"url=([^,\]]+)", cq_seg)
            rf = html.unescape(f_m.group(1)).strip() if f_m else ""
            ru = html.unescape(u_m.group(1)).strip() if u_m else ""
            if (rf or ru) and (rf, ru) not in record_items:
                record_items.append((rf, ru))

    clean_txt = extract_clean_text(raw_msg, raw_str)
    if img_urls and not clean_txt:
        clean_txt = "[表情包/图片]"
    elif img_urls:
        clean_txt = f"{clean_txt} [附表情包/图片]"
    if forward_refs:
        clean_txt = f"{clean_txt} [合并转发聊天记录]".strip() if clean_txt else "[合并转发聊天记录]"
    if record_items:
        clean_txt = f"{clean_txt} [语音消息]".strip() if clean_txt else "[语音消息]"

    if clean_txt or img_urls or record_items or forward_refs:
        group_recent_messages[group_id].append({
            "message_id": msg_id,
            "user_id": str(user_id) if user_id is not None else "",
            "sender_name": sender_name,
            "text": clean_txt,
            "image_urls": img_urls,
            "records": record_items,
            "forward_refs": forward_refs,
            "time": float(event.get("time") or time.time())
        })

async def fetch_recent_group_context(
    ws,
    group_id,
    current_msg_id=None,
    limit=20,
    max_context_images=6,
    return_image_meta: bool = False,
):
    """
    拉取最近上下文，同时收集最近出现的表情包/图片/合并转发图包链接（供回溯视觉）
    当 return_image_meta=True 时，第二项返回 [{"url", "user_id", "time"}, ...] 供调用方按发送者/时间精准过滤。
    """
    records = []
    context_image_metas = []
    seen_img_urls = set()

    def _add_ctx_img(img_u: str, uid: str, msg_ts: float):
        if img_u and img_u not in seen_img_urls:
            seen_img_urls.add(img_u)
            context_image_metas.append({
                "url": img_u,
                "user_id": str(uid) if uid is not None else "",
                "time": float(msg_ts or 0.0),
            })

    resp = await call_api(ws, "get_group_msg_history", {"group_id": group_id, "count": limit + 2}, timeout=3.5)
    if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
        messages = resp["data"].get("messages", [])
        filtered_msgs = [
            m for m in messages
            if not (current_msg_id and m.get("message_id") == current_msg_id)
        ]
        # 只处理最后 limit 条，避免对会被截断的早期消息白做合并转发 RPC
        window_msgs = filtered_msgs[-limit:]

        # 仅对最近 2 条包含合并转发的消息执行 get_forward_msg 展开，兼顾完整度与响应速度
        expand_indices = set()
        for idx in range(len(window_msgs) - 1, -1, -1):
            m = window_msgs[idx]
            if _extract_forward_refs(m.get("message"), m.get("raw_message", "")):
                expand_indices.add(idx)
                if len(expand_indices) >= 2:
                    break

        for idx, m in enumerate(window_msgs):
            u_id = m.get("user_id")
            msg_ts = float(m.get("time") or 0.0)
            name = "阿橘(你自身)" if str(u_id) == str(BOT_QQ) else (m.get("sender", {}).get("card") or m.get("sender", {}).get("nickname") or f"QQ{u_id}")
            
            m_imgs = []
            has_record = False
            if isinstance(m.get("message"), list):
                for seg in m.get("message"):
                    if not isinstance(seg, dict):
                        continue
                    st_seg = seg.get("type")
                    if st_seg in ["image", "mface", "marketface", "bface"]:
                        u = seg.get("data", {}).get("url") or seg.get("data", {}).get("file") or ""
                        if isinstance(u, str) and u.startswith("http"):
                            clean_u = html.unescape(u).strip()
                            if clean_u not in m_imgs: m_imgs.append(clean_u)
                    elif st_seg == "record":
                        has_record = True
            if m.get("raw_message"):
                for match in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*url=([^,\]]+)", m.get("raw_message")):
                    clean_u = html.unescape(match.group(1)).strip()
                    if clean_u not in m_imgs: m_imgs.append(clean_u)
                if "[CQ:record," in m.get("raw_message"):
                    has_record = True

            txt = extract_clean_text(m.get("message"), m.get("raw_message", ""))
            if m_imgs and not txt:
                txt = "[表情包/图片]"
            elif m_imgs:
                txt = f"{txt} [附表情包/图片]"

            fwd_refs = _extract_forward_refs(m.get("message"), m.get("raw_message", ""))
            if fwd_refs:
                if idx in expand_indices:
                    fwd_summary, fwd_imgs = await _expand_forward_refs(ws, fwd_refs)
                    for u in fwd_imgs:
                        if u not in m_imgs:
                            m_imgs.append(u)
                    if fwd_summary:
                        txt = f"{txt} {fwd_summary}".strip() if txt else fwd_summary
                    elif fwd_imgs:
                        tag = f"[合并转发图包 x{len(fwd_imgs)}]"
                        txt = f"{txt} {tag}".strip() if txt else tag
                    else:
                        txt = f"{txt} [合并转发聊天记录]".strip() if txt else "[合并转发聊天记录]"
                else:
                    txt = f"{txt} [合并转发聊天记录]".strip() if txt else "[合并转发聊天记录]"

            if has_record:
                txt = f"{txt} [语音消息]".strip() if txt else "[语音消息]"

            if txt:
                records.append(f"- {name}: {txt}")
                for img_u in m_imgs:
                    _add_ctx_img(img_u, str(u_id) if u_id is not None else "", msg_ts)

    if not records and group_id in group_recent_messages:
        cached_msgs = [
            m for m in list(group_recent_messages[group_id])
            if not (current_msg_id and m.get("message_id") == current_msg_id)
        ][-limit:]
        expand_indices = set()
        for idx in range(len(cached_msgs) - 1, -1, -1):
            if cached_msgs[idx].get("forward_refs"):
                expand_indices.add(idx)
                if len(expand_indices) >= 2:
                    break

        for idx, m in enumerate(cached_msgs):
            m_text = m["text"]
            m_imgs = list(m.get("image_urls", []))
            fwd_refs = m.get("forward_refs") or []
            if fwd_refs and idx in expand_indices:
                fwd_summary, fwd_imgs = await _expand_forward_refs(ws, fwd_refs)
                for u in fwd_imgs:
                    if u not in m_imgs:
                        m_imgs.append(u)
                if fwd_summary:
                    m_text = m_text.replace("[合并转发聊天记录]", fwd_summary) if "[合并转发聊天记录]" in m_text else f"{m_text} {fwd_summary}".strip()
            records.append(f"- {m['sender_name']}: {m_text}")
            for img_u in m_imgs:
                _add_ctx_img(img_u, m.get("user_id", ""), float(m.get("time") or 0.0))

    text_ctx = ""
    if records:
        trimmed = records[-limit:]
        text_ctx = "【群聊最近上下文背景 (供参考当前话题，不代表直接问你)】:\n" + "\n".join(trimmed)

    # 取最近的最多 max_context_images 张图片（默认 6 张，完整保留合并转发多图）
    recent_metas = context_image_metas[-max(1, int(max_context_images)):] if context_image_metas else []
    if return_image_meta:
        return text_ctx, recent_metas
    return text_ctx, [item["url"] for item in recent_metas]


async def find_recent_group_record(ws, group_id, current_msg_id=None, lookback=6):
    """查找群聊最近几条消息中的最新一条语音消息，返回 (sender_name, file_val, url_val, message_id) 或 None。"""
    resp = await call_api(ws, "get_group_msg_history", {"group_id": group_id, "count": lookback + 2}, timeout=3.5)
    if resp and resp.get("status") == "ok" and isinstance(resp.get("data"), dict):
        messages = resp["data"].get("messages", [])
        for m in reversed(messages):
            m_id = m.get("message_id")
            if current_msg_id and m_id == current_msg_id:
                continue
            s_name = (m.get("sender") or {}).get("card") or (m.get("sender") or {}).get("nickname") or f"QQ{m.get('user_id')}"
            if isinstance(m.get("message"), list):
                for seg in m["message"]:
                    if isinstance(seg, dict) and seg.get("type") == "record":
                        sd = seg.get("data", {}) or {}
                        rf = str(sd.get("file") or "").strip()
                        ru = str(sd.get("url") or "").strip()
                        if rf or ru:
                            return s_name, rf, ru, m_id
            raw_m = m.get("raw_message", "")
            if raw_m and "[CQ:record," in raw_m:
                match = re.search(r"\[CQ:record,[^\]]+\]", raw_m)
                if match:
                    cq_seg = match.group(0)
                    f_m = re.search(r"file=([^,\]]+)", cq_seg)
                    u_m = re.search(r"url=([^,\]]+)", cq_seg)
                    rf = html.unescape(f_m.group(1)).strip() if f_m else ""
                    ru = html.unescape(u_m.group(1)).strip() if u_m else ""
                    if rf or ru:
                        return s_name, rf, ru, m_id

    if group_id in group_recent_messages:
        for m in reversed(list(group_recent_messages[group_id])):
            if current_msg_id and m.get("message_id") == current_msg_id:
                continue
            recs = m.get("records") or []
            if recs:
                rf, ru = recs[-1]
                return m.get("sender_name", "群友"), rf, ru, m.get("message_id")
    return None


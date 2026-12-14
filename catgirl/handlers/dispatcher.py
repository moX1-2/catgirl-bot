# -*- coding: utf-8 -*-
"""
事件派发与交互调度器
负责消息解析、速率拦截、指令分流、概率唤醒触发与多模态回复下发
"""

import asyncio
import json
import os
import re
import html
import random
import time
from typing import Dict, Any, List, Tuple

from ..config import (
    BOT_QQ,
    GROUP_SESSION_MODE,
    GROUP_CONTEXT_LIMIT,
    FISH_TRIGGER_PROBABILITY,
    FORWARD_FOLD_ENABLED,
    FORWARD_FOLD_THRESHOLD,
    FORWARD_FOLD_LINES,
    ACK_EMOJI_ENABLED,
    ACK_EMOJI_ID,
)
from ..limiter import dm_limiter, blacklist_manager
from ..onebot.client import (
    ws_send,
    call_api,
    ensure_friend_list_cached,
    cached_friend_ids
)
from ..onebot.parser import (
    decode_qq_face,
    clean_markdown_for_qq,
    get_msg_content,
    get_forward_content,
    parse_forward_nodes,
    parse_json_card,
    parse_xml_card,
    resolve_and_transcribe_record,
)
from ..onebot.context import (
    record_recent_group_message,
    fetch_recent_group_context,
    find_recent_group_record,
)
from ..agent.loop import ask_llm
from ..agent.ambient import record_group_bot_activity, record_group_human_activity
from .admin import handle_admin_or_help

# 同一会话串行处理锁: 防止连发消息并发写历史导致上下文串位、回复乱序
_session_locks: Dict[str, asyncio.Lock] = {}


def _get_session_lock(session_key: str) -> asyncio.Lock:
    lock = _session_locks.get(session_key)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[session_key] = lock
    return lock


def cleanup_idle_session_locks(active_keys) -> int:
    """清理已过期会话对应的空闲锁，防止内存字典无限增长"""
    removed = 0
    for k in list(_session_locks.keys()):
        if k not in active_keys:
            lock = _session_locks.get(k)
            if lock is not None and not lock.locked():
                _session_locks.pop(k, None)
                removed += 1
    return removed


async def _resolve_image_file(ws, file_v: str, timeout: float = 3.0):
    """把 OneBot 图片 file 字段解析为可下载的直链 (失败返回 None)"""
    try:
        img_resp = await call_api(ws, "get_image", {"file": file_v}, timeout=timeout)
        if img_resp and isinstance(img_resp.get("data"), dict):
            direct_u = img_resp["data"].get("url")
            if direct_u and str(direct_u).startswith("http"):
                return html.unescape(direct_u).strip()
    except Exception as e:
        print(f"[-] get_image 解析图片失败: {e}")
    return None


async def _collect_images(ws, file_values, image_urls):
    """并发解析所有待转直链的图片 file 字段, 结果按顺序并入 image_urls"""
    pending = []
    seen = set()
    for f_val in file_values:
        if not f_val or f_val in seen:
            continue
        seen.add(f_val)
        pending.append(f_val)
    if not pending:
        return
    resolved = await asyncio.gather(
        *[_resolve_image_file(ws, f_val) for f_val in pending],
        return_exceptions=True,
    )
    for url in resolved:
        if isinstance(url, str) and url and url not in image_urls:
            image_urls.append(url)

_CONTEXT_IMAGE_REF_RE = re.compile(
    r"(这图|上图|上面|刚才|刚刚|前面|这张|这几张|那张|那几张|看看|看下|看一下|帮我看|"
    r"图里|图中|图片|截图|表情包|画的啥|画的是|什么游戏|啥游戏|什么角色|啥角色|什么番|啥番|"
    r"谁画的|出处|原图|转发|聊天记录|评一下|评价一下|锐评|怎么看|啥意思|什么意思|讲的啥|说了啥)"
)


def _select_context_images(
    typed_text: str,
    user_id: Any,
    img_metas: List[Dict[str, Any]],
    now_ts: float = 0.0,
) -> Tuple[List[str], str]:
    """
    群聊无图且未引用时的上下文图片条件回溯 (A/B/C 分流):
    - 情况 B: 文本包含明确指代前面/看图词，或几乎未输入文字（仅 @ 机器人） -> 带上最近上下文图
    - 情况 A: 同一发送者在最近 90 秒内发过图/合并转发 -> 仅带上该发送者刚发的图
    - 情况 C: 独立提问（如“你知道氖基米吗”） -> 不带无关历史图，避免干扰回答与触发审核
    """
    if not img_metas:
        return [], ""

    clean = (typed_text or "").strip()
    # 剥离仅剩唤醒词的纯呼唤（如 "@喵喵" / "小橘"）
    stripped_wake = re.sub(r"^(?:@?\s*(?:小橘|阿橘|橘宝|猫猫|喵喵)[,，。!！?？\s]*)+$", "", clean).strip()

    if not stripped_wake or _CONTEXT_IMAGE_REF_RE.search(clean):
        return [m["url"] for m in img_metas if m.get("url")], "explicit_ref"

    uid_str = str(user_id) if user_id is not None else ""
    now = now_ts if now_ts > 0 else time.time()
    same_user_recent = [
        m["url"]
        for m in img_metas
        if m.get("url")
        and m.get("user_id") == uid_str
        and m.get("time", 0.0) > 0
        and (now - float(m["time"])) <= 90.0
    ]
    if same_user_recent:
        return same_user_recent, "same_sender_recent"

    return [], "independent_query"


async def _send_ack_emoji(ws, message_id) -> None:
    """群聊触发后异步给原消息贴上已收到表情回应 (如 👌 128076)，不阻塞主回复流程"""
    try:
        resp = await call_api(
            ws,
            "set_msg_emoji_like",
            {"message_id": message_id, "emoji_id": str(ACK_EMOJI_ID), "set": True},
            timeout=3.0,
        )
        if resp and resp.get("status") != "ok":
            print(f"[-] 贴表情回应未成功: {resp.get('wording') or resp.get('message')}")
    except Exception as e:
        print(f"[-] 贴表情回应异常: {e}")


async def process_message_event(ws, event: Dict[str, Any]):
    """处理 OneBot message 消息事件"""
    user_id = event.get("user_id")
    if str(user_id) == str(BOT_QQ):
        return

    # ---------- 黑名单拦截 (彻底防止 Bot 回声死循环与恶意刷屏) ----------
    if blacklist_manager.is_blocked(str(user_id)):
        return

    msg_type = event.get("message_type")
    # ---------- 陌生人私聊速率限制保护（一分钟 5 条） ----------
    if msg_type == "private":
        user_id_str = str(user_id)
        await ensure_friend_list_cached(ws)
        is_friend = (user_id_str in cached_friend_ids) or (user_id_str == str(BOT_QQ))
        allowed, notice = dm_limiter.check_and_record(user_id_str, is_friend=is_friend)
        if not allowed:
            print(f"[-] 触发陌生人私聊限速拦截: QQ={user_id_str}")
            await ws_send(ws, {
                "action": "send_private_msg",
                "params": {"user_id": user_id, "message": notice}
            })
            return

    message_segments = event.get("message", [])
    raw_text = event.get("raw_message", "").strip()
    sender = event.get("sender", {}).get("card") or event.get("sender", {}).get("nickname") or "群友"

    typed_text_parts = []     # 用户真实输入的纯文字 (用于唤醒词与指令判定)
    context_text_parts = []   # 包含表情包摘要与面部表情的语义上下文 (供模型理解)
    image_urls = []
    forward_ids = []
    inline_forwards = []
    reply_ids = []
    pending_image_files = []   # 需要经 get_image 换成直链的 file 字段
    pending_records = []       # 当前消息中的语音分段 (file, url)

    if isinstance(message_segments, list):
        for seg in message_segments:
            if not isinstance(seg, dict): continue
            seg_type = seg.get("type")
            seg_data = seg.get("data", {}) or {}
            if seg_type == "text":
                t = seg_data.get("text", "")
                typed_text_parts.append(t)
                context_text_parts.append(t)
            elif seg_type == "face":
                fid = str(seg_data.get("id", ""))
                decoded_face = decode_qq_face(fid)
                context_text_parts.append(decoded_face)
            elif seg_type in ["image", "mface", "marketface", "bface"]:
                url = seg_data.get("url") or ""
                file_v = seg_data.get("file") or ""
                summary = seg_data.get("summary") or seg_data.get("text") or ""
                # 严禁将图片自带的 summary (如 QQ 自动标注的 "喵喵"、"猫猫") 混入 typed_text！
                if summary:
                    clean_s = summary.strip().strip("[]")
                    if clean_s: context_text_parts.append(f"[{clean_s}]")
                if isinstance(url, str) and url.startswith("http"):
                    clean_u = html.unescape(url).strip()
                    if clean_u not in image_urls: image_urls.append(clean_u)
                elif file_v and isinstance(file_v, str):
                    if file_v.startswith("http"):
                        clean_u = html.unescape(file_v).strip()
                        if clean_u not in image_urls: image_urls.append(clean_u)
                    else:
                        pending_image_files.append(file_v)
            elif seg_type == "record":
                rec_f = str(seg_data.get("file") or "").strip()
                rec_u = str(seg_data.get("url") or "").strip()
                if (rec_f or rec_u) and (rec_f, rec_u) not in pending_records:
                    pending_records.append((rec_f, rec_u))
            elif seg_type == "forward":
                fid = str(seg_data.get("id") or "").strip()
                sub_content = seg_data.get("content")
                if isinstance(sub_content, list) and sub_content:
                    inline_forwards.append((fid, sub_content))
                elif fid and fid not in forward_ids:
                    forward_ids.append(fid)
            elif seg_type == "reply":
                rid = str(seg_data.get("id") or "").strip()
                if rid and rid not in reply_ids:
                    reply_ids.append(rid)
            elif seg_type == "json":
                card_txt = parse_json_card(seg_data.get("data"))
                if card_txt:
                    context_text_parts.append(card_txt)
            elif seg_type == "xml":
                card_txt = parse_xml_card(seg_data.get("data"))
                if card_txt:
                    context_text_parts.append(card_txt)

    # 提取 CQ 码兜底
    if raw_text:
        for m in re.finditer(r"\[CQ:face,id=(\d+)\]", raw_text):
            context_text_parts.append(decode_qq_face(m.group(1)))
        for m in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*url=([^,\]]+)", raw_text):
            clean_u = html.unescape(m.group(1)).strip()
            if clean_u not in image_urls: image_urls.append(clean_u)
        for m in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*file=([^,\]]+)", raw_text):
            f_val = m.group(1).strip()
            if not f_val.startswith("http") and not any(f_val in u for u in image_urls):
                pending_image_files.append(f_val)
        for m in re.finditer(r"\[CQ:record,[^\]]+\]", raw_text):
            cq_seg = m.group(0)
            f_m = re.search(r"file=([^,\]]+)", cq_seg)
            u_m = re.search(r"url=([^,\]]+)", cq_seg)
            rec_f = html.unescape(f_m.group(1)).strip() if f_m else ""
            rec_u = html.unescape(u_m.group(1)).strip() if u_m else ""
            if (rec_f or rec_u) and (rec_f, rec_u) not in pending_records:
                pending_records.append((rec_f, rec_u))
        inline_fids = {fid for fid, _ in inline_forwards if fid}
        for m in re.finditer(r"\[CQ:forward,id=([^,\]]+)\]", raw_text):
            fid = m.group(1).strip()
            if fid and fid not in forward_ids and fid not in inline_fids:
                forward_ids.append(fid)
        for m in re.finditer(r"\[CQ:reply,id=([^,\]]+)\]", raw_text):
            rid = m.group(1).strip()
            if rid and rid not in reply_ids:
                reply_ids.append(rid)

    # typed_text: 严格仅限用户敲键盘打出来的文字，杜绝一切图片 summary 伪造唤醒！
    typed_text = "".join(typed_text_parts).strip()
    if not typed_text and raw_text:
        typed_text = re.sub(r"\[CQ:[^]]+\]", "", raw_text).strip()

    # user_text: 传递给模型上下文的完整说明
    user_text = "".join(context_text_parts).strip()
    if not user_text:
        user_text = typed_text

    group_id = event.get("group_id")

    # ---------- 指令系统拦截 (0 Token 毫秒级直接响应) ----------
    intercepted = await handle_admin_or_help(
        ws,
        typed_text or user_text,
        user_id,
        group_id,
        msg_type,
        event_images=image_urls,
        pending_image_files=pending_image_files,
        reply_ids=reply_ids,
    )
    if intercepted:
        if msg_type == "group" and group_id:
            record_group_bot_activity(group_id, awaiting_human=True)
        return

    # ---------- 唤醒词与触发判定 ----------
    is_triggered = False
    if msg_type == "private":
        is_triggered = True
    elif msg_type == "group":
        record_recent_group_message(event)
        record_group_human_activity(group_id)
        is_at = False
        if isinstance(message_segments, list):
            for s in message_segments:
                if isinstance(s, dict) and s.get("type") == "at" and str(s.get("data", {}).get("qq")) == str(BOT_QQ):
                    is_at = True
                    break
        if not is_at and raw_text and f"[CQ:at,qq={BOT_QQ}]" in raw_text:
            is_at = True

        # 1. 专属名字唤醒词：严格根据用户真实敲字 (typed_text) 判定，杜绝图片 summary 误触发！
        direct_keywords = ["小橘", "阿橘", "橘宝", "猫猫", "喵喵"]
        has_direct_keyword = any(kw in typed_text for kw in direct_keywords)

        # 2. 「鱼」关键词概率唤醒 —— 已停用 (节约 LLM 额度，避免闲聊随机唤起烧 token)
        fish_triggered = False

        # 仅「@ 机器人」或「专属名字唤醒词」才响应
        if is_at or has_direct_keyword:
            is_triggered = True

    if not is_triggered:
        return

    # 群聊确认唤醒后立即异步贴上 👌 表情回应（告知群友已收到正在思考，不阻塞主流程）
    if msg_type == "group" and ACK_EMOJI_ENABLED and ACK_EMOJI_ID and event.get("message_id") is not None:
        asyncio.create_task(_send_ack_emoji(ws, event.get("message_id")))

    # 仅在确认唤醒后再解析图片 file -> 直链，避免大群普通表情包刷屏触发无谓 get_image RPC
    if pending_image_files:
        await _collect_images(ws, pending_image_files, image_urls)

    # 展开合并转发与引用
    extra_context_lines = []
    for fid, sub_content in inline_forwards:
        f_lines, f_imgs = await parse_forward_nodes(ws, sub_content, depth=0, max_depth=3, root_forward_id=fid or None)
        if f_lines:
            extra_context_lines.append("【合并转发内容】:\n" + "\n".join(f_lines))
        for u in f_imgs:
            if u not in image_urls: image_urls.append(u)
        if not f_lines and not f_imgs and fid:
            f_txt, f_imgs = await get_forward_content(ws, fid)
            if f_txt: extra_context_lines.append(f_txt)
            for u in f_imgs:
                if u not in image_urls: image_urls.append(u)

    for fid in forward_ids:
        f_txt, f_imgs = await get_forward_content(ws, fid)
        if f_txt: extra_context_lines.append(f_txt)
        for u in f_imgs:
            if u not in image_urls: image_urls.append(u)

    for rid in reply_ids:
        r_txt, r_imgs = await get_msg_content(ws, rid)
        if r_txt: extra_context_lines.append(f"【引用的消息】: {r_txt}")
        for u in r_imgs:
            if u not in image_urls: image_urls.append(u)

    # 仅在确认唤醒后才转写当前消息携带的语音 (防止未触发的大群刷屏语音消耗算力)
    direct_voice_transcribed = False
    for rec_f, rec_u in pending_records[:3]:
        rec_txt = await resolve_and_transcribe_record(
            ws, rec_f, rec_u, message_id=event.get("message_id")
        )
        if rec_txt:
            direct_voice_transcribed = True
            extra_context_lines.append(f"【语音消息（已转文字）】: {rec_txt}")
        else:
            extra_context_lines.append("【语音消息】: （发送了语音，但未能识别出清晰文字）")

    # 群聊场景下若群友明确要求听一下刚才的语音且未直接引用/附带语音，则自动回溯最近一条语音转写
    if (
        msg_type == "group"
        and group_id
        and not direct_voice_transcribed
        and not reply_ids
        and re.search(r"(语音|听听|听一下|听一听|说的啥|说了啥|讲的啥|讲了啥|转文字|帮我听)", typed_text or "")
    ):
        recent_rec = await find_recent_group_record(ws, group_id, current_msg_id=event.get("message_id"))
        if recent_rec:
            rec_sender, rec_f, rec_u, rec_mid = recent_rec
            rec_txt = await resolve_and_transcribe_record(ws, rec_f, rec_u, message_id=rec_mid)
            if rec_txt:
                extra_context_lines.append(f"【群聊最近一条语音消息（已转文字）】: {rec_sender}: {rec_txt}")
            else:
                extra_context_lines.append(f"【群聊最近一条语音消息】: {rec_sender} 发了语音，但未能识别出文字")

    full_user_msg = "\n".join(extra_context_lines + ([user_text] if user_text else []))
    if not full_user_msg and not image_urls:
        full_user_msg = "在吗喵？"
    elif not full_user_msg and image_urls:
        full_user_msg = "（发了张图片/表情包）"

    # 上下文提取与模型会话
    if msg_type == "group":
        if GROUP_SESSION_MODE == "user":
            session_key = f"group_{group_id}_user_{user_id}"
        else:
            session_key = f"group_{group_id}"
        recent_ctx, context_image_metas = await fetch_recent_group_context(
            ws, group_id, event.get("message_id"), limit=GROUP_CONTEXT_LIMIT, return_image_meta=True
        )
        # 若用户明确引用了无图消息（例如引用纯文本或 B站/网页分享卡片），不再硬塞更早的不相关群聊表情包干扰视觉
        if not image_urls and not reply_ids and context_image_metas:
            selected_imgs, reason = _select_context_images(typed_text, user_id, context_image_metas)
            if selected_imgs:
                print(f"[*] 当前消息无图，按条件回溯 ({reason}) 补充 {len(selected_imgs)} 张群聊图片供视觉分析")
                image_urls.extend(selected_imgs)
            else:
                print(f"[*] 判定为独立提问 ({reason})，跳过无关群聊历史图片 ({len(context_image_metas)} 张)")
    else:
        session_key = f"private_{user_id}"
        recent_ctx = ""

    print(f"[*] 正在生成回复: 来源={session_key}, 用户={sender}")
    # 同一会话内串行执行, 保证连发消息时历史上下文与回复顺序一致
    async with _get_session_lock(session_key):
        reply, gen_img, gen_voice = await ask_llm(
            session_key, sender, full_user_msg, image_urls, recent_ctx, user_id=str(user_id)
        )

    if msg_type == "group" and group_id and (reply or gen_img or gen_voice):
        record_group_bot_activity(group_id, awaiting_human=True)

    if reply or gen_img:
        clean_reply = clean_markdown_for_qq(reply) if reply else ""
        
        # 判定是否需要触发长回复折叠 (超过设定字符数或行数自动收起到合并转发一条聊天记录)
        is_long_reply = (
            FORWARD_FOLD_ENABLED and clean_reply and
            (len(clean_reply) >= FORWARD_FOLD_THRESHOLD or len(clean_reply.splitlines()) >= FORWARD_FOLD_LINES)
        )

        sent_via_forward = False
        # 防御性解包：确保 gen_img 必定为合法纯正 Base64 字符串
        if gen_img:
            if isinstance(gen_img, (list, tuple)) and gen_img:
                gen_img = gen_img[0]
            elif isinstance(gen_img, str) and gen_img.startswith("["):
                try:
                    parsed = json.loads(gen_img)
                    if isinstance(parsed, list) and parsed:
                        gen_img = parsed[0]
                except Exception:
                    pass

        if is_long_reply:
            print(f"[*] 检测到长文本回复 (长度: {len(clean_reply)} 字, {len(clean_reply.splitlines())} 行)，自动折叠打包为合并转发...")
            # 1. 先发送简短引用提示
            prompt_msg = []
            orig_msg_id = event.get("message_id")
            if orig_msg_id:
                prompt_msg.append({"type": "reply", "data": {"id": str(orig_msg_id)}})
            prompt_msg.append({"type": "text", "data": {"text": "内容放在下面的聊天记录里啦~ 🐾"}})
            
            prompt_payload = {
                "action": "send_group_msg" if msg_type == "group" else "send_private_msg",
                "params": {
                    ("group_id" if msg_type == "group" else "user_id"): (group_id if msg_type == "group" else user_id),
                    "message": prompt_msg
                }
            }
            await ws_send(ws, prompt_payload)

            # 2. 发送合并转发卡片节点
            node_content = [{"type": "text", "data": {"text": clean_reply}}]
            if gen_img:
                print(f"[+] 正在将生成的 SVG 渲染图片放入合并转发 (Base64 大小: {len(gen_img)})")
                node_content.append({"type": "image", "data": {"file": f"base64://{gen_img}"}})

            forward_nodes = [
                {
                    "type": "node",
                    "data": {
                        "name": "小橘",
                        "uin": str(BOT_QQ),
                        "content": node_content
                    }
                }
            ]
            fwd_action = "send_group_forward_msg" if msg_type == "group" else "send_private_forward_msg"
            fwd_params = {
                ("group_id" if msg_type == "group" else "user_id"): (group_id if msg_type == "group" else user_id),
                "messages": forward_nodes
            }
            # 超时设为 25.0 秒，给大体积图片和企鹅后台云同步留足充分时间
            fwd_resp = await call_api(ws, fwd_action, fwd_params, timeout=25.0)
            if fwd_resp and fwd_resp.get("status") == "ok":
                sent_via_forward = True
                print(f"[+] 合并转发长回复下发成功！")
            elif fwd_resp is None:
                # 核心防重复机制：若接口仅是等待回包超时，底层 OneBot 实际上已将长文本和图包排队上云并下发
                # 严禁再次回退发送全量原始文本，彻底杜绝聊天界面出现【合并转发 + 全量长文】的双重刷屏 Bug！
                print(f"[*] 合并转发已提交底层协议栈处理 (等待回包超时)，标记为已接管，避免重复吐字。")
                sent_via_forward = True
            else:
                print(f"[-] 合并转发接口明确返回失败 ({fwd_resp.get('message')})，回退直接消息发送")

        if not sent_via_forward:
            out_msg = []
            if clean_reply:
                out_msg.append({"type": "text", "data": {"text": clean_reply}})
            if gen_img:
                print(f"[+] 正在向 QQ 下发生成的 SVG 渲染图片 (Base64 大小: {len(gen_img)})")
                out_msg.append({"type": "image", "data": {"file": f"base64://{gen_img}"}})
            if msg_type == "group":
                payload = {
                    "action": "send_group_msg",
                    "params": {"group_id": group_id, "message": out_msg}
                }
            else:
                payload = {
                    "action": "send_private_msg",
                    "params": {"user_id": user_id, "message": out_msg}
                }
            await ws_send(ws, payload)

    if gen_voice:
        # 兼容本地音频文件路径(如点歌MP3)与纯 Base64 编码(如海螺TTS)
        if isinstance(gen_voice, str) and (gen_voice.startswith("/") or os.path.exists(gen_voice)):
            audio_file_uri = gen_voice
            print(f"[+] 正在向 QQ 下发点歌原声音频语音气泡: {audio_file_uri}")
        else:
            audio_file_uri = f"base64://{gen_voice}"
            print(f"[+] 正在向 QQ 下发海螺 AI 原声语音气泡 (大小: {len(gen_voice)})")

        voice_action = "send_group_msg" if msg_type == "group" else "send_private_msg"
        voice_params = {
            ("group_id" if msg_type == "group" else "user_id"): (group_id if msg_type == "group" else user_id),
            "message": [{"type": "record", "data": {"file": audio_file_uri}}]
        }
        await asyncio.sleep(0.3)
        v_resp = await call_api(ws, voice_action, voice_params, timeout=30.0)
        if v_resp and v_resp.get("status") == "ok":
            print("[+] 语音/点歌气泡下发成功！")
        elif v_resp is None:
            print("[*] 语音/点歌气泡已提交协议端处理（等待回包超时，不重发避免刷屏）。")
        else:
            err_detail = v_resp.get("wording") or v_resp.get("message") or f"retcode={v_resp.get('retcode')}"
            print(f"[-] 语音/点歌气泡下发失败: {err_detail}")
            await ws_send(ws, {
                "action": voice_action,
                "params": {
                    ("group_id" if msg_type == "group" else "user_id"): (group_id if msg_type == "group" else user_id),
                    "message": [{"type": "text", "data": {"text": f"喵呜~ 刚才语音/点歌没发出去：{err_detail}"}}]
                }
            })

async def process_notice_event(ws, event: Dict[str, Any]):
    """处理 OneBot notice 通知事件 (戳一戳/拍一拍)"""
    if event.get("sub_type") == "poke":
        target_id = event.get("target_id")
        user_id = event.get("user_id")
        if blacklist_manager.is_blocked(str(user_id)):
            return
        group_id = event.get("group_id")
        if str(target_id) == str(BOT_QQ) and str(user_id) != str(BOT_QQ):
            reactions = [
                "喵呜！谁在戳阿橘的肚皮！(爪子拍飞)",
                "呼噜噜...戳我干嘛喵？有小鱼干吃吗？",
                "（伸了个懒腰翻了个身）摸摸头可以，戳戳不行喵！",
                "甩甩尾巴啪叽拍在你的手上喵~ 别捣乱啦！"
            ]
            chosen = random.choice(reactions)
            if group_id:
                await ws_send(ws, {
                    "action": "send_group_msg",
                    "params": {
                        "group_id": group_id,
                        "message": [
                            {"type": "at", "data": {"qq": str(user_id)}},
                            {"type": "text", "data": {"text": " " + chosen}}
                        ]
                    }
                })

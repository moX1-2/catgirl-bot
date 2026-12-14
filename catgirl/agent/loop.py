# -*- coding: utf-8 -*-
"""
Agent 决策主循环
包含多模态视觉处理、多轮自反思工具调用、SVG 视觉回显与优雅错误自愈兜底
"""

import os
import html
import re
import json
import asyncio
from typing import Optional, List, Tuple

from ..config import (
    MODEL_NAME,
    LLM_MAX_TOKENS,
    MAX_IMAGES_PER_TURN,
    MAX_HISTORY_TURNS,
    IMAGE_GEN_ENABLED,
    IMAGE_GEN_MAX_REF_IMAGES,
    BILIBILI_VIDEO_ENABLED,
    AGENT_MAX_TOOL_ROUNDS,
)
from ..limiter import workspace_auth, image_limiter
from ..prompts import build_system_prompt
from ..clock import get_utc8_wall_clock
from .client import get_llm_client
from .history import get_session_history, append_to_history
from ..tools.definitions import (
    TAVILY_TOOL_DEFINITION,
    DRAW_SVG_TOOL_DEFINITION,
    GENERATE_IMAGE_TOOL_DEFINITION,
    SEND_VOICE_TOOL_DEFINITION,
    WORKSPACE_RUN_TOOL_DEFINITION,
    WORKSPACE_WRITE_TOOL_DEFINITION,
    WORKSPACE_READ_TOOL_DEFINITION,
    WORKSPACE_LIST_TOOL_DEFINITION,
    FETCH_WEB_PAGE_TOOL_DEFINITION,
    SEARCH_MUSIC_CANDIDATES_TOOL_DEFINITION,
    PLAY_MUSIC_TOOL_DEFINITION,
    ANALYZE_BILIBILI_VIDEO_TOOL_DEFINITION
)
from ..tools.tavily import perform_tavily_search
from ..tools.svg import render_svg_to_png_base64
from ..tools.tts import generate_speech
from ..tools.paint import generate_image_minimax, make_review_thumbnail_b64
from ..tools.fetch import fetch_web_page_content
from ..tools.music import search_and_download_music, search_candidates_tool
from ..tools.video import analyze_bilibili_video
from ..workspace import workspace_manager
from ..tools.image import fetch_image_as_base64, is_image_rejection_error, strip_rejected_image_part


BASE_AGENT_TOOLS = [
    TAVILY_TOOL_DEFINITION,
    FETCH_WEB_PAGE_TOOL_DEFINITION,
    DRAW_SVG_TOOL_DEFINITION,
    SEND_VOICE_TOOL_DEFINITION,
    SEARCH_MUSIC_CANDIDATES_TOOL_DEFINITION,
    PLAY_MUSIC_TOOL_DEFINITION,
]

if BILIBILI_VIDEO_ENABLED:
    BASE_AGENT_TOOLS.insert(2, ANALYZE_BILIBILI_VIDEO_TOOL_DEFINITION)

# AI 生图工具仅在引擎可用时暴露给模型, 避免对已下线的工具发起无效调用
if IMAGE_GEN_ENABLED:
    BASE_AGENT_TOOLS.append(GENERATE_IMAGE_TOOL_DEFINITION)

WORKSPACE_TOOLS = [
    WORKSPACE_RUN_TOOL_DEFINITION,
    WORKSPACE_WRITE_TOOL_DEFINITION,
    WORKSPACE_READ_TOOL_DEFINITION,
    WORKSPACE_LIST_TOOL_DEFINITION,
]

ALL_AGENT_TOOLS = BASE_AGENT_TOOLS + WORKSPACE_TOOLS


async def ask_llm(
    session_key: str,
    sender_name: str,
    user_msg: str,
    image_urls: Optional[List[str]] = None,
    recent_context: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Tuple[str, Optional[str], Optional[str]]:
    """
    自主 Agent 决策与自反思主流程。
    返回: (reply_text, generated_svg_png_b64, generated_voice_b64)
    若发生不可逆异常，返回萌系友好兜底文案，绝不静默失联。
    """
    client = get_llm_client()
    history_messages = get_session_history(session_key)
    can_use_workspace = bool(user_id and workspace_auth.is_authorized(str(user_id)))
    active_tools = ALL_AGENT_TOOLS if can_use_workspace else BASE_AGENT_TOOLS

    # System Prompt 保持纯静态以最大化命中 KV Prefix Cache；墙钟时间放在当前用户消息末尾
    system_content = build_system_prompt(IMAGE_GEN_ENABLED, BILIBILI_VIDEO_ENABLED)
    messages_to_send = [{"role": "system", "content": system_content}]
    messages_to_send.extend(history_messages)

    current_text = f"{sender_name}: {user_msg}" if user_msg else f"{sender_name}: 发了张图"
    wall_clock = get_utc8_wall_clock()
    if recent_context:
        prompt_text = f"{recent_context}\n\n【当前消息】\n{current_text}\n\n{wall_clock}"
    else:
        prompt_text = f"{current_text}\n\n{wall_clock}"

    # 多模态图片并发预加载与 Base64 高保真优化
    valid_images = []
    if image_urls:
        target_urls = [html.unescape(u).strip() for u in image_urls[:MAX_IMAGES_PER_TURN] if u]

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
        print(f"[*] 成功装载多模态视觉输入: {len(valid_images)} / {len(target_urls)} 张 (并发 Base64)")

    if valid_images:
        content_parts = [{"type": "text", "text": prompt_text}]
        for img_idx, img_entry in enumerate(valid_images, 1):
            content_parts.append({"type": "text", "text": f"[输入图 {img_idx}]"})
            content_parts.append({"type": "image_url", "image_url": {"url": img_entry}})
        messages_to_send.append({"role": "user", "content": content_parts})
    else:
        messages_to_send.append({"role": "user", "content": prompt_text})

    try:
        # 第一轮决策推演（内置失效图链 404 与审核拦截 1026 精准剔图/纯文本降级自愈）
        response = None
        for _img_attempt in range(4):
            try:
                response = await client.chat.completions.create(
                    model=MODEL_NAME,
                    messages=messages_to_send,
                    tools=active_tools,
                    tool_choice="auto",
                    max_tokens=LLM_MAX_TOKENS,
                    temperature=0.85,
                )
                break
            except Exception as e_first:
                if valid_images and is_image_rejection_error(e_first):
                    cur_content = messages_to_send[-1].get("content")
                    trimmed = strip_rejected_image_part(cur_content, e_first) if _img_attempt < 3 else None
                    if trimmed is not None:
                        print(f"[-] 检测到单张图片被拒/敏感，精准剔除后保留其余图片重试: {e_first}")
                        messages_to_send[-1] = {"role": "user", "content": trimmed}
                        valid_images = [
                            p["image_url"]["url"]
                            for p in trimmed
                            if isinstance(p, dict) and p.get("type") == "image_url"
                        ]
                        continue
                    print(f"[-] 检测到失效或敏感图片，自动降级为纯文本重试: {e_first}")
                    messages_to_send[-1] = {"role": "user", "content": prompt_text}
                    valid_images = []
                    continue
                raise e_first
        current_msg = response.choices[0].message

        generated_svg_b64 = None
        generated_voice_b64 = None
        turn_gen_count = 0
        turn_revise_count = 0
        reply = ""

        max_rounds = max(1, AGENT_MAX_TOOL_ROUNDS)
        for step in range(max_rounds):
            if not current_msg.tool_calls:
                reply = (current_msg.content or "").strip()
                print(f"[*] Agent 自主决定收敛完成 (轮次 {step})，正在组织最终回复...")
                break

            print(f"[*] Agent 自主循环 (轮次 {step+1}/{max_rounds}): 触发 {len(current_msg.tool_calls)} 个工具调用")
            messages_to_send.append(current_msg)

            for tc in current_msg.tool_calls:
                fn_name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments)
                except Exception:
                    args = {}

                if fn_name == "tavily_search":
                    q = args.get("query", "") if isinstance(args, dict) else str(tc.function.arguments)
                    print(f"[*] 执行 Tavily 联网检索 (轮次 {step+1}): {q}")
                    search_res = await perform_tavily_search(q)
                    messages_to_send.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": search_res
                    })
                elif fn_name == "send_voice":
                    v_text = args.get("text", "")
                    v_voice = args.get("voice", "tianmei")
                    print(f"[*] 执行海螺 AI (MiniMax) 语音合成 (轮次 {step+1}): {v_text[:30]} ({v_voice})")
                    v_b64, v_err = await generate_speech(v_text, voice_name=v_voice)
                    if v_b64:
                        generated_voice_b64 = v_b64
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"语音已生成完毕并准备作为 QQ 语音气泡发送给用户喵！"
                        })
                    else:
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"语音合成未成功: {v_err}"
                        })
                elif fn_name == "fetch_web_page":
                    w_url = args.get("url", "")
                    print(f"[*] 执行网页深度抓取与阅读 (轮次 {step+1}): {w_url[:60]}")
                    page_content = await fetch_web_page_content(w_url)
                    messages_to_send.append({"role": "tool", "tool_call_id": tc.id, "content": page_content})
                elif fn_name == "search_music_candidates":
                    s_kw = args.get("keyword", "") if isinstance(args, dict) else str(args)
                    print(f"[*] 执行曲库多候选透视检索与副歌起唱探测 (轮次 {step+1}): {s_kw}")
                    cands_text = await search_candidates_tool(s_kw, limit=5)
                    messages_to_send.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": cands_text
                    })
                elif fn_name == "analyze_bilibili_video":
                    v_url = args.get("url", "") if isinstance(args, dict) else str(args)
                    v_title = args.get("title", "") if isinstance(args, dict) else ""
                    v_uploader = args.get("uploader", "") if isinstance(args, dict) else ""
                    v_focus = args.get("focus_prompt", "") if isinstance(args, dict) else None
                    print(f"[*] 执行 B站 视频多模态逐秒视觉深度解析 (轮次 {step+1}): url={v_url!r}, title={v_title[:25]!r}, up={v_uploader!r}")
                    v_res = await analyze_bilibili_video(
                        v_url, focus_prompt=v_focus, title=v_title, uploader=v_uploader
                    )
                    messages_to_send.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": v_res
                    })
                elif fn_name == "play_music":
                    m_kw = args.get("keyword", "") if isinstance(args, dict) else ""
                    m_id = args.get("music_id", "") if isinstance(args, dict) else ""
                    if not m_kw and not m_id and not isinstance(args, dict):
                        m_kw = str(args)
                    print(f"[*] 执行点歌高清母带下载与下发 (轮次 {step+1}): id={m_id}, kw={m_kw}")
                    m_path, m_meta, m_err = await search_and_download_music(keyword=m_kw, music_id=m_id)
                    if m_path:
                        generated_voice_b64 = m_path
                        title_info = f"《{m_meta.get('title', m_kw)}》 - {m_meta.get('artist', '')}" if m_meta else (m_kw or m_id)
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"已成功锁定并下载 {title_info} 的高清母带音频，已挂载为原生语音气泡直接发给用户喵！请在回复中明确告知用户已为其播放此版本。"
                        })
                    else:
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"未能下载该版本的可用音源: {m_err}"
                        })
                elif fn_name == "generate_image":
                    if not IMAGE_GEN_ENABLED:
                        print("[-] 收到 generate_image 调用，但生图引擎已下线，返回降级提示")
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "AI 生图引擎当前下线维护中，此工具不可用。请改用 draw_svg 绘制矢量示意图，或告知用户暂时只能出矢量图。"
                        })
                        continue

                    args_dict = args if isinstance(args, dict) else {"prompt": str(tc.function.arguments)}
                    # 若本轮已经正常生过 1 张图，后续再次调用自动判定为重修（强制受 1次/轮 与 5次/天 上限管控）
                    is_rev = bool(args_dict.get("is_revision")) or (turn_gen_count >= 1)
                    if is_rev and turn_revise_count >= 1:
                        print("[-] 本轮已达重修次数上限 (1次/轮)，拦截多余调用")
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "本轮已使用过 1 次重修机会（每轮最多重修 1 次），请直接基于当前已生成的图片向用户回复，不要再调用 generate_image。"
                        })
                        continue

                    ref_images: List[str] = []
                    edit_last = bool(args_dict.get("edit_last_generated"))
                    if is_rev and edit_last and generated_svg_b64:
                        ref_images.append(f"data:image/jpeg;base64,{generated_svg_b64}")

                    raw_indices = args_dict.get("reference_image_indices") or []
                    if isinstance(raw_indices, list) and valid_images:
                        for idx_val in raw_indices:
                            try:
                                idx_int = int(idx_val)
                            except Exception:
                                continue
                            if 1 <= idx_int <= len(valid_images):
                                img_u = valid_images[idx_int - 1]
                                if img_u not in ref_images:
                                    ref_images.append(img_u)

                    raw_urls = args_dict.get("reference_image_urls") or []
                    if isinstance(raw_urls, list):
                        for u in raw_urls:
                            if isinstance(u, str) and u.strip() and u.strip() not in ref_images:
                                ref_images.append(u.strip())

                    legacy_ref = args_dict.get("reference_image_url")
                    if isinstance(legacy_ref, str) and legacy_ref.strip() and legacy_ref.strip() not in ref_images:
                        ref_images.append(legacy_ref.strip())

                    ref_images = ref_images[:max(1, int(IMAGE_GEN_MAX_REF_IMAGES))]
                    ar_val = str(args_dict.get("aspect_ratio") or "auto").strip()
                    prompt_arg = args_dict.get("prompt") or args_dict

                    print(f"[*] 执行 AI 绘画引擎 (轮次 {step+1}, revise={is_rev}, refs={len(ref_images)}, ratio={ar_val})")
                    b64_img, gen_info, err_msg = await generate_image_minimax(
                        prompt=prompt_arg,
                        reference_images=ref_images,
                        aspect_ratio=ar_val,
                        user_id=str(user_id) if user_id else None,
                        is_revision=is_rev,
                    )

                    if b64_img:
                        generated_svg_b64 = b64_img
                        if is_rev:
                            turn_revise_count += 1
                        else:
                            turn_gen_count += 1

                        # 仅对拥有工作区权限的用户落盘归档，避免普通用户写入临时目录
                        if can_use_workspace:
                            try:
                                ws_dir = workspace_manager.get_workspace_path(session_key, create=True)
                                fname = "generated_revised.jpg" if is_rev else "generated_1.jpg"
                                cand_path = os.path.join(ws_dir, fname)
                                import base64 as b64_mod
                                with open(cand_path, "wb") as f_cand:
                                    f_cand.write(b64_mod.b64decode(b64_img))
                            except Exception as e_ws:
                                print(f"[-] 生成画作写入工作区异常: {e_ws}")

                        size_str = gen_info.get("size") or gen_info.get("area", "2K")
                        quota_str = gen_info.get("quota_text", "")
                        revised_p = gen_info.get("revised_prompt", "")
                        tool_summary = f"已生成 {size_str} 高清图像（{quota_str}）。"
                        if revised_p:
                            tool_summary += f"\n画面解析摘要: {revised_p[:240]}"

                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": tool_summary
                        })

                        thumb_b64 = await make_review_thumbnail_b64(b64_img, max_side=1024)
                        can_still_revise = (turn_revise_count == 0) and image_limiter.can_revise(str(user_id) if user_id else None)
                        if can_still_revise:
                            review_hint = (
                                "【视觉回显自检】这是你刚才画出来的预览图喵（最终发送给群友的会是 2K 高清原图）。\n"
                                "请审视画面是否符合要求：\n"
                                "- 若整体自然贴题，请直接输出轻松自然的文字回复（勿再调用 generate_image，珍惜每日额度）；\n"
                                "- 仅当存在明显肢体畸形、严重错字或大幅偏离要求时，允许重修 1 次（调用 generate_image 并设 is_revision=true；局部修补设 edit_last_generated=true，彻底重绘构图设 false）。"
                            )
                        else:
                            review_hint = (
                                "【视觉回显确认（最终稿）】这是本轮的最终定稿预览图（最终会下发 2K 高清原图；本轮或今日重修次数已用完，严禁再次调用 generate_image），请直接结合画面内容向用户回复喵~"
                            )

                        messages_to_send.append({
                            "role": "user",
                            "content": [
                                {"type": "text", "text": review_hint},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{thumb_b64}"}}
                            ]
                        })
                    else:
                        print(f"[-] AI 绘图未能生成: {err_msg}")
                        keep_note = "（放心，上一版成功生成的图片依然会正常发送给用户喵。）" if generated_svg_b64 else ""
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"AI 绘画未能生成: {err_msg}{keep_note} 请向用户坦诚说明情况，或视情况改用 draw_svg 绘制矢量示意图。"
                        })
                elif fn_name in ("workspace_run", "workspace_write", "workspace_read", "workspace_list"):
                    if not can_use_workspace:
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "权限不足：当前账号未被授权使用沙箱工作区（可请管理员通过 /ws allow <QQ> 授权）喵。"
                        })
                        continue
                    if fn_name == "workspace_run":
                        cmd = args.get("command", "")
                        print(f"[*] 执行沙箱命令 (轮次 {step+1}): {cmd[:50]}")
                        code_ret, out_str, err_str = await asyncio.to_thread(
                            workspace_manager.run_command, session_key, cmd
                        )
                        res_text = f"退出码: {code_ret}\n标准输出:\n{out_str or '(无输出)'}\n标准错误:\n{err_str or '(无错误)'}"
                        messages_to_send.append({"role": "tool", "tool_call_id": tc.id, "content": res_text})
                    elif fn_name == "workspace_write":
                        fname = args.get("filename", "")
                        fcontent = args.get("content", "")
                        print(f"[*] 写入沙箱文件 (轮次 {step+1}): {fname} ({len(fcontent)} 字符)")
                        ok, msg_res = workspace_manager.write_file(session_key, fname, fcontent)
                        messages_to_send.append({"role": "tool", "tool_call_id": tc.id, "content": msg_res})
                    elif fn_name == "workspace_read":
                        fname = args.get("filename", "")
                        print(f"[*] 读取沙箱文件 (轮次 {step+1}): {fname}")
                        ok, msg_res = workspace_manager.read_file(session_key, fname)
                        messages_to_send.append({"role": "tool", "tool_call_id": tc.id, "content": msg_res})
                    elif fn_name == "workspace_list":
                        print(f"[*] 查看沙箱文件清单 (轮次 {step+1})")
                        items = workspace_manager.list_files(session_key)
                        res_content = json.dumps(items, ensure_ascii=False) if items else "沙箱工作区当前为空。"
                        messages_to_send.append({"role": "tool", "tool_call_id": tc.id, "content": res_content})
                elif fn_name == "draw_svg":
                    svg_title = args.get("title", "示意图")
                    svg_code = args.get("svg_code", "")
                    print(f"[*] 执行 SVG 绘图与渲染 (轮次 {step+1}): {svg_title}")
                    b64_img, err_msg = await asyncio.to_thread(render_svg_to_png_base64, svg_code)
                    if b64_img:
                        generated_svg_b64 = b64_img
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"SVG 已成功光栅化渲染为高清 PNG（标题: {svg_title}，大小: {len(b64_img)}字节）。"
                        })
                        # 视觉回显反馈：将渲染出的图片喂给模型，让其自检是否需要重绘优化
                        messages_to_send.append({
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"【视觉回显自检】这是你刚才绘制的『{svg_title}』渲染出来的实际效果图喵！请审视线条、构图与细节：如果觉得还需要微调优化，可再次调用 draw_svg 重新重绘；如果觉得已经很完美，请直接进行最终的图解与总结输出。"
                                },
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/png;base64,{b64_img}"}
                                }
                            ]
                        })
                    else:
                        messages_to_send.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"SVG 渲染未成功: {err_msg}。请调整 SVG 代码或直接向用户说明。"
                        })

            if step >= max_rounds - 1:
                print(f"[*] 已完成第 {max_rounds}/{max_rounds} 轮工具调用，直接进入最终总结收口...")
                break

            next_resp = await client.chat.completions.create(
                model=MODEL_NAME,
                messages=messages_to_send,
                tools=active_tools,
                tool_choice="auto",
                max_tokens=LLM_MAX_TOKENS,
                temperature=0.85,
            )
            current_msg = next_resp.choices[0].message
        else:
            reply = (current_msg.content or "").strip()

        # 若达到上限仍未产生文本，遵循协议保留 tools + tool_choice="none" 并追加收口指令强制总结，附加硬超时防卡死
        if not reply:
            print("[*] 工具调用已达上限，正在强制进行总结回复生成...")
            summary_messages = list(messages_to_send)
            summary_messages.append({
                "role": "user",
                "content": "工具调用已达本轮上限，资料已足够。请直接基于以上查到的内容，用自然清晰的中文给出最终完整回答，不要再尝试调用工具。",
            })
            try:
                final_resp = await asyncio.wait_for(
                    client.chat.completions.create(
                        model=MODEL_NAME,
                        messages=summary_messages,
                        tools=active_tools,
                        tool_choice="none",
                        max_tokens=LLM_MAX_TOKENS,
                        temperature=0.85,
                        reasoning_effort="low",
                    ),
                    timeout=75.0,
                )
                reply = (final_resp.choices[0].message.content or "").strip()
            except Exception as e_sum:
                print(f"[-] 强制总结 (tool_choice=none) 异常，降级为纯文本压缩总结: {type(e_sum).__name__}: {e_sum}")
                tool_notes = []
                for m in messages_to_send:
                    role = m.role if hasattr(m, "role") else (m.get("role") if isinstance(m, dict) else "")
                    if role == "tool":
                        c = m.content if hasattr(m, "content") else m.get("content", "")
                        if isinstance(c, str) and c.strip():
                            tool_notes.append(c.strip()[:1200])
                digest = "\n\n---\n\n".join(tool_notes[-8:])
                fallback_msgs = [
                    {"role": "system", "content": system_content},
                    {
                        "role": "user",
                        "content": (
                            f"{prompt_text}\n\n"
                            f"【已检索到的资料摘要】\n{digest}\n\n"
                            "请直接基于以上资料用自然清晰的中文给出最终回答，不要提及工具调用。"
                        ),
                    },
                ]
                final_resp = await asyncio.wait_for(
                    client.chat.completions.create(
                        model=MODEL_NAME,
                        messages=fallback_msgs,
                        max_tokens=LLM_MAX_TOKENS,
                        temperature=0.85,
                        reasoning_effort="low",
                    ),
                    timeout=60.0,
                )
                reply = (final_resp.choices[0].message.content or "").strip()

        reply = re.sub(r"\[SELECT_[12]\]|\[REJECT_ALL\]|\[REJECT_IMAGE\]|\[ACCEPT_IMAGE\]", "", reply, flags=re.I).strip()

        # 兜底：若模型正文包含裸 SVG 代码，自动渲染为图片并剥离 XML
        if not generated_svg_b64 and ("<svg" in reply.lower() and "</svg>" in reply.lower()):
            svg_match = re.search(r"<svg[\s\S]*?</svg>", reply, flags=re.I)
            if svg_match:
                b64_img, _ = await asyncio.to_thread(render_svg_to_png_base64, svg_match.group(0))
                if b64_img:
                    generated_svg_b64 = b64_img
                    reply = re.sub(r"```(?:xml|svg)?\s*<svg[\s\S]*?</svg>\s*```", "", reply, flags=re.I)
                    reply = re.sub(r"<svg[\s\S]*?</svg>", "", reply, flags=re.I).strip()
                    if not reply:
                        reply = "给，阿橘已经用爪子画好并渲染出来啦喵~ 🐾"

        # 存入短期长程历史 (裁剪过长文本，避免 token 爆炸)
        user_history_text = user_msg
        if len(user_history_text) > 300:
            user_history_text = user_history_text[:300] + "...[长文本已折叠]"
        if valid_images:
            user_history_text += f" [包含 {len(valid_images)} 张图片]"

        append_to_history(session_key, f"{sender_name}: {user_history_text}", reply)

        return reply, generated_svg_b64, generated_voice_b64

    except Exception as e:
        print(f"[API 异常]: {type(e).__name__}: {e}")
        # 优雅降级：向用户输出友好萌系错误提示，绝不在聊天中失联
        fallback_reply = "喵呜... 思考的时候网络小海豚打了个盹，阿橘没能连上大脑喵！请主人稍后再呼唤我试一次吧🐾"
        return fallback_reply, None, None

# -*- coding: utf-8 -*-
"""
指令系统与系统状态监控
提供 /help 指令、/tts 语音直发、持久化黑名单管理(/ban /unban /blacklist)与管理员特权指令
"""

import sys
import time
import re
import html
from datetime import datetime, timezone, timedelta
from typing import Optional, List

from ..config import (
    MODEL_NAME,
    TAVILY_KEYS,
    ADMIN_QQ,
    IMAGE_GEN_ENABLED,
    IMAGE_GEN_MAX_REF_IMAGES,
    LLM_REASONING_EFFORT,
)
from ..limiter import search_limiter, blacklist_manager, workspace_auth, image_limiter
from ..agent.history import get_active_session_count, clear_session_history
from ..agent.ambient import ambient_manager
from ..onebot.client import cached_friend_ids, ws_send, call_api
from ..onebot.parser import get_msg_content
from ..tools.tts import generate_speech
from ..tools.music import search_and_download_music
from ..tools.paint import generate_image_minimax

def build_help_message(is_admin: bool = False) -> str:
    """生成功能帮助与操作指引菜单"""
    lines = [
        "✨ 【小橘/喵喵 Bot 功能指南】 ✨",
        "------------------------------------",
        "🐾 基础对话：",
        "  · 群聊：@小橘 或包含“小橘/阿橘/橘宝/猫猫/喵喵”触发交流",
        "  · 私聊：直接发送消息即可畅聊（陌生人保护 5条/分钟）",
        "",
        "🎵 纯原声音乐点歌 (极简无风控语音模式)：",
        "  · 快捷指令：/点歌 歌名 或 点歌 歌名（例如：/点歌 晴天 周杰伦）",
        "  · 全网曲库检索并直接下发 QQ 原生语音气泡，点击直接畅听整首！",
        "  · 对话中随时对小橘说：“放首起风了”，小橘自主调取曲库播放！",
        "",
        "🎙️ 语音合成与表达 (海螺 AI / MiniMax 旗舰语音)：",
        "  · 对话中随时让阿橘“用语音说/发条语音/撒个娇”，自主合成发送原声语音！",
        "  · 指令：/tts 文本 或 /语音 文本（直接转语音发语音条）",
        "",
        "🎬 B站视频逐秒视觉深度解析：",
        "  · 发送 B 站视频链接（BV号、av号或 b23.tv 短链）让阿橘看视频或写观后感",
        "  · 纯视觉逐秒审阅！生成精准分段时间轴、画面分镜、弹幕名梗与深度长文观后感！",
        "",
        "👁️ 多模态视觉感知：",
        "  · 发送图片、长截屏、表情包或图包，阿橘自动识图分析",
        "  · 支持穿透解析嵌套合并转发图包与多层回复引用！",
        "",
        "🎨 绘图与渲染：",
        "  · SVG 矢量制图（流程图、架构图、卡片图表）",
        *(
            [
                "  · AI 生图与改图：自然对话或 /画图、/改图 描述（支持附图/引用图，2K 高清，全服每日 10 张）",
                "  · 查看剩余次数：/画图额度",
            ]
            if IMAGE_GEN_ENABLED
            else ["  · AI 生图：维护中，暂时下线喵"]
        ),
        "",
        "🌐 实时联网检索：",
        "  · 询问最新时事、今日天气、技术热点时自主调用 Tavily 搜索（带流量保护）",
        "",
        "🕒 精准时空感知：",
        "  · 内置 UTC+8 墙钟，掌握精准北京时间、星期几与全天时段",
        "",
        "🐾 戳一戳互动：",
        "  · 群内双击阿橘头像或拍一拍阿橘，随机触发软萌反应",
        "------------------------------------",
        "💡 输入 /help 随时调出本菜单（0 Token 瞬时响应）"
    ]
    if is_admin:
        lines.extend([
            "",
            "👑 【管理员专属特权指令】:",
            "  · /status  - 查看服务器负载、内存与会话状态",
            "  · /clear   - 重置并清空当前会话记忆",
            "  · /search  - 查看 Tavily 搜索额度与冷却状态",
            "  · /ban <QQ>      - 拉黑指定 QQ，彻底静默防 Bot 回声与刷屏",
            "  · /unban <QQ>    - 解封指定 QQ",
            "  · /blacklist     - 查看当前已拉黑的 QQ 清单",
            "  · /ws allow|revoke|list [QQ] - 管理沙箱工作区使用权限",
            "  · /画图额度 [重置] - 查看或重置今日 AI 生图/重修额度",
            "  · /水群 开|关|全局开|全局关|状态 - 控制定时主动冒泡",
            "  · /restart       - 安全重启阿橘服务"
        ])
    return "\n".join(lines)

def get_system_status_text() -> str:
    """获取宿主服务器资源、内存、活跃会话与密钥健康状态"""
    tz = timezone(timedelta(hours=8))
    now_str = datetime.now(tz).strftime('%Y-%m-%d %H:%M:%S')
    active_sessions = get_active_session_count()
    total_cached_friends = len(cached_friend_ids)
    blocked_count = len(blacklist_manager.list_all())
    ws_auth_count = len(workspace_auth.list_all())
    effort_label = LLM_REASONING_EFFORT or "默认"
    img_stat = image_limiter.get_status()
    img_line = (
        f"🎨 今日生图额度: {img_stat['gen_used']}/{img_stat['daily_limit']} | "
        f"重修 {img_stat['revise_used']}/{img_stat['daily_revise_limit']} "
        f"(管理员: {img_stat['admin_gen_used']}+{img_stat['admin_revise_used']})"
        if IMAGE_GEN_ENABLED
        else "🎨 AI 生图状态: 维护关闭"
    )
    
    mem_info = "未知"
    try:
        with open("/proc/meminfo", "r") as f:
            lines = f.readlines()
        mem_total = 0
        mem_avail = 0
        for l in lines:
            if l.startswith("MemTotal:"):
                mem_total = int(l.split()[1]) // 1024
            elif l.startswith("MemAvailable:"):
                mem_avail = int(l.split()[1]) // 1024
        mem_used = mem_total - mem_avail
        mem_info = f"{mem_used}MB / {mem_total}MB (空闲 {mem_avail}MB)"
    except Exception:
        pass

    return (
        f"🖥️ 【小橘系统运行状态汇报】\n"
        f"------------------------------------\n"
        f"🕒 当前北京时间: {now_str}\n"
        f"💻 宿主环境: Linux\n"
        f"📊 系统内存负载: {mem_info}\n"
        f"🧠 当前大模型: {MODEL_NAME} (思考强度: {effort_label})\n"
        f"💬 活跃对话会话数: {active_sessions} 个\n"
        f"👥 已同步好友数: {total_cached_friends} 人\n"
        f"🔐 工作区授权用户: {ws_auth_count} 人\n"
        f"{img_line}\n"
        f"🫧 定时水群状态: {'开启' if ambient_manager.global_enabled else '关闭'}\n"
        f"🚫 已拉黑屏蔽对象: {blocked_count} 个\n"
        f"🌐 联网搜索备用池: {len(TAVILY_KEYS)} 个密钥\n"
        f"🛡️ 服务守护: systemd (catgirl + luckylillia + magpie)\n"
        f"------------------------------------\n"
        f"一切运行正常，阿橘身心健康喵！🐾"
    )

async def handle_admin_or_help(
    ws,
    cmd_text: str,
    user_id: int,
    group_id: Optional[int],
    msg_type: str,
    event_images: Optional[List[str]] = None,
    pending_image_files: Optional[List[str]] = None,
    reply_ids: Optional[List[str]] = None,
) -> bool:
    """
    检查并处理指令。
    返回 True 表示已被拦截处理，无需走模型推演。
    """
    cmd = cmd_text.strip()
    is_admin = (str(user_id) == str(ADMIN_QQ))

    async def send_reply(text: str):
        out_msg = [{"type": "text", "data": {"text": text.strip()}}]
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

    async def send_voice_reply(audio_src: str):
        file_val = audio_src if (audio_src.startswith("/") or audio_src.startswith("http")) else f"base64://{audio_src}"
        out_msg = [{"type": "record", "data": {"file": file_val}}]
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

    # 1. 帮助菜单
    if cmd in ["/help", "help", "/帮助", "帮助", "菜单", "/菜单"]:
        await send_reply(build_help_message(is_admin=is_admin))
        return True

    # 2. 快捷点歌指令 (0 Token 极速直发纯语音气泡)
    if cmd.startswith(("/点歌", "点歌", "/music", "music ", "/song", "song ")):
        parts = re.split(r"\s+", cmd, maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            song_kw = parts[1].strip()
            print(f"[*] 收到直接点歌指令: {song_kw}")
            await send_reply(f"正在为主人抓取《{song_kw}》的原声音频喵，稍等片刻~ 🐾🎶")
            local_path, meta, err = await search_and_download_music(song_kw)
            if local_path:
                await send_voice_reply(local_path)
            else:
                await send_reply(f"喵呜~ 未能在曲库中找到《{song_kw}》的可用音源喵: {err}")
        else:
            await send_reply("请提供要点的歌曲名称喵，例如：/点歌 晴天 周杰伦 🐾")
        return True

    # 3. 快捷语音合成直发指令 (/tts 或 /语音)
    if cmd.startswith(("/tts", "/语音", "tts ", "语音 ")):
        parts = re.split(r"\s+", cmd, maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            text_to_speak = parts[1].strip()
            print(f"[*] 收到直接语音生成指令: {text_to_speak[:30]}")
            b64_audio, err = await generate_speech(text_to_speak)
            if b64_audio:
                await send_voice_reply(b64_audio)
            else:
                await send_reply(f"语音生成失败: {err}喵")
            return True

    # 4. 0-Token 快捷 AI 生图 / 改图 (/画图 /改图 /生图 /paint) 与额度查询 (/画图额度)
    cmd_head = cmd.split(maxsplit=1)[0].lower() if cmd else ""
    if cmd_head in ("/画图额度", "/生图额度", "/paint_quota"):
        if not IMAGE_GEN_ENABLED:
            await send_reply("AI 生图功能当前处于维护关闭状态喵~")
            return True
        sub_arg = cmd.split(maxsplit=1)[1].strip().lower() if len(cmd.split(maxsplit=1)) > 1 else ""
        if sub_arg in ("reset", "重置"):
            if not is_admin:
                await send_reply("只有管理员主人才能重置今日生图额度喵~")
                return True
            image_limiter.reset_today()
            await send_reply("✅ 已重置今日生图与重修配额喵！\n" + image_limiter.format_status_text(is_admin_viewer=True))
            return True
        await send_reply("🎨 " + image_limiter.format_status_text(is_admin_viewer=is_admin))
        return True

    if cmd_head in ("/画图", "/生图", "/改图", "/paint"):
        if not IMAGE_GEN_ENABLED:
            await send_reply("AI 生图功能当前处于维护关闭状态喵~ 如需架构图/流程图可以直接让我用矢量图帮你画！")
            return True
        raw_arg = cmd.split(maxsplit=1)[1].strip() if len(cmd.split(maxsplit=1)) > 1 else ""
        ratio_val = "auto"
        m_ratio = re.search(r"(?:^|\s)(?:--ratio|-r)\s+(auto|\d+:\d+)(?:\s|$)", raw_arg, flags=re.I)
        if m_ratio:
            ratio_val = m_ratio.group(1).lower()
            raw_arg = (raw_arg[:m_ratio.start()] + " " + raw_arg[m_ratio.end():]).strip()

        if not raw_arg:
            await send_reply(
                "请在指令后面写明画面描述喵~ 示例：\n"
                "· /画图 一只在阳光窗台打盹的橘猫\n"
                "· /画图 -r 16:9 赛博朋克雨夜东京街头\n"
                "· （附图或引用图片后发送）/改图 把背景换成雪景"
            )
            return True

        # 收集当前消息附图、待解析图片与引用消息中的图片（最多 3 张）
        ref_imgs: List[str] = []
        max_refs = max(1, int(IMAGE_GEN_MAX_REF_IMAGES))
        for u in (event_images or []):
            if isinstance(u, str) and u.strip() and u.strip() not in ref_imgs:
                ref_imgs.append(u.strip())
        if len(ref_imgs) < max_refs and pending_image_files:
            for fv in pending_image_files[:max_refs - len(ref_imgs)]:
                try:
                    img_r = await call_api(ws, "get_image", {"file": fv}, timeout=3.0)
                    if img_r and isinstance(img_r.get("data"), dict) and img_r["data"].get("url"):
                        du = html.unescape(str(img_r["data"]["url"])).strip()
                        if du.startswith("http") and du not in ref_imgs:
                            ref_imgs.append(du)
                except Exception:
                    pass
        if len(ref_imgs) < max_refs and reply_ids:
            for rid in reply_ids[:2]:
                _, r_imgs = await get_msg_content(ws, rid)
                for ru in r_imgs:
                    if ru not in ref_imgs:
                        ref_imgs.append(ru)
                    if len(ref_imgs) >= max_refs:
                        break
        ref_imgs = ref_imgs[:max_refs]

        if cmd_head == "/改图" and not ref_imgs:
            await send_reply("使用 /改图 需要附带图片或引用一条带图片的消息喵~")
            return True

        ack_txt = (
            f"🎨 收到喵！正在结合 {len(ref_imgs)} 张参考图直接绘制 2K 高清图..."
            if ref_imgs
            else "🎨 收到喵！正在直接为你绘制 2K 高清图..."
        )
        await send_reply(ack_txt)

        b64_img, gen_info, err_msg = await generate_image_minimax(
            prompt=raw_arg,
            reference_images=ref_imgs,
            aspect_ratio=ratio_val,
            user_id=str(user_id),
            is_revision=False,
        )
        if not b64_img:
            await send_reply(f"喵呜~ 这次没画出来：{err_msg}")
            return True

        quota_note = gen_info.get("quota_text", "")
        out_action = "send_group_msg" if msg_type == "group" else "send_private_msg"
        out_params = {
            ("group_id" if msg_type == "group" else "user_id"): (group_id if msg_type == "group" else user_id),
            "message": [
                {"type": "text", "data": {"text": f"给主人画好啦喵~ 🐾（{quota_note}）"}},
                {"type": "image", "data": {"file": f"base64://{b64_img}"}},
            ],
        }
        send_resp = await call_api(ws, out_action, out_params, timeout=30.0)
        if send_resp and send_resp.get("status") != "ok":
            err_detail = send_resp.get("wording") or send_resp.get("message") or f"retcode={send_resp.get('retcode')}"
            await send_reply(f"图片已生成但下发失败了喵：{err_detail}")
        return True

    # 5. 斜杠指令与黑名单管理
    if cmd.startswith("/"):
        parts = cmd.split()
        op = parts[0].lower()
        args = parts[1:] if len(parts) > 1 else []

        if not is_admin:
            if op in [
                "/status", "/clear", "/search", "/restart",
                "/ban", "/block", "/unban", "/unblock", "/blacklist",
                "/拉黑", "/解封", "/黑名单", "/重置", "/状态",
                "/ws", "/工作区", "/ambient", "/水群",
            ]:
                await send_reply("喵呜？这是管理员主人的专属指令，你还没有权限使用喵~ (=｀ω´=)")
                return True
        else:
            if op in ["/status", "/状态"]:
                await send_reply(get_system_status_text())
                return True
            elif op in ["/clear", "/重置"]:
                session_key = f"group_{group_id}_user_{user_id}" if msg_type == "group" else f"private_{user_id}"
                clear_session_history(session_key)
                await send_reply("已清空当前会话的上下文记忆喵！已开启全新对话~ 🐾")
                return True
            elif op in ["/search", "/搜索状态"]:
                now_t = time.time()
                last_diff = int(now_t - search_limiter.last_search_time) if search_limiter.last_search_time > 0 else 999
                cooldown_str = f"冷却中 (还剩 {int(search_limiter.min_interval - last_diff)} 秒)" if last_diff < search_limiter.min_interval else "空闲就绪"
                search_stat = (
                    f"🌐 【Tavily 搜索监控状态】\n"
                    f"------------------------------------\n"
                    f"📊 1分钟内已用次数: {len(search_limiter.timestamps)} / {search_limiter.max_per_minute}\n"
                    f"⏳ 距离上次搜索: {last_diff} 秒前\n"
                    f"❄️ 冷却状态: {cooldown_str}\n"
                    f"🔑 密钥池容量: {len(TAVILY_KEYS)} 个备用密钥\n"
                    f"------------------------------------"
                )
                await send_reply(search_stat)
                return True
            # ---------- 手动拉黑与解除黑名单指令 ----------
            elif op in ["/ban", "/block", "/拉黑"]:
                if not args:
                    await send_reply("格式错误喵！请使用: /ban <QQ号> 或 /拉黑 <QQ号>")
                    return True
                target_qq = re.sub(r"\D", "", args[0])
                if not target_qq:
                    await send_reply("请输入有效的数字 QQ 号喵！")
                    return True
                if str(target_qq) == str(ADMIN_QQ):
                    await send_reply("阿橘怎么可能拉黑主人自己呢喵！(拍拍爪子)")
                    return True
                blacklist_manager.block(target_qq)
                await send_reply(f"🚫 已成功拉黑屏蔽 QQ: {target_qq}！该账号的所有消息将直接静默忽略，彻底杜绝 Bot 回声与恶意刷屏~ 🐾")
                return True
            elif op in ["/unban", "/unblock", "/解封"]:
                if not args:
                    await send_reply("格式错误喵！请使用: /unban <QQ号> 或 /解封 <QQ号>")
                    return True
                target_qq = re.sub(r"\D", "", args[0])
                if blacklist_manager.unblock(target_qq):
                    await send_reply(f"✅ 已成功将 QQ: {target_qq} 从黑名单中移除喵~")
                else:
                    await send_reply(f"QQ: {target_qq} 本来就不在黑名单里喵！")
                return True
            elif op in ["/blacklist", "/黑名单"]:
                blocked = blacklist_manager.list_all()
                if not blocked:
                    await send_reply("当前黑名单为空，没有任何被屏蔽的账号喵！🐾")
                else:
                    msg = f"🚫 【当前屏蔽黑名单列表 (共 {len(blocked)} 人)】:\n" + "\n".join(f"  · {qq}" for qq in blocked)
                    await send_reply(msg)
                return True
            elif op in ["/ws", "/工作区"]:
                sub = args[0].lower() if args else "list"
                if sub in ("allow", "add", "授权"):
                    if len(args) < 2:
                        await send_reply("格式错误喵！请使用: /ws allow <QQ号>")
                        return True
                    target_qq = re.sub(r"\D", "", args[1])
                    if not target_qq:
                        await send_reply("请输入有效的数字 QQ 号喵！")
                        return True
                    workspace_auth.allow(target_qq)
                    await send_reply(f"🔐 已授权 QQ: {target_qq} 使用沙箱工作区读写与运行工具喵~")
                    return True
                elif sub in ("revoke", "del", "remove", "撤销"):
                    if len(args) < 2:
                        await send_reply("格式错误喵！请使用: /ws revoke <QQ号>")
                        return True
                    target_qq = re.sub(r"\D", "", args[1])
                    if target_qq == str(ADMIN_QQ):
                        await send_reply("管理员默认拥有工作区权限，无法撤销喵~")
                        return True
                    if workspace_auth.revoke(target_qq):
                        await send_reply(f"✅ 已撤销 QQ: {target_qq} 的工作区动态授权喵~")
                    else:
                        await send_reply(f"QQ: {target_qq} 不在动态授权列表中喵。")
                    return True
                else:
                    users = workspace_auth.list_all()
                    msg = f"🔐 【已授权使用工作区的 QQ 清单 (共 {len(users)} 人)】:\n" + "\n".join(f"  · {qq}" for qq in users)
                    await send_reply(msg)
                    return True
            elif op in ["/ambient", "/水群"]:
                sub = args[0].lower() if args else "status"
                if sub in ("on", "enable", "开", "开启"):
                    if not group_id:
                        await send_reply("请在群聊中使用 /水群 开，或使用 /水群 全局开 喵~")
                        return True
                    ambient_manager.set_group_enabled(group_id, True)
                    await send_reply(f"🫧 已开启本群 ({group_id}) 的定时冒泡水群喵~")
                    return True
                elif sub in ("off", "disable", "关", "关闭"):
                    if not group_id:
                        await send_reply("请在群聊中使用 /水群 关，或使用 /水群 全局关 喵~")
                        return True
                    ambient_manager.set_group_enabled(group_id, False)
                    await send_reply(f"🤫 已在本群 ({group_id}) 静默关闭定时冒泡水群喵~")
                    return True
                elif sub in ("global_on", "全局开"):
                    ambient_manager.set_global_enabled(True)
                    await send_reply("🫧 已全局开启定时冒泡水群功能喵~")
                    return True
                elif sub in ("global_off", "全局关"):
                    ambient_manager.set_global_enabled(False)
                    await send_reply("🤫 已全局关闭定时冒泡水群功能喵~")
                    return True
                else:
                    await send_reply(ambient_manager.get_status_text(group_id=group_id))
                    return True
            elif op in ["/restart", "/重启"]:
                await send_reply("收到管理员重启指令喵！阿橘正在执行自愈重启，马上回来~ 🐾")
                sys.exit(0)

    return False

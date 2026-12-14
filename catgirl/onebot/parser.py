# -*- coding: utf-8 -*-
"""
OneBot 11 消息与富文本解析器
支持 CQ 码提取、QQ 原生黄脸表情映射、引用回复消息与合并转发树递归提取
"""

import os
import re
import html
import json
import time
from pathlib import Path
from typing import Tuple, List, Optional
import httpx

from ..config import ASR_ENABLED
from .client import call_api

QQ_FACE_MAP = {
    "178": "[滑稽]", "14": "[微笑]", "1": "[撇嘴]", "2": "[色]", "3": "[发呆]",
    "4": "[得意]", "5": "[流泪]", "6": "[害羞]", "7": "[闭嘴]", "8": "[睡]",
    "9": "[大哭]", "10": "[尴尬]", "11": "[发怒]", "12": "[调皮]", "13": "[呲牙]",
    "21": "[白眼]", "24": "[难过]", "26": "[抓狂]", "27": "[吐]", "28": "[偷笑]",
    "29": "[可爱]", "32": "[饥饿]", "33": "[困]", "34": "[惊恐]", "35": "[流汗]",
    "36": "[憨笑]", "38": "[奋斗]", "39": "[咒骂]", "40": "[疑问]", "41": "[嘘]",
    "42": "[晕]", "43": "[折磨]", "44": "[衰]", "45": "[骷髅]", "46": "[敲打]",
    "47": "[再见]", "48": "[擦汗]", "49": "[抠鼻]", "50": "[鼓掌]", "53": "[坏笑]",
    "54": "[左哼哼]", "55": "[右哼哼]", "56": "[哈欠]", "57": "[鄙视]", "58": "[委屈]",
    "59": "[快哭了]", "60": "[阴险]", "61": "[亲亲]", "62": "[吓]", "63": "[可怜]",
    "64": "[菜刀]", "65": "[西瓜]", "66": "[啤酒]", "67": "[咖啡]", "68": "[饭]",
    "69": "[猪头]", "70": "[玫瑰]", "71": "[凋谢]", "72": "[示爱]", "73": "[爱心]",
    "74": "[心碎]", "75": "[蛋糕]", "76": "[闪电]", "77": "[炸弹]", "78": "[刀]",
    "79": "[足球]", "80": "[瓢虫]", "81": "[便便]", "82": "[月亮]", "83": "[太阳]",
    "84": "[礼物]", "85": "[拥抱]", "86": "[强]", "87": "[弱]", "88": "[握手]",
    "89": "[胜利]", "90": "[抱拳]", "96": "[差劲]", "97": "[爱你]", "98": "[NO]",
    "99": "[OK]", "100": "[爱情]", "101": "[飞吻]", "102": "[跳跳]", "103": "[发抖]",
    "104": "[怄火]", "105": "[转圈]", "106": "[磕头]", "107": "[回头]", "108": "[跳绳]",
    "109": "[挥手]", "172": "[托腮]", "173": "[摸头]", "174": "[警戒]", "175": "[狂汗]",
    "176": "[泪奔]", "177": "[无奈]", "179": "[喜极而泣]", "180": "[吐舌]", "181": "[泪目]",
    "182": "[瞟]", "183": "[困惑]", "184": "[叹气]", "187": "[苦笑]", "212": "[敬礼]",
    "277": "[狗头]", "281": "[汪汪]", "318": "[摸鱼]", "320": "[摊手]", "324": "[喵喵]"
}

def decode_qq_face(face_id: str) -> str:
    """将 QQ 原生表情 ID 解码为直观的文本标签 (如 178 -> [滑稽])"""
    return QQ_FACE_MAP.get(str(face_id), f"[表情#{face_id}]")

def _normalize_card_url(raw_url: str) -> str:
    """规范化卡片中提取出的跳转链接，过滤无效或非网页协议"""
    if not isinstance(raw_url, str):
        return ""
    u = html.unescape(raw_url).strip().replace("\\/", "/")
    if not u:
        return ""
    if u.startswith(("http://", "https://")):
        return u
    if re.match(r"^(?:b23\.tv|bili2233\.cn|www\.|m\.q\.qq\.com)/", u, re.I):
        return "https://" + u
    return ""


def parse_json_card(raw_data) -> str:
    """
    解析 OneBot json 消息段 (QQ 小程序、B站/知乎/小红书/公众号/网页/音乐分享卡片)
    返回可读摘要与真实跳转链接，无法解析时返回空字符串。
    """
    if not raw_data:
        return ""
    obj = None
    if isinstance(raw_data, dict):
        obj = raw_data
    elif isinstance(raw_data, str):
        s = html.unescape(raw_data).strip()
        if not s:
            return ""
        try:
            obj = json.loads(s)
        except Exception:
            # 兜底用正则抽取常见字段
            m_url = re.search(r'"(?:qqdocurl|jumpUrl|musicUrl)"\s*:\s*"([^"]+)"', s)
            m_desc = re.search(r'"(?:desc|prompt|title)"\s*:\s*"([^"]+)"', s)
            url_v = _normalize_card_url(m_url.group(1)) if m_url else ""
            desc_v = m_desc.group(1).strip() if m_desc else ""
            if desc_v and url_v:
                return f"[分享卡片: {desc_v} | 链接: {url_v}]"
            if url_v:
                return f"[分享卡片: 链接: {url_v}]"
            if desc_v:
                return f"[分享卡片: {desc_v}]"
            return ""

    if not isinstance(obj, dict):
        return ""

    prompt = str(obj.get("prompt") or "").strip()
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}

    source = ""
    title = ""
    desc = ""
    url = ""

    # 1. QQ 小程序卡片 (B站/小红书/知乎/抖音等常见于 meta.detail_1)
    detail = meta.get("detail_1") if isinstance(meta.get("detail_1"), dict) else None
    if detail:
        source = str(detail.get("title") or "").strip()
        desc = str(detail.get("desc") or "").strip()
        url = _normalize_card_url(detail.get("qqdocurl") or "") or _normalize_card_url(detail.get("url") or "")

    # 2. 网页 / 公众号 / 新闻分享卡片 (meta.news)
    if not (title or desc or url):
        news = meta.get("news") if isinstance(meta.get("news"), dict) else None
        if news:
            source = str(news.get("tag") or "").strip()
            title = str(news.get("title") or "").strip()
            desc = str(news.get("desc") or "").strip()
            url = _normalize_card_url(news.get("jumpUrl") or "") or _normalize_card_url(news.get("url") or "")

    # 3. 音乐分享卡片 (meta.music)
    if not (title or desc or url):
        music = meta.get("music") if isinstance(meta.get("music"), dict) else None
        if music:
            source = str(music.get("tag") or "音乐").strip()
            title = str(music.get("title") or "").strip()
            desc = str(music.get("desc") or "").strip()
            url = _normalize_card_url(music.get("jumpUrl") or "") or _normalize_card_url(music.get("musicUrl") or "")

    # 4. 通用 meta 遍历兜底
    if not (title or desc or url):
        for v in meta.values():
            if not isinstance(v, dict):
                continue
            if not source:
                source = str(v.get("tag") or v.get("source") or "").strip()
            if not title:
                title = str(v.get("title") or "").strip()
            if not desc:
                desc = str(v.get("desc") or v.get("summary") or "").strip()
            if not url:
                for uk in ("qqdocurl", "jumpUrl", "url", "musicUrl", "preview"):
                    cand = _normalize_card_url(v.get(uk) or "")
                    if cand:
                        url = cand
                        break

    parts: List[str] = []
    if source:
        parts.append(source)
    if title and title != source:
        parts.append(title)
    if desc and desc not in (title, source):
        parts.append(desc)
    if not parts and prompt:
        parts.append(prompt)
    if url:
        parts.append(f"链接: {url}")

    if not parts:
        return ""
    return f"[分享卡片: {' | '.join(parts)}]"


def parse_xml_card(raw_data) -> str:
    """解析 OneBot xml 分享卡片，提取标题、摘要与链接"""
    if not isinstance(raw_data, str) or not raw_data.strip():
        return ""
    s = html.unescape(raw_data).strip()
    m_url = re.search(r'\burl="([^"]+)"', s)
    m_brief = re.search(r'\bbrief="([^"]+)"', s)
    m_title = re.search(r"<title>([^<]+)</title>", s)
    m_summary = re.search(r"<summary>([^<]+)</summary>", s)

    url = _normalize_card_url(m_url.group(1)) if m_url else ""
    title = m_title.group(1).strip() if m_title else ""
    summary = m_summary.group(1).strip() if m_summary else ""
    brief = m_brief.group(1).strip() if m_brief else ""

    parts: List[str] = []
    if title:
        parts.append(title)
    if summary and summary != title:
        parts.append(summary)
    if not parts and brief:
        parts.append(brief)
    if url:
        parts.append(f"链接: {url}")
    if not parts:
        return ""
    return f"[分享卡片: {' | '.join(parts)}]"


def _extract_cards_from_cq(raw_str: str) -> List[str]:
    """从 CQ 码兜底提取 json/xml 卡片摘要"""
    if not raw_str:
        return []
    cards: List[str] = []
    for m in re.finditer(r"\[CQ:json,data=([^\]]+)\]", raw_str):
        c = parse_json_card(m.group(1))
        if c and c not in cards:
            cards.append(c)
    for m in re.finditer(r"\[CQ:xml,data=([^\]]+)\]", raw_str):
        c = parse_xml_card(m.group(1))
        if c and c not in cards:
            cards.append(c)
    return cards


def extract_clean_text(raw_msg, raw_str=""):
    text = ""
    if isinstance(raw_msg, list):
        parts = []
        for seg in raw_msg:
            if not isinstance(seg, dict):
                continue
            st = seg.get("type")
            sd = seg.get("data", {}) or {}
            if st == "text":
                t = sd.get("text", "")
                if t:
                    parts.append(t)
            elif st == "json":
                c = parse_json_card(sd.get("data"))
                if c:
                    parts.append(c)
            elif st == "xml":
                c = parse_xml_card(sd.get("data"))
                if c:
                    parts.append(c)
        text = " ".join(p.strip() for p in parts if p and p.strip()).strip()
    elif isinstance(raw_msg, str):
        cards = _extract_cards_from_cq(raw_msg)
        plain = re.sub(r"\[CQ:[^]]+\]", "", raw_msg).strip()
        text = " ".join([x for x in ([plain] + cards) if x]).strip()
    if not text and raw_str:
        cards = _extract_cards_from_cq(raw_str)
        plain = re.sub(r"\[CQ:[^]]+\]", "", raw_str).strip()
        text = " ".join([x for x in ([plain] + cards) if x]).strip()
    return text



def clean_markdown_for_qq(text: str) -> str:
    """
    将大模型生成的 Markdown 文本清洗转换为优雅、易读的 QQ 原生纯文本
    1. 剥离残留的裸 SVG XML 代码
    2. 转换 Markdown 超链接 [名称](URL) -> 名称 (URL)
    3. 转换代码块为清晰的纯文本分割线
    4. 转换行内代码 `code` 为 「code」
    5. 转换 **加粗** 与 __加粗__ 为 【重点】
    6. 转换 # 标题 为 【标题】
    7. 转换列表符号 (*, -, +) 为圆点 ·
    8. 规范过长的空白换行
    """
    if not text:
        return ""

    s = text.strip()

    # 1. 剥离残留 SVG
    s = re.sub(r"```(?:xml|svg)?\s*<svg[\s\S]*?</svg>\s*```", "", s, flags=re.I)
    s = re.sub(r"<svg[\s\S]*?</svg>", "", s, flags=re.I)

    # 2. Markdown 超链接: [说明](url) -> 说明 (url)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^\)]+)\)", r"\1 (\2)", s)

    # 3. 多行代码块: ```lang ... ```
    def _code_block_sub(m):
        code_body = m.group(1).strip()
        return f"\n----- [代码片段] -----\n{code_body}\n--------------------\n"
    s = re.sub(r"```[a-zA-Z0-9_-]*\n([\s\S]*?)\n```", _code_block_sub, s)
    s = re.sub(r"```([\s\S]*?)```", _code_block_sub, s)

    # 4. 行内代码: `code` -> 「code」
    s = re.sub(r"`([^`\n]+)`", r"「\1」", s)

    # 5. 加粗与斜体:
    # ***加粗斜体*** -> 【内容】
    s = re.sub(r"\*\*\*([^*\n]+)\*\*\*", r"【\1】", s)
    # **加粗** -> 【内容】
    s = re.sub(r"\*\*([^*\n]+)\*\*", r"【\1】", s)
    # __加粗__ -> 【内容】
    s = re.sub(r"__([^_\n]+)__", r"【\1】", s)
    # *斜体* -> 内容 (剥离孤立单星号)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", s)

    # 6. 各级标题: # 标题 -> 【标题】
    s = re.sub(r"^#{1,6}\s*(.+)$", r"【\1】", s, flags=re.M)

    # 7. 无序列表: *, -, + -> · 
    s = re.sub(r"^[\*\-\+]\s+", r"· ", s, flags=re.M)

    # 8. 引用块: > 引用 -> | 引用
    s = re.sub(r"^>\s*(.+)$", r"| \1", s, flags=re.M)

    # 9. 分割线: --- 或 *** -> --------------------
    s = re.sub(r"^[ \t]*[-*_]{3,}[ \t]*$", r"--------------------", s, flags=re.M)

    # 10. 压缩 3 个以上的连续换行
    s = re.sub(r"\n{3,}", "\n\n", s)

    return s.strip()

def extract_text_from_segments(segments):
    lines = []
    for s in segments:
        if not isinstance(s, dict): continue
        st = s.get("type")
        sd = s.get("data", {}) or {}
        if st == "text":
            t = sd.get("text", "").strip()
            if t: lines.append(t)
        elif st == "at":
            qq = sd.get("qq", "")
            lines.append(f"@{qq}")
        elif st == "image":
            lines.append("[图片]")
        elif st == "record":
            lines.append("[语音消息]")
        elif st == "json":
            c = parse_json_card(sd.get("data"))
            if c: lines.append(c)
        elif st == "xml":
            c = parse_xml_card(sd.get("data"))
            if c: lines.append(c)
    return " ".join(lines).strip()


_record_dl_client: Optional[httpx.AsyncClient] = None


def _get_record_dl_client() -> httpx.AsyncClient:
    global _record_dl_client
    if _record_dl_client is None or _record_dl_client.is_closed:
        _record_dl_client = httpx.AsyncClient(timeout=15.0, verify=False, follow_redirects=True)
    return _record_dl_client


async def resolve_and_transcribe_record(
    ws,
    file_val: str = "",
    url_val: str = "",
    message_id=None,
) -> Optional[str]:
    """
    将 OneBot 语音消息 (record) 转换为文字：
    1. 通过 get_record(out_format='wav') 获取本地解码路径或 HTTP 下载直链，交由本地/云端 ASR 转写；
    2. 若以上失败且存在 message_id，降级调用 OneBot 扩展语音转文字接口 voice_msg_to_text。
    """
    if ASR_ENABLED:
        from ..tools.asr import ASR_CACHE_DIR, transcribe_audio_text
    else:
        ASR_CACHE_DIR = Path("/tmp/catgirl_asr_cache")
        transcribe_audio_text = None  # type: ignore[assignment]

    temp_download: Optional[Path] = None
    temp_get_record: Optional[Path] = None

    try:
        if ASR_ENABLED and (file_val or url_val):
            local_path: Optional[str] = None
            dl_url: str = html.unescape(url_val).strip() if (isinstance(url_val, str) and url_val.startswith("http")) else ""

            if file_val:
                try:
                    rec_resp = await call_api(
                        ws,
                        "get_record",
                        {"file": str(file_val), "out_format": "wav"},
                        timeout=15.0,
                    )
                    if rec_resp and rec_resp.get("status") == "ok" and isinstance(rec_resp.get("data"), dict):
                        d = rec_resp["data"]
                        cand_file = str(d.get("file") or "").strip()
                        if cand_file and os.path.isfile(cand_file):
                            local_path = cand_file
                            temp_get_record = Path(cand_file)
                        elif isinstance(d.get("url"), str) and d["url"].startswith("http"):
                            dl_url = html.unescape(d["url"]).strip()
                except Exception as e:
                    print(f"[-] get_record 调用异常: {e}")

            if not local_path and dl_url:
                try:
                    ASR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    temp_download = ASR_CACHE_DIR / f"qq_rec_{int(time.time() * 1000)}_{os.getpid()}.audio"
                    resp = await _get_record_dl_client().get(dl_url)
                    if resp.status_code == 200 and len(resp.content) > 256:
                        temp_download.write_bytes(resp.content)
                        local_path = str(temp_download)
                except Exception as e:
                    print(f"[-] 语音直链下载异常: {e}")

            if local_path:
                txt, err = await transcribe_audio_text(local_path, max_seconds=120)
                if txt:
                    return txt
                if err:
                    print(f"[-] QQ 语音 ASR 识别失败 ({err})，尝试兜底方案")

        if message_id is not None and str(message_id).strip():
            try:
                v2t_resp = await call_api(
                    ws,
                    "voice_msg_to_text",
                    {"message_id": message_id},
                    timeout=12.0,
                )
                if v2t_resp and v2t_resp.get("status") == "ok" and isinstance(v2t_resp.get("data"), dict):
                    t = str(v2t_resp["data"].get("text") or "").strip()
                    if t:
                        return t
            except Exception as e:
                print(f"[-] voice_msg_to_text 兜底调用异常: {e}")

        return None
    finally:
        if temp_download is not None:
            temp_download.unlink(missing_ok=True)
        # get_record 生成在 /tmp 下的临时解码 wav 仅清理确认属于 llbot 临时目录/扩展名为 .wav 的文件
        if temp_get_record is not None and "tmp" in str(temp_get_record).lower():
            try:
                temp_get_record.unlink(missing_ok=True)
            except Exception:
                pass


async def parse_forward_nodes(
    ws,
    nodes,
    depth: int = 0,
    max_depth: int = 3,
    root_forward_id=None,
    max_nodes: int = 25,
    voice_quota_limit: int = 3,
) -> Tuple[List[str], List[str]]:
    """
    递归解析合并转发节点列表 (全面支持嵌套合并转发、嵌套图包、多层嵌套与语音转写)
    返回: (文本摘要行列表, 图片直链列表)
    """
    if depth > max_depth or not isinstance(nodes, list) or not nodes:
        return [], []

    lines: List[str] = []
    forward_images: List[str] = []
    voice_quota = [max(0, int(voice_quota_limit))]

    async def _walk(node_list, sub_depth):
        if sub_depth > max_depth or not isinstance(node_list, list):
            return

        for m in node_list[:max_nodes]:
            if not isinstance(m, dict):
                continue
            # 兼容 {"type": "node", "data": {...}} 与已解包的 node dict
            if m.get("type") == "node" and isinstance(m.get("data"), dict):
                m = m["data"]

            sender_obj = m.get("sender") if isinstance(m.get("sender"), dict) else {}
            s_name = (
                sender_obj.get("card")
                or sender_obj.get("nickname")
                or m.get("nickname")
                or m.get("name")
                or "某人"
            )
            msg_body = m.get("message") if m.get("message") is not None else m.get("content")
            m_raw = m.get("raw_message", "") or ""
            if isinstance(msg_body, str) and not m_raw:
                m_raw = msg_body

            node_imgs = []
            node_texts = []
            node_records = []
            seen_nested_fids = set()

            # 1. 结构化 message / content 数组解析
            if isinstance(msg_body, list):
                for s in msg_body:
                    if not isinstance(s, dict):
                        continue
                    st = s.get("type")
                    sd = s.get("data", {}) or {}

                    if st in ["image", "mface", "marketface", "bface"]:
                        u = sd.get("url") or ""
                        f = sd.get("file") or ""
                        if u and isinstance(u, str) and u.startswith("http"):
                            clean_u = html.unescape(u).strip()
                            if clean_u not in node_imgs:
                                node_imgs.append(clean_u)
                        elif f and isinstance(f, str):
                            if f.startswith("http"):
                                clean_u = html.unescape(f).strip()
                                if clean_u not in node_imgs:
                                    node_imgs.append(clean_u)
                            else:
                                try:
                                    img_r = await call_api(ws, "get_image", {"file": f}, timeout=2.5)
                                    if img_r and isinstance(img_r.get("data"), dict) and img_r["data"].get("url"):
                                        direct_url = html.unescape(img_r["data"]["url"]).strip()
                                        if direct_url.startswith("http") and direct_url not in node_imgs:
                                            node_imgs.append(direct_url)
                                except Exception:
                                    pass

                    elif st == "record":
                        rec_file = str(sd.get("file") or "").strip()
                        rec_url = str(sd.get("url") or "").strip()
                        if rec_file or rec_url:
                            node_records.append((rec_file, rec_url, m.get("message_id")))

                    elif st == "forward":
                        # 核心突破：递归解构嵌套合并转发/嵌套图包
                        sub_content = sd.get("content")
                        sub_fid = sd.get("id")
                        if sub_fid:
                            seen_nested_fids.add(str(sub_fid).strip())
                        if isinstance(sub_content, list) and sub_content:
                            await _walk(sub_content, sub_depth + 1)
                        elif sub_fid and str(sub_fid).strip() != str(root_forward_id or ""):
                            sub_txt, sub_imgs = await get_forward_content(
                                ws,
                                sub_fid,
                                depth=sub_depth + 1,
                                max_depth=max_depth,
                                max_nodes=max_nodes,
                                voice_quota_limit=voice_quota[0],
                            )
                            if sub_txt:
                                node_texts.append(sub_txt)
                            for u in sub_imgs:
                                if u not in node_imgs:
                                    node_imgs.append(u)

                    elif st == "node":
                        sub_content = sd.get("content") or sd.get("message")
                        if isinstance(sub_content, list) and sub_content:
                            await _walk(sub_content, sub_depth + 1)

                    elif st == "text":
                        t = sd.get("text", "").strip()
                        if t:
                            node_texts.append(t)

                    elif st == "json":
                        c = parse_json_card(sd.get("data"))
                        if c:
                            node_texts.append(c)

                    elif st == "xml":
                        c = parse_xml_card(sd.get("data"))
                        if c:
                            node_texts.append(c)

            # 2. CQ 码兜底与纯文本兜底
            if not node_texts and m_raw:
                clean_raw = re.sub(r"\[CQ:[^]]+\]", "", m_raw).strip()
                if clean_raw:
                    node_texts.append(clean_raw)

            if m_raw:
                for match in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*url=([^,\]]+)", m_raw):
                    clean_u = html.unescape(match.group(1)).strip()
                    if clean_u not in node_imgs:
                        node_imgs.append(clean_u)

                for match in re.finditer(r"\[CQ:record,[^\]]+\]", m_raw):
                    cq_seg = match.group(0)
                    f_m = re.search(r"file=([^,\]]+)", cq_seg)
                    u_m = re.search(r"url=([^,\]]+)", cq_seg)
                    rec_f = html.unescape(f_m.group(1)).strip() if f_m else ""
                    rec_u = html.unescape(u_m.group(1)).strip() if u_m else ""
                    if (rec_f or rec_u) and (rec_f, rec_u, m.get("message_id")) not in node_records:
                        node_records.append((rec_f, rec_u, m.get("message_id")))

                for match in re.finditer(r"\[CQ:forward,id=([^,\]]+)\]", m_raw):
                    nested_fid = match.group(1).strip()
                    if nested_fid and nested_fid != str(root_forward_id or "") and nested_fid not in seen_nested_fids:
                        seen_nested_fids.add(nested_fid)
                        sub_txt, sub_imgs = await get_forward_content(
                            ws,
                            nested_fid,
                            depth=sub_depth + 1,
                            max_depth=max_depth,
                            max_nodes=max_nodes,
                            voice_quota_limit=voice_quota[0],
                        )
                        if sub_txt:
                            node_texts.append(sub_txt)
                        for u in sub_imgs:
                            if u not in node_imgs:
                                node_imgs.append(u)

            for rec_f, rec_u, rec_mid in node_records:
                if voice_quota[0] > 0:
                    voice_quota[0] -= 1
                    rec_txt = await resolve_and_transcribe_record(ws, rec_f, rec_u, message_id=rec_mid)
                    if rec_txt:
                        node_texts.append(f"[语音转文字]: {rec_txt}")
                    else:
                        node_texts.append("[语音消息，未能识别出文字]")
                else:
                    node_texts.append("[语音消息]")

            for u in node_imgs:
                if u not in forward_images:
                    forward_images.append(u)

            txt = " ".join(node_texts).strip()
            if node_imgs and not txt:
                txt = f"[图包图片 x{len(node_imgs)}]"
            elif node_imgs:
                txt += f" [附图 x{len(node_imgs)}]"

            if txt:
                lines.append(f"{s_name}: {txt}")

    await _walk(nodes, depth)
    return lines[:max_nodes], forward_images


async def get_forward_content(
    ws,
    forward_id,
    depth: int = 0,
    max_depth: int = 3,
    max_nodes: int = 25,
    voice_quota_limit: int = 3,
):
    """
    递归解构合并转发消息 (全面支持嵌套合并转发、嵌套图包、多层嵌套)
    """
    if depth > max_depth or not forward_id:
        return "", []

    resp = await call_api(ws, "get_forward_msg", {"id": str(forward_id)}, timeout=5.0)
    if not resp or resp.get("status") != "ok":
        return "", []

    data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
    messages = data.get("messages") or data.get("message") or data.get("nodes") or []
    lines, forward_images = await parse_forward_nodes(
        ws,
        messages,
        depth=depth,
        max_depth=max_depth,
        root_forward_id=str(forward_id),
        max_nodes=max_nodes,
        voice_quota_limit=voice_quota_limit,
    )
    if not lines and not forward_images:
        return "", []
    summary_header = "【嵌套合并转发内容】:" if depth > 0 else "【合并转发内容】:"
    return summary_header + "\n" + "\n".join(lines[:max_nodes]), forward_images

async def get_msg_content(ws, msg_id):
    """
    获取单条被引用消息的内容并完整提取文本、图片与嵌套合并转发
    """
    resp = await call_api(ws, "get_msg", {"message_id": msg_id})
    if not resp or resp.get("status") != "ok": return "", []
    data = resp.get("data", {})
    message_content = data.get("message", [])
    raw_str = data.get("raw_message", "")
    sub_imgs = []
    forward_texts = []
    record_items = []
    seen_fids = set()

    sender_info = data.get("sender", {}) or {}
    orig_sender = sender_info.get("card") or sender_info.get("nickname") or ""

    if isinstance(message_content, list):
        for s in message_content:
            if not isinstance(s, dict): continue
            st = s.get("type")
            sd = s.get("data", {}) or {}
            if st in ["image", "mface", "marketface", "bface"]:
                u = sd.get("url") or sd.get("file") or ""
                if isinstance(u, str) and u.startswith("http"):
                    sub_imgs.append(html.unescape(u).strip())
                elif sd.get("file"):
                    try:
                        img_r = await call_api(ws, "get_image", {"file": sd["file"]}, timeout=2.5)
                        if img_r and isinstance(img_r.get("data"), dict) and img_r["data"].get("url"):
                            direct_u = html.unescape(img_r["data"]["url"]).strip()
                            if direct_u.startswith("http"):
                                sub_imgs.append(direct_u)
                    except Exception:
                        pass
            elif st == "record":
                rec_f = str(sd.get("file") or "").strip()
                rec_u = str(sd.get("url") or "").strip()
                if (rec_f or rec_u) and (rec_f, rec_u) not in record_items:
                    record_items.append((rec_f, rec_u))
            elif st == "forward":
                fid = str(sd.get("id") or "").strip()
                if fid:
                    seen_fids.add(fid)
                sub_content = sd.get("content")
                parsed_inline = False
                if isinstance(sub_content, list) and sub_content:
                    f_lines, f_imgs = await parse_forward_nodes(
                        ws, sub_content, depth=0, max_depth=3, root_forward_id=fid or None
                    )
                    if f_lines:
                        forward_texts.append("【合并转发聊天记录】:\n" + "\n".join(f_lines[:25]))
                    if f_imgs:
                        sub_imgs.extend(f_imgs)
                    parsed_inline = bool(f_lines or f_imgs)
                if not parsed_inline and fid:
                    f_txt, f_imgs = await get_forward_content(ws, fid)
                    if f_txt:
                        forward_texts.append(f_txt)
                    sub_imgs.extend(f_imgs)

    if raw_str:
        for m in re.finditer(r"\[CQ:(?:image|mface|marketface)[^]]*url=([^,\]]+)", raw_str):
            sub_imgs.append(html.unescape(m.group(1)).strip())
        for m in re.finditer(r"\[CQ:record,[^\]]+\]", raw_str):
            cq_seg = m.group(0)
            f_m = re.search(r"file=([^,\]]+)", cq_seg)
            u_m = re.search(r"url=([^,\]]+)", cq_seg)
            rec_f = html.unescape(f_m.group(1)).strip() if f_m else ""
            rec_u = html.unescape(u_m.group(1)).strip() if u_m else ""
            if (rec_f or rec_u) and (rec_f, rec_u) not in record_items:
                record_items.append((rec_f, rec_u))
        for m in re.finditer(r"\[CQ:forward,id=([^,\]]+)\]", raw_str):
            fid = m.group(1).strip()
            if not fid or fid in seen_fids:
                continue
            seen_fids.add(fid)
            f_txt, f_imgs = await get_forward_content(ws, fid)
            if f_txt and f_txt not in forward_texts:
                forward_texts.append(f_txt)
            sub_imgs.extend(f_imgs)

    dedup_imgs = list(dict.fromkeys(sub_imgs))
    voice_transcripts = []
    for rec_f, rec_u in record_items[:2]:
        rec_txt = await resolve_and_transcribe_record(ws, rec_f, rec_u, message_id=msg_id)
        if rec_txt:
            voice_transcripts.append(rec_txt)

    text = ""
    if isinstance(message_content, list):
        text = extract_text_from_segments(message_content)
    if not text and raw_str:
        cards = _extract_cards_from_cq(raw_str)
        plain = re.sub(r"\[CQ:[^]]+\]", "", raw_str).strip()
        text = " ".join([x for x in ([plain] + cards) if x]).strip()

    if voice_transcripts:
        v_note = "；".join(voice_transcripts)
        if text == "[语音消息]" or not text:
            text = f"[语音消息]（语音转文字：{v_note}）"
        else:
            text = f"{text}\n[语音转文字]: {v_note}"
    elif record_items and not text:
        text = "[语音消息，未能识别出文字]"

    combined_lines = []
    if orig_sender and text:
        combined_lines.append(f"{orig_sender} 说: {text}")
    elif text:
        combined_lines.append(text)

    if forward_texts:
        if orig_sender and not text:
            combined_lines.append(f"【{orig_sender} 转发的聊天记录】:")
        combined_lines.extend(forward_texts)

    final_text = "\n".join(combined_lines).strip()
    return final_text, dedup_imgs

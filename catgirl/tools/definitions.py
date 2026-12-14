# -*- coding: utf-8 -*-
"""
Agent Function Calling 工具定义
"""

DRAW_SVG_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "draw_svg",
        "description": "绘制 SVG 矢量图并渲染为 PNG 图片，适用于架构图、流程图、对比卡片、数据示意图或线条涂鸦。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "图形主题，如 '系统架构图'"
                },
                "svg_code": {
                    "type": "string",
                    "description": "完整 SVG XML（含 xmlns='http://www.w3.org/2000/svg'、width、height、viewBox，中文字体推荐 WenQuanYi Micro Hei, sans-serif）。"
                }
            },
            "required": ["title", "svg_code"]
        }
    }
}

TAVILY_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "tavily_search",
        "description": "实时在互联网检索最新信息、即时新闻、时事进展、技术资讯、天气预报或专业事实数据。当用户询问最新时事、天气、日期事实或特定前沿内容时调用此工具。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词或短语"
                }
            },
            "required": ["query"]
        }
    }
}

SEND_VOICE_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "send_voice",
        "description": "合成猫娘原声 QQ 语音条。仅当用户明确要求发语音、语音朗读或撒娇语音时调用；台词建议 5~35 字，可用 '~' 和 '……' 控制语气停顿。",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "要朗诵的口语化语音台词（建议 5~35 字）。"
                },
                "voice": {
                    "type": "string",
                    "enum": ["tianmei", "shaonv", "yujie", "boy"],
                    "description": "音色：tianmei(甜美猫娘,默认)、shaonv(活泼少女)、yujie(温柔御姐)、boy(活力少年)。"
                }
            },
            "required": ["text"]
        }
    }
}

GENERATE_IMAGE_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "generate_image",
        "description": "AI 生图与参考图编辑工具：支持纯文本生成 2K 高清图像，也支持传入 1~3 张参考图进行局部改图、提取角色/画风特征重绘或多图融合。出图后会回传预览图供视觉自检，每轮仅在发现明显畸形、错字或严重偏题时允许重修 1 次。",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "清晰具体的画面描述（支持中英文）。使用参考图时用 图1、图2、图3 指代对应参考图，并明确写清「要改什么 / 要提取什么特征」以及「哪些元素保持不变」。"
                },
                "reference_image_indices": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "引用本轮消息中的 [输入图 N] 编号列表（从 1 开始，最多 3 张，如 [1] 或 [1, 2]）。改图或参考群友发的图时必传！"
                },
                "reference_image_urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "外部 HTTP/HTTPS 参考图直链列表（如搜索到的角色设定图，与 indices 合计最多 3 张）。"
                },
                "aspect_ratio": {
                    "type": "string",
                    "enum": ["auto", "1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                    "description": "目标画面宽高比，默认 auto（由模型或参考图自动决定）。"
                },
                "is_revision": {
                    "type": "boolean",
                    "description": "仅在对刚生成的图进行视觉自检并发现明显瑕疵时设为 true（每轮最多重修 1 次）。"
                },
                "edit_last_generated": {
                    "type": "boolean",
                    "description": "当 is_revision=true 时生效：设为 true 会把刚生成的图作为 图1 送去局部修补；设为 false 则从头重画。"
                }
            },
            "required": ["prompt"]
        }
    }
}

WORKSPACE_RUN_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "workspace_run",
        "description": "在会话隔离沙箱目录内执行命令或 Python 脚本（带超时保护，仅授权用户可用）。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "要在沙箱工作区中执行的终端或解释器命令，例如 'python3 script.py' 或 'ls -la'"
                }
            },
            "required": ["command"]
        }
    }
}

WORKSPACE_WRITE_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "workspace_write",
        "description": "在沙箱工作区中写入文件（受单文件体积与防路径穿越限制）。",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "相对路径文件名，例如 'calc.py' 或 'data/test.json'"
                },
                "content": {
                    "type": "string",
                    "description": "要写入的文件完整文本内容"
                }
            },
            "required": ["filename", "content"]
        }
    }
}

WORKSPACE_READ_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "workspace_read",
        "description": "从沙箱工作区中读取文件文本内容。受防逃逸检查限制。",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "要读取的文件相对路径名"
                }
            },
            "required": ["filename"]
        }
    }
}

WORKSPACE_LIST_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "workspace_list",
        "description": "列出当前沙箱工作区中的所有文件与目录清单及体积状态。",
        "parameters": {
            "type": "object",
            "properties": {}
        }
    }
}

FETCH_WEB_PAGE_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "fetch_web_page",
        "description": "访问并深度抓取指定网页的完整正文内容。当 tavily_search 检索到的摘要不够详尽，或者需要深入阅读某个搜索结果链接的具体技术细节、博客文章、完整设定、GitHub文档或长文报道时调用此工具。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要抓取阅读的目标网页完整 HTTP/HTTPS 链接"
                }
            },
            "required": ["url"]
        }
    }
}

SEARCH_MUSIC_CANDIDATES_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "search_music_candidates",
        "description": "检索曲库多个候选版本（含版本后缀、时长、副歌起唱秒数与编号ID）。当用户指定版本偏好（如DJ版、副歌直接开唱、Live版）时先调用此工具。",
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "歌曲名或关键词，如 '心墙 DJ'、'晴天'"
                }
            },
            "required": ["keyword"]
        }
    }
}

PLAY_MUSIC_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "play_music",
        "description": "以 QQ 原生语音气泡点歌播放音频；传入 search_music_candidates 获得的 music_id 可精准播放指定版本，或传 keyword 搜索播放。",
        "parameters": {
            "type": "object",
            "properties": {
                "music_id": {
                    "type": "string",
                    "description": "候选版本编号ID，如 '142705065'。"
                },
                "keyword": {
                    "type": "string",
                    "description": "歌曲名或 '歌名 歌手'，如 '晴天'"
                }
            }
        }
    }
}

ANALYZE_BILIBILI_VIDEO_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "analyze_bilibili_video",
        "description": "解析 B站视频，抓取字幕/口播台词、关键帧画面与弹幕并生成带时间轴和观后感的深度总结。既支持直接传视频链接/BV号/b23.tv/bili2233.cn 短链，也支持从 B站截图里提取视频标题(title)与 UP主昵称(uploader)自动检索锁定后解析。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "B站视频链接、短链或 BV号（有链接或截图里印了 BV号时优先填此项），如 'BV1QF4m1M7Vd' 或 'https://www.bilibili.com/video/...'"
                },
                "title": {
                    "type": "string",
                    "description": "当仅有 B站截图/文字而没有链接或 BV号时，传入视频标题供自动检索定位"
                },
                "uploader": {
                    "type": "string",
                    "description": "视频 UP主昵称（可选，配合 title 使用可大幅提高精准锁定率）"
                },
                "focus_prompt": {
                    "type": "string",
                    "description": "用户关心的分析侧重点（可选）"
                }
            }
        }
    }
}

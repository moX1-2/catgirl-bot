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
        "description": "【方案B：AI 绘画大模型 (gemini-3.1-flash-image 结构化生图引擎)】并发生成 2 张候选图供视觉自检比选 (Best-of-N)。采用结构化字段由你直接指定画面类别、主体、动作与场景，系统将自动确定性加载对应领域的物理与解剖守卫！",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "enum": [
                        "sports_athletics",
                        "multi_character_intimate",
                        "single_character_portrait",
                        "general_anime_art"
                    ],
                    "description": "画面语义分类 (至关重要！): sports_athletics(球类/运动竞技，将自动激活严格单球物理守卫); multi_character_intimate(双人/多人亲密互动，如接吻/拥抱，自动激活侧颜防融化与肢体防粘连守卫); single_character_portrait(单人立绘，激活动态姿态与电影构图); general_anime_art(通用插画/风景)"
                },
                "subject": {
                    "type": "string",
                    "description": "画面核心主体（如：昔涟与爱莉希雅、流萤、琪亚娜与芽衣）"
                },
                "action_and_pose": {
                    "type": "string",
                    "description": "角色的生动具体动作与姿态（如：昔涟飞身扑救、爱莉希雅起跳扣杀；双人亲吻必须采用侧颜视角 profile view 避免五官融化）"
                },
                "setting_and_scene": {
                    "type": "string",
                    "description": "用户指定的具体背景与环境（如：夏日阳光沙滩排球场、微风草地、夕阳天台），背景会被严格锁定，防止被参考图污染！"
                },
                "reference_image_url": {
                    "type": "string",
                    "description": "官方参考图 HTTP/HTTPS 直链（用于角色发型/配色对齐，背景会被自动隔离）"
                },
                "prompt": {
                    "type": "string",
                    "description": "补充的画面氛围、光影与英文细节提示词（可选）"
                }
            },
            "required": ["category", "subject", "action_and_pose"]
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
        "description": "解析 B站视频（BV号、av号、bilibili.com/video/ 或 b23.tv 短链），抓取元信息、关键帧画面与弹幕并生成带时间轴、分镜细节和观后感的深度总结。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "B站视频链接或BV号，如 'BV1QF4m1M7Vd' 或 'https://www.bilibili.com/video/...'"
                },
                "focus_prompt": {
                    "type": "string",
                    "description": "用户关心的分析侧重点（可选）"
                }
            },
            "required": ["url"]
        }
    }
}

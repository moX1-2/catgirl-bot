# -*- coding: utf-8 -*-
"""
小橘 Agent 基础配置与运行常量
支持从系统环境变量或 .env 文件加载，所有敏感信息均已解耦
"""

import os
import uuid

# 自动寻找并加载 .env 配置文件 (兼容本地开发与生产部署)
_possible_env_paths = [
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    os.path.join(os.getcwd(), ".env")
]

for _env_path in _possible_env_paths:
    if os.path.isfile(_env_path):
        try:
            with open(_env_path, "r", encoding="utf-8") as _f:
                for _line in _f:
                    _line = _line.strip()
                    if _line and not _line.startswith("#") and "=" in _line:
                        _k, _v = _line.split("=", 1)
                        os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))
        except Exception:
            pass
        break

# 大模型 API 配置 (OpenAI 协议兼容，如 Gemini、DeepSeek、GPT 等)
API_KEY = os.getenv("LLM_API_KEY", "")
BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
MODEL_NAME = os.getenv("LLM_MODEL_NAME", "gemini-3.8-flash-medium")
IMAGE_GEN_MODEL = os.getenv("IMAGE_GEN_MODEL", "MiniMax-H3-Image").strip()
IMAGE_GEN_PROVIDER = os.getenv("IMAGE_GEN_PROVIDER", "minimax").strip().lower()  # "minimax" | "openai_chat"
IMAGE_GEN_BASE_URL = os.getenv("IMAGE_GEN_BASE_URL", "https://api.minimaxi.com/v1").strip()
IMAGE_GEN_API_KEY = os.getenv("IMAGE_GEN_API_KEY", "").strip() or os.getenv("MINIMAX_API_KEY", "").strip()
IMAGE_GEN_AREA = os.getenv("IMAGE_GEN_AREA", "2K").strip().upper()
IMAGE_GEN_OUTPUT_FORMAT = os.getenv("IMAGE_GEN_OUTPUT_FORMAT", "jpeg").strip().lower()
IMAGE_GEN_TIMEOUT = float(os.getenv("IMAGE_GEN_TIMEOUT", "240.0"))
IMAGE_GEN_MAX_PER_MINUTE = int(os.getenv("IMAGE_GEN_MAX_PER_MINUTE", "4"))
IMAGE_GEN_CANDIDATES = int(os.getenv("IMAGE_GEN_CANDIDATES", "1"))
IMAGE_GEN_MAX_REF_IMAGES = int(os.getenv("IMAGE_GEN_MAX_REF_IMAGES", "3"))
IMAGE_GEN_DAILY_LIMIT = int(os.getenv("IMAGE_GEN_DAILY_LIMIT", "10"))
IMAGE_GEN_DAILY_REVISE_LIMIT = int(os.getenv("IMAGE_GEN_DAILY_REVISE_LIMIT", "5"))
# AI 生图功能总开关 (默认关闭；启用 MiniMax-H3-Image 时在 .env 设 IMAGE_GEN_ENABLED=true)
IMAGE_GEN_ENABLED = os.getenv("IMAGE_GEN_ENABLED", "false").lower() in ("true", "1", "yes")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "60.0"))  # 异步请求超时时间 (秒)
LLM_STREAM = os.getenv("LLM_STREAM", "true").lower() in ("true", "1", "yes")  # 开启流式响应，有 chunk 持续返回就不算超时
LLM_STREAM_IDLE_TIMEOUT = float(os.getenv("LLM_STREAM_IDLE_TIMEOUT", "60.0"))  # 流式相邻 chunk 最大静默间隔 (秒)
LLM_STREAM_MAX_TOTAL_TIMEOUT = float(os.getenv("LLM_STREAM_MAX_TOTAL_TIMEOUT", "360.0"))  # 单次流式生成总时长硬上限 (秒)
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "1"))
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "4096"))
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "medium").strip().lower()
LLM_PROTOCOL = os.getenv("LLM_PROTOCOL", "google").lower()  # "google" (推荐: 支持原生视频/原生音频/思维链) | "openai" (通用兼容)
AGENT_MAX_TOOL_ROUNDS = int(os.getenv("AGENT_MAX_TOOL_ROUNDS", "12"))
BILIBILI_VIDEO_ENABLED = os.getenv("BILIBILI_VIDEO_ENABLED", "true").lower() in ("true", "1", "yes")
BILIBILI_VIDEO_MAX_FRAMES = int(os.getenv("BILIBILI_VIDEO_MAX_FRAMES", "8"))
BILIBILI_VIDEO_MODEL = os.getenv("BILIBILI_VIDEO_MODEL", "").strip()
BILIBILI_VIDEO_TIMEOUT = float(os.getenv("BILIBILI_VIDEO_TIMEOUT", "180.0"))
BILIBILI_SESSDATA = os.getenv("BILIBILI_SESSDATA", "").strip()

# 语音识别 (ASR) 配置：用于 QQ 语音消息转文字 & B站无字幕视频音轨识别
ASR_ENABLED = os.getenv("ASR_ENABLED", "true").lower() in ("true", "1", "yes")
ASR_PROVIDER = os.getenv("ASR_PROVIDER", "auto").strip().lower()  # auto | local | openai | off
ASR_LOCAL_MODEL_DIR = os.getenv("ASR_LOCAL_MODEL_DIR", "/home/ubuntu/catgirl_models/sense-voice-int8").strip()
ASR_LOCAL_VAD_PATH = os.getenv("ASR_LOCAL_VAD_PATH", "/home/ubuntu/catgirl_models/silero_vad.onnx").strip()
ASR_LOCAL_THREADS = int(os.getenv("ASR_LOCAL_THREADS", "2"))
ASR_LOCAL_LANGUAGE = os.getenv("ASR_LOCAL_LANGUAGE", "auto").strip()
ASR_API_BASE = os.getenv("ASR_API_BASE", "").strip()
ASR_API_KEY = os.getenv("ASR_API_KEY", "").strip()
ASR_MODEL = os.getenv("ASR_MODEL", "FunAudioLLM/SenseVoiceSmall").strip()
ASR_TIMEOUT = float(os.getenv("ASR_TIMEOUT", "120.0"))
ASR_MAX_VIDEO_SECONDS = int(os.getenv("ASR_MAX_VIDEO_SECONDS", "600"))
LLM_RATE_LIMIT_RETRIES = int(os.getenv("LLM_RATE_LIMIT_RETRIES", "4"))  # 429/5xx 最大重试次数
LLM_RETRY_BASE_DELAY = float(os.getenv("LLM_RETRY_BASE_DELAY", "2.0"))  # 首次退避等待 (秒)
LLM_RETRY_MAX_DELAY = float(os.getenv("LLM_RETRY_MAX_DELAY", "20.0"))   # 单次退避上限 (秒)
LLM_RETRY_JITTER = float(os.getenv("LLM_RETRY_JITTER", "0.2"))           # 随机抖动比例 (0~1)
LLM_MAX_CONCURRENCY = int(os.getenv("LLM_MAX_CONCURRENCY", "1"))         # 同一进程同时发往上游的请求数
LLM_FALLBACK_ENABLED = os.getenv("LLM_FALLBACK_ENABLED", "true").lower() in ("true", "1", "yes")
LLM_FALLBACK_API_KEY = os.getenv("LLM_FALLBACK_API_KEY", API_KEY)
LLM_FALLBACK_BASE_URL = os.getenv("LLM_FALLBACK_BASE_URL", "https://opencode.ai/inference/go/openai/v1")
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "deepseek-v4.1-flash")
LLM_FALLBACK_COOLDOWN = float(os.getenv("LLM_FALLBACK_COOLDOWN", "60.0"))

# 上游网关鉴权方言与路由头 (适配官方 / 中转 / opencode zen·go 等不同网关)
LLM_AUTH_STYLE = os.getenv("LLM_AUTH_STYLE", "query").lower()     # "query" => ?key=xxx | "bearer" => Authorization: Bearer
LLM_SESSION_HEADER = os.getenv("LLM_SESSION_HEADER", "").strip()  # 上游强制要求的会话路由头名, 如 x-opencode-session
LLM_EXTRA_HEADERS = os.getenv("LLM_EXTRA_HEADERS", "").strip()    # 额外请求头 (JSON 字符串), 如 {"X-Foo": "bar"}
LLM_SESSION_ID = os.getenv("LLM_SESSION_ID", "").strip() or uuid.uuid4().hex  # 会话 ID (进程内固定, 便于上游路由与缓存命中)

# QQ 与 OneBot 11 协议配置
BOT_QQ = os.getenv("BOT_QQ", "")
ADMIN_QQ = os.getenv("ADMIN_QQ", "")
ONEBOT_WS_URI = os.getenv("ONEBOT_WS_URI", "ws://127.0.0.1:3001")

# 多模态会话配置
MAX_IMAGES_PER_TURN = int(os.getenv("MAX_IMAGES_PER_TURN", "16"))
MAX_HISTORY_TURNS = int(os.getenv("MAX_HISTORY_TURNS", "7"))
SESSION_EXPIRE_SECONDS = int(os.getenv("SESSION_EXPIRE_SECONDS", "600"))
GROUP_SESSION_MODE = os.getenv("GROUP_SESSION_MODE", "user")  # "user" 为单人隔离模式, "group" 为全群共享
GROUP_CONTEXT_LIMIT = int(os.getenv("GROUP_CONTEXT_LIMIT", "20"))

# 心跳保活
ENABLE_HEARTBEAT = os.getenv("ENABLE_HEARTBEAT", "true").lower() in ("true", "1", "yes")
HEARTBEAT_INTERVAL = int(os.getenv("HEARTBEAT_INTERVAL", "300"))

# 长回复折叠配置 (文本过长时自动打包为一条合并转发聊天记录，保持群聊整洁)
FORWARD_FOLD_ENABLED = os.getenv("FORWARD_FOLD_ENABLED", "true").lower() in ("true", "1", "yes")
FORWARD_FOLD_THRESHOLD = int(os.getenv("FORWARD_FOLD_THRESHOLD", "260"))  # 超过260字自动收起
FORWARD_FOLD_LINES = int(os.getenv("FORWARD_FOLD_LINES", "6"))           # 超过6行自动收起

# 语音合成 (TTS) 双引擎配置 (支持 海螺/MiniMax 旗舰语音 与 Gemini 3.8 Flash TTS 自动无缝降级)
# 1. 海螺 AI / MiniMax 语音配置 (前往 platform.minimaxi.com 免费注册获取，音色极佳)
MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")
MINIMAX_GROUP_ID = os.getenv("MINIMAX_GROUP_ID", "")
MINIMAX_VOICE_ID = os.getenv("MINIMAX_VOICE_ID", "female-tianmei")  # 招牌甜美少女/猫娘音色
MINIMAX_PITCH = int(os.getenv("MINIMAX_PITCH", "2"))               # +2 半音升调 (试听方案B锁定，元气娇俏)
MINIMAX_SPEED = float(os.getenv("MINIMAX_SPEED", "1.08"))          # 1.08x 轻快轻灵语速 (试听方案B锁定)
MINIMAX_EMOTION = os.getenv("MINIMAX_EMOTION", "happy")            # 元气开朗情绪特征

# 2. Gemini 3.8 Flash TTS 备选引擎 (当未配置海螺 Key 时自动启用)
GEMINI_TTS_KEY = os.getenv("GEMINI_TTS_KEY", "")
TTS_PITCH_FACTOR = float(os.getenv("TTS_PITCH_FACTOR", "1.15"))

# Tavily 搜索密钥池 (支持逗号分隔多个 Key 自动故障转移)
_tavily_raw = os.getenv("TAVILY_KEYS", "")
if _tavily_raw:
    TAVILY_KEYS = [k.strip() for k in _tavily_raw.split(",") if k.strip()]
else:
    TAVILY_KEYS = []

# 临时工作区与隔离沙箱配置 (安全路径防逃逸、配额防打爆、超时强杀、生命周期全自动释放)
WORKSPACE_BASE_DIR = os.getenv("WORKSPACE_BASE_DIR", "/tmp/catgirl_workspaces")
WORKSPACE_MAX_FILE_SIZE_MB = int(os.getenv("WORKSPACE_MAX_FILE_SIZE_MB", "5"))   # 单文件最大 5MB
WORKSPACE_MAX_TOTAL_MB = int(os.getenv("WORKSPACE_MAX_TOTAL_MB", "30"))          # 单工作区总额 30MB
WORKSPACE_CMD_TIMEOUT_SEC = float(os.getenv("WORKSPACE_CMD_TIMEOUT_SEC", "15.0")) # 命令执行超时 15秒
WORKSPACE_TTL_SECONDS = int(os.getenv("WORKSPACE_TTL_SECONDS", "1800"))           # 闲置半小时自动彻底清理释放
_ws_allowed_raw = os.getenv("WORKSPACE_ALLOWED_USERS", "")
WORKSPACE_ALLOWED_USERS = [x.strip() for x in _ws_allowed_raw.split(",") if x.strip()]

# 定时群聊主动冒泡 ("水群") 配置 (UTC+8 12:00 ~ 次日 01:00, 默认每分钟 1/60 概率, 冷却 3 分钟)
AMBIENT_CHAT_ENABLED = os.getenv("AMBIENT_CHAT_ENABLED", "true").lower() in ("true", "1", "yes")
AMBIENT_CHAT_START_HOUR = int(os.getenv("AMBIENT_CHAT_START_HOUR", "12"))
AMBIENT_CHAT_END_HOUR = int(os.getenv("AMBIENT_CHAT_END_HOUR", "1"))
AMBIENT_CHAT_INTERVAL_SECONDS = int(os.getenv("AMBIENT_CHAT_INTERVAL_SECONDS", "60"))
AMBIENT_CHAT_PROBABILITY = float(os.getenv("AMBIENT_CHAT_PROBABILITY", str(1.0 / 60.0)))
AMBIENT_CHAT_COOLDOWN_SECONDS = int(os.getenv("AMBIENT_CHAT_COOLDOWN_SECONDS", "180"))
_ambient_groups_raw = os.getenv("AMBIENT_CHAT_GROUPS", "")
AMBIENT_CHAT_GROUPS = [x.strip() for x in _ambient_groups_raw.split(",") if x.strip()]

# 速率限制配置
TAVILY_MAX_PER_MINUTE = int(os.getenv("TAVILY_MAX_PER_MINUTE", "10"))
TAVILY_MIN_INTERVAL = float(os.getenv("TAVILY_MIN_INTERVAL", "1.0"))
DM_LIMIT_PER_MINUTE = int(os.getenv("DM_LIMIT_PER_MINUTE", "5"))

# 关键词唤醒概率
FISH_TRIGGER_PROBABILITY = float(os.getenv("FISH_TRIGGER_PROBABILITY", "0.0"))  # 「鱼」关键词概率唤醒 (已停用置 0, 节约额度; 触发逻辑见 dispatcher.py)

# 群聊触发回复前的表情回应 (默认贴 👌 128076，回复后保持不动)
ACK_EMOJI_ENABLED = os.getenv("ACK_EMOJI_ENABLED", "true").lower() in ("true", "1", "yes")
ACK_EMOJI_ID = os.getenv("ACK_EMOJI_ID", "128076").strip()

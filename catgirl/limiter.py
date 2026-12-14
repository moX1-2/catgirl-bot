# -*- coding: utf-8 -*-
"""
速率限制器与黑名单管理模块
包含 Tavily 搜索速率限制、陌生人私聊保护限制以及防 Bot 回声/死循环的持久化黑名单
"""

import os
import json
import time
from datetime import datetime, timezone, timedelta
from collections import defaultdict, deque
from typing import Set, List, Optional, Dict, Any
from .config import (
    TAVILY_MAX_PER_MINUTE,
    TAVILY_MIN_INTERVAL,
    DM_LIMIT_PER_MINUTE,
    IMAGE_GEN_MAX_PER_MINUTE,
    IMAGE_GEN_DAILY_LIMIT,
    IMAGE_GEN_DAILY_REVISE_LIMIT,
    ADMIN_QQ,
    WORKSPACE_ALLOWED_USERS,
)

class TavilySearchRateLimiter:
    """搜索速率限制器：1 分钟最多 10 次，且保证最小间隔"""
    def __init__(self, max_per_minute=TAVILY_MAX_PER_MINUTE, min_interval=TAVILY_MIN_INTERVAL):
        self.max_per_minute = max_per_minute
        self.min_interval = min_interval
        self.timestamps = deque()
        self.last_search_time = 0.0

    def allow(self) -> tuple[bool, str]:
        now = time.time()
        while self.timestamps and self.timestamps[0] <= now - 60.0:
            self.timestamps.popleft()
        if len(self.timestamps) >= self.max_per_minute:
            return False, f"阿橘搜索太频繁啦喵（1分钟内已达 {self.max_per_minute} 次上限），稍等半分钟再试喵！"
        self.timestamps.append(now)
        self.last_search_time = now
        return True, ""

class DmRateLimiter:
    """私聊速率限制：非好友/陌生人限制每分钟最多 5 条消息"""
    def __init__(self, limit=DM_LIMIT_PER_MINUTE, window=60.0):
        self.limit = limit
        self.window = window
        self.records = defaultdict(deque)

    def check_and_record(self, user_id: str, is_friend: bool = False) -> tuple[bool, str]:
        if is_friend:
            return True, ""
        now = time.time()
        dq = self.records[str(user_id)]
        while dq and dq[0] <= now - self.window:
            dq.popleft()
        if len(dq) >= self.limit:
            return False, "喵呜...私聊太快啦！阿橘的脑袋要冒烟了喵，一分钟只能发 5 条消息哦，稍等一下再找我吧~"
        dq.append(now)
        return True, ""


class ImageGenerationRateLimiter:
    """绘画限频与持久化 UTC+8 日配额管理器：全服每天默认 10 张 + 重修 5 次，管理员豁免"""

    def __init__(
        self,
        max_per_minute: int = IMAGE_GEN_MAX_PER_MINUTE,
        daily_limit: int = IMAGE_GEN_DAILY_LIMIT,
        daily_revise_limit: int = IMAGE_GEN_DAILY_REVISE_LIMIT,
        file_path: Optional[str] = None,
    ):
        self.max_per_minute = max(1, int(max_per_minute))
        self.daily_limit = max(1, int(daily_limit))
        self.daily_revise_limit = max(0, int(daily_revise_limit))
        self.timestamps = deque()
        if file_path is None:
            file_path = os.getenv(
                "IMAGE_QUOTA_FILE",
                os.path.join(os.path.dirname(__file__), "image_quota.json"),
            )
        self.file_path = file_path
        self._tz = timezone(timedelta(hours=8))
        self.date = self._today_str()
        self.gen_used = 0
        self.revise_used = 0
        self.admin_gen_used = 0
        self.admin_revise_used = 0
        self.load()

    def _today_str(self) -> str:
        return datetime.now(self._tz).strftime("%Y-%m-%d")

    def load(self) -> None:
        today = self._today_str()
        if os.path.isfile(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("date") == today:
                    self.date = today
                    self.gen_used = max(0, int(data.get("gen_used", 0)))
                    self.revise_used = max(0, int(data.get("revise_used", 0)))
                    self.admin_gen_used = max(0, int(data.get("admin_gen_used", 0)))
                    self.admin_revise_used = max(0, int(data.get("admin_revise_used", 0)))
                    return
            except Exception as e:
                print(f"[-] 读取生图日配额文件失败: {e}")
        self.date = today
        self.gen_used = 0
        self.revise_used = 0
        self.admin_gen_used = 0
        self.admin_revise_used = 0

    def save(self) -> None:
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "date": self.date,
                        "gen_used": self.gen_used,
                        "revise_used": self.revise_used,
                        "admin_gen_used": self.admin_gen_used,
                        "admin_revise_used": self.admin_revise_used,
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception as e:
            print(f"[-] 保存生图日配额文件失败: {e}")

    def _ensure_today(self) -> None:
        today = self._today_str()
        if self.date != today:
            self.date = today
            self.gen_used = 0
            self.revise_used = 0
            self.admin_gen_used = 0
            self.admin_revise_used = 0
            self.save()

    @staticmethod
    def is_admin(user_id: Optional[str]) -> bool:
        if not ADMIN_QQ or not user_id:
            return False
        return str(user_id).strip() == str(ADMIN_QQ).strip()

    def can_revise(self, user_id: Optional[str] = None) -> bool:
        self._ensure_today()
        if self.is_admin(user_id):
            return True
        return self.revise_used < self.daily_revise_limit

    def allow(
        self,
        count: int = 1,
        user_id: Optional[str] = None,
        is_revision: bool = False,
    ) -> tuple[bool, str]:
        self._ensure_today()
        count = max(1, int(count))

        if self.is_admin(user_id):
            if is_revision:
                self.admin_revise_used += count
            else:
                self.admin_gen_used += count
            self.save()
            return True, ""

        now = time.time()
        while self.timestamps and self.timestamps[0] <= now - 60.0:
            self.timestamps.popleft()
        if len(self.timestamps) + count > self.max_per_minute:
            wait_sec = int(60.0 - (now - self.timestamps[0])) + 1 if self.timestamps else 15
            return (
                False,
                f"阿橘画画爪子要冒烟啦喵（1分钟最多 {self.max_per_minute} 张），还需冷却 {wait_sec} 秒喵！",
            )

        if is_revision:
            if self.revise_used + count > self.daily_revise_limit:
                return (
                    False,
                    f"今日全局生图重修次数已达上限 ({self.revise_used}/{self.daily_revise_limit})，明天 00:00 (UTC+8) 刷新喵~",
                )
            self.revise_used += count
        else:
            if self.gen_used + count > self.daily_limit:
                return (
                    False,
                    f"今日全局 AI 生图额度已用完 ({self.gen_used}/{self.daily_limit})，明天 00:00 (UTC+8) 刷新喵~ 如需架构图/流程图可以让我用矢量绘图画给你哦！",
                )
            self.gen_used += count

        for _ in range(count):
            self.timestamps.append(now)
        self.save()
        return True, ""

    def refund(
        self,
        count: int = 1,
        user_id: Optional[str] = None,
        is_revision: bool = False,
    ) -> None:
        self._ensure_today()
        count = max(1, int(count))
        if self.is_admin(user_id):
            if is_revision:
                self.admin_revise_used = max(0, self.admin_revise_used - count)
            else:
                self.admin_gen_used = max(0, self.admin_gen_used - count)
        else:
            if is_revision:
                self.revise_used = max(0, self.revise_used - count)
            else:
                self.gen_used = max(0, self.gen_used - count)
        self.save()

    def get_status(self) -> Dict[str, Any]:
        self._ensure_today()
        return {
            "date": self.date,
            "gen_used": self.gen_used,
            "daily_limit": self.daily_limit,
            "gen_remaining": max(0, self.daily_limit - self.gen_used),
            "revise_used": self.revise_used,
            "daily_revise_limit": self.daily_revise_limit,
            "revise_remaining": max(0, self.daily_revise_limit - self.revise_used),
            "admin_gen_used": self.admin_gen_used,
            "admin_revise_used": self.admin_revise_used,
        }

    def format_status_text(self, is_admin_viewer: bool = False) -> str:
        st = self.get_status()
        base = (
            f"今日全服生图剩余 {st['gen_remaining']}/{st['daily_limit']} 张"
            f"（已用 {st['gen_used']}），重修剩余 {st['revise_remaining']}/{st['daily_revise_limit']} 次"
        )
        if is_admin_viewer:
            base += f"｜管理员今日已调用 {st['admin_gen_used']}+{st['admin_revise_used']} 张（豁免计费上限）"
        return base

    def reset_today(self) -> None:
        self.date = self._today_str()
        self.gen_used = 0
        self.revise_used = 0
        self.admin_gen_used = 0
        self.admin_revise_used = 0
        self.timestamps.clear()
        self.save()

class BlacklistManager:
    """持久化黑名单管理器，防止恶意刷屏与 Bot 间互相对话/回声死循环"""
    def __init__(self, file_path=None):
        if file_path is None:
            file_path = os.getenv("BLACKLIST_FILE", os.path.join(os.path.dirname(__file__), "blacklist.json"))
        self.file_path = file_path
        self.blocked_users: Set[str] = set()
        self.load()

    def load(self):
        if os.path.isfile(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.blocked_users = set(str(x).strip() for x in data if str(x).strip())
            except Exception as e:
                print(f"[-] 读取黑名单文件失败: {e}")

    def save(self):
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(sorted(list(self.blocked_users)), f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[-] 保存黑名单文件失败: {e}")

    def is_blocked(self, user_id: str) -> bool:
        return str(user_id).strip() in self.blocked_users

    def block(self, user_id: str) -> bool:
        u = str(user_id).strip()
        if not u:
            return False
        if u not in self.blocked_users:
            self.blocked_users.add(u)
            self.save()
            return True
        return False

    def unblock(self, user_id: str) -> bool:
        u = str(user_id).strip()
        if u in self.blocked_users:
            self.blocked_users.remove(u)
            self.save()
            return True
        return False

    def list_all(self) -> List[str]:
        return sorted(list(self.blocked_users))


class WorkspaceAuthManager:
    """持久化沙箱工作区权限管理器 (仅 ADMIN_QQ 与白名单用户可用)"""
    def __init__(self, file_path=None):
        if file_path is None:
            file_path = os.getenv(
                "WORKSPACE_ALLOWLIST_FILE",
                os.path.join(os.path.dirname(__file__), "workspace_allowlist.json"),
            )
        self.file_path = file_path
        self.allowed_users: Set[str] = set()
        self.load()

    def load(self):
        if os.path.isfile(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.allowed_users = set(str(x).strip() for x in data if str(x).strip())
            except Exception as e:
                print(f"[-] 读取工作区白名单失败: {e}")

    def save(self):
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                json.dump(sorted(list(self.allowed_users)), f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[-] 保存工作区白名单失败: {e}")

    def is_authorized(self, user_id: str) -> bool:
        u = str(user_id).strip()
        if not u:
            return False
        if ADMIN_QQ and u == str(ADMIN_QQ).strip():
            return True
        if u in WORKSPACE_ALLOWED_USERS:
            return True
        return u in self.allowed_users

    def allow(self, user_id: str) -> bool:
        u = str(user_id).strip()
        if not u:
            return False
        if u not in self.allowed_users:
            self.allowed_users.add(u)
            self.save()
            return True
        return False

    def revoke(self, user_id: str) -> bool:
        u = str(user_id).strip()
        if u in self.allowed_users:
            self.allowed_users.remove(u)
            self.save()
            return True
        return False

    def list_all(self) -> List[str]:
        combined = set(self.allowed_users) | set(WORKSPACE_ALLOWED_USERS)
        if ADMIN_QQ and str(ADMIN_QQ).strip():
            combined.add(str(ADMIN_QQ).strip())
        return sorted(combined)


# 模块单例
search_limiter = TavilySearchRateLimiter()
dm_limiter = DmRateLimiter()
blacklist_manager = BlacklistManager()
image_limiter = ImageGenerationRateLimiter()
workspace_auth = WorkspaceAuthManager()

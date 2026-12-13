# -*- coding: utf-8 -*-
"""
小橘 Agent QQ Bot 服务主入口
"""

import json
import asyncio
import websockets
from .config import (
    BOT_QQ,
    ONEBOT_WS_URI,
    ENABLE_HEARTBEAT,
    HEARTBEAT_INTERVAL
)
from .onebot.client import call_api, pending_requests, drop_pending_requests
from .handlers.dispatcher import process_message_event, process_notice_event, cleanup_idle_session_locks
from .agent.history import chat_histories, cleanup_expired_sessions
from .agent.ambient import ambient_chat_worker
from .workspace import workspace_manager

async def ws_receiver(ws, event_queue: asyncio.Queue):
    """WebSocket 接收协程，将 OneBot 事件路由到工作队列"""
    try:
        async for message in ws:
            try:
                data = json.loads(message)
                if "echo" in data:
                    echo_id = data["echo"]
                    if echo_id in pending_requests:
                        await pending_requests[echo_id].put(data)
                elif data.get("post_type") in ["message", "notice"]:
                    await event_queue.put(data)
            except Exception as e:
                print(f"[-] 解析事件异常: {e}")
    except websockets.exceptions.ConnectionClosed:
        pass

async def event_worker(ws, event_queue: asyncio.Queue):
    """事件处理工作协程，异步派发各类型事件"""
    while True:
        event = await event_queue.get()
        pt = event.get("post_type")
        if pt == "message":
            asyncio.create_task(process_message_event(ws, event))
        elif pt == "notice":
            asyncio.create_task(process_notice_event(ws, event))
        event_queue.task_done()


async def workspace_cleaner_worker():
    """定时沙箱工作区、过期会话与空闲锁垃圾回收协程 (每10分钟执行一次)"""
    while True:
        await asyncio.sleep(600)
        try:
            workspace_manager.cleanup_expired_workspaces()
            cleanup_expired_sessions()
            cleanup_idle_session_locks(set(chat_histories.keys()))
        except Exception as e:
            print(f"[-] 垃圾回收异常: {e}")

async def heartbeat_worker(ws):
    """定时保活探测协程 (轻量 RPC 探测，不再向 BOT_QQ 发送无意义私聊消息)"""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        try:
            resp = await call_api(ws, "get_status", {}, timeout=5.0)
            if not resp or resp.get("status") != "ok":
                print(f"[-] OneBot 心跳探测异常: {resp}")
        except Exception as e:
            print(f"[-] 发送心跳异常: {e}")

async def main():
    """主调度循环，具备网络异常自动重连机制"""
    print(f"[*] 正在启动 DSH 自主 Agent QQ Bot (账号: {BOT_QQ})...")
    while True:
        try:
            async with websockets.connect(ONEBOT_WS_URI, ping_interval=20, ping_timeout=10) as ws:
                drop_pending_requests()
                print(f"[+] 成功连接 OneBot 11 ({ONEBOT_WS_URI})！")
                print(f"[+] DSH 模块化架构已加载 (UTC+8墙钟 / Tavily多Key搜索 / 私聊限速 / 工作区鉴权 / 定时水群)")
                event_queue = asyncio.Queue()
                receiver_task = asyncio.create_task(ws_receiver(ws, event_queue))
                worker_task = asyncio.create_task(event_worker(ws, event_queue))
                cleaner_task = asyncio.create_task(workspace_cleaner_worker())
                ambient_task = asyncio.create_task(ambient_chat_worker(ws))
                tasks_to_wait = [receiver_task, worker_task, cleaner_task, ambient_task]
                if ENABLE_HEARTBEAT:
                    tasks_to_wait.append(asyncio.create_task(heartbeat_worker(ws)))
                done, _ = await asyncio.wait(tasks_to_wait, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    # 后台协程异常退出时必须显式取出异常, 否则会被静默吞掉
                    if not t.cancelled() and t.exception():
                        print(f"[-] 后台任务异常退出: {t.exception()!r}")
                for t in tasks_to_wait:
                    t.cancel()
                await asyncio.gather(*tasks_to_wait, return_exceptions=True)
        except Exception as e:
            print(f"[-] 连接断开或重试中: {e}，5秒后自动重连...")
            await asyncio.sleep(5)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("[*] 机器人已手动停止。")

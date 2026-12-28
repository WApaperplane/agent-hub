#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多轮 thread + discuss 联调：经 MCP stdio 调 hub 的 thread_send / thread_read / thread_list / discuss。"""
import json
import sys
import time

sys.path.insert(0, r"E:\agent-hub\tests")
from probe_hub import Client


def show(tag, is_err, text, limit=500):
    print("=== %s  isError=%s" % (tag, is_err))
    print(text[:limit].replace("\n", " "))
    print()


def main():
    c = Client()
    names = [t["name"] for t in c.rpc("tools/list", {})["tools"]]
    print("TOOLS:", names)

    # 1) codex thread x2
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-codex", "agent": "codex", "message": "Reply with exactly: C1", "timeout_sec": 120})
    show("codex turn1 (%.0fs)" % (time.time() - t0), e, txt)
    d1 = json.loads(txt); nid1 = d1.get("native_id")
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-codex", "message": "What exact token did I ask you to reply in your previous turn? Reply with exactly that token, then add -TURN2.", "timeout_sec": 120})
    show("codex turn2 (%.0fs)" % (time.time() - t0), e, txt)
    d2 = json.loads(txt)
    print("codex native same id:", bool(nid1) and nid1 == d2.get("native_id"), "turns:", d2.get("turns"), "\n")

    # 2) antigravity thread x2
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-agy", "agent": "antigravity", "message": "Reply with exactly: A1", "timeout_sec": 120})
    show("antigravity turn1 (%.0fs)" % (time.time() - t0), e, txt)
    d1 = json.loads(txt); nid1 = d1.get("native_id")
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-agy", "message": "What exact token did I ask you to reply in your previous turn? Reply with exactly that token, then add -TURN2.", "timeout_sec": 120})
    show("antigravity turn2 (%.0f s)" % (time.time() - t0), e, txt)
    d2 = json.loads(txt)
    print("antigravity native same id:", bool(nid1) and nid1 == d2.get("native_id"), "turns:", d2.get("turns"), "\n")

    # 3) doubao thread (replay) x2
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-doubao", "agent": "doubao", "message": "请原样回复：D1", "timeout_sec": 120})
    show("doubao turn1 (%.0fs)" % (time.time() - t0), e, txt, 400)
    t0 = time.time()
    e, txt = c.call("thread_send", {"thread": "tc-doubao", "message": "上一轮我让你原样回复的那个词是什么？只回复那个词。", "timeout_sec": 120})
    show("doubao turn2 (%.0fs)" % (time.time() - t0), e, txt, 400)

    # 4) thread_list / thread_read
    e, txt = c.call("thread_list", {})
    show("thread_list", e, txt, 800)
    e, txt = c.call("thread_read", {"thread": "tc-codex", "limit": 5})
    show("thread_read tc-codex", e, txt, 600)

    # 5) discuss
    t0 = time.time()
    e, txt = c.call("discuss", {
        "topic": "本地多 Agent 总线的下一步优先级：A) 配对自动接力（留言自动唤醒对方并回帖）还是 B) 更好的会话共享/可视化？",
        "participants": ["antigravity", "codex"],
        "rounds": 1,
        "context": "现有 hub：threads 原生续聊(codex/antigravity)、discuss 圆桌、board 公告板。目标：减少用户居中转述。",
        "timeout_sec": 180, "max_reply_chars": 600}, timeout=400)
    show("discuss (%.0fs)" % (time.time() - t0), e, txt, 2500)
    c.close()


if __name__ == "__main__":
    main()

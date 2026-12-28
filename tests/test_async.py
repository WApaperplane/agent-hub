#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异步接力联调：async_send / async_status / async_wait / async_cancel（dispatcher 跑在 HTTP 守护里）"""
import json
import os
import sys
import time

sys.path.insert(0, r"E:\agent-hub\tests")
from probe_hub import Client

STOP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "relay", "STOP")


def jc(c, name, args, timeout=60):
    e, txt = c.call(name, args, timeout=timeout)
    try:
        return e, json.loads(txt)
    except Exception:
        return e, {"raw": txt}


def wait_task(c, tid, want=("done", "failed", "cancelled"), max_s=180):
    deadline = time.time() + max_s
    last = None
    while time.time() < deadline:
        _e, d = jc(c, "async_status", {"task_id": tid})
        last = d.get("task", {})
        if last.get("status") in want:
            return last
        time.sleep(2.0)
    return last


def main():
    c = Client()
    tl = [t["name"] for t in c.rpc("tools/list", {})["tools"]]
    print("TOOLS(%d):" % len(tl), tl)

    _e, st = jc(c, "async_status", {})
    print("dispatcher:", st.get("relay", {}).get("dispatcher"))

    # -------- 1) 单向异步（wake_back=False）：antigravity -> doubao --------
    t0 = time.time()
    e, d = jc(c, "async_send", {"from": "antigravity", "to": "doubao",
                                "message": "请原样回复：ASYNC_DB", "wake_back": False, "timeout_sec": 90})
    print("\n[1] async_send ->", d)
    tid1 = d.get("task_id")
    assert tid1, "no task_id"
    _e, w = jc(c, "async_wait", {"task_id": tid1, "timeout_sec": 90}, timeout=110)
    print("[1] async_wait %.1fs: timed_out=%s status=%s reply=%r error=%r" % (
        time.time() - t0, w.get("timed_out"), w.get("task", {}).get("status"), w.get("task", {}).get("reply"), w.get("task", {}).get("error")))

    # -------- 2) 自动回执链：antigravity -> doubao -> 唤醒 antigravity --------
    t0 = time.time()
    e, d = jc(c, "async_send", {"from": "antigravity", "to": "doubao",
                                "message": "请原样回复：PING_ASYNC。然后停，不用做别的。",
                                "wake_back": True, "max_hops": 1, "timeout_sec": 90})
    tid2 = d.get("task_id")
    print("\n[2] chain send ->", {k: d.get(k) for k in ("task_id", "from", "to", "thread", "wake_back", "max_hops")})
    t_a = wait_task(c, tid2, max_s=90)
    print("[2] %.0fs task A(%s -> %s) status=%s reply=%r wake_task=%s" % (
        time.time() - t0, t_a.get("from"), t_a.get("to"), t_a.get("status"), (t_a.get("reply") or "")[:60], t_a.get("wake_task")))
    wake_id = t_a.get("wake_task")
    assert wake_id, "no wake task created"
    t_b = wait_task(c, wake_id, max_s=180)
    print("[2] %.0fs wake task B(%s -> %s) status=%s hop=%s/%s reply=%r error=%r" % (
        time.time() - t0, t_b.get("from"), t_b.get("to"), t_b.get("status"), t_b.get("hop"), t_b.get("max_hops"),
        (t_b.get("reply") or "")[:300], t_b.get("error")))
    print("[2] B has wake_task (should be None at max_hops=1):", t_b.get("wake_task"))

    # -------- 3) max_hops=0：不唤醒 --------
    e, d = jc(c, "async_send", {"from": "antigravity", "to": "doubao",
                                "message": "请原样回复：NOHOP", "wake_back": True, "max_hops": 0, "timeout_sec": 90})
    tid3 = d.get("task_id")
    t3 = wait_task(c, tid3, max_s=90)
    print("\n[3] max_hops=0 status=%s reply=%r wake_task=%r" % (t3.get("status"), (t3.get("reply") or "")[:40], t3.get("wake_task")))

    # -------- 4) 暂停 dispatcher 后：queued 可取消 --------
    open(STOP, "w", encoding="utf-8").write("pause for cancel test\n")
    time.sleep(3.0)
    try:
        e, d = jc(c, "async_send", {"from": "antigravity", "to": "doubao", "message": "这条会被取消", "wake_back": False})
        tid4 = d.get("task_id")
        print("\n[4] queued while stopped:", d.get("task_id"), "dispatcher.alive=", d.get("dispatcher", {}).get("alive"))
        time.sleep(1.5)
        _e, s4 = jc(c, "async_status", {"task_id": tid4})
        print("[4] before cancel status =", s4.get("task", {}).get("status"))
        _e, can = jc(c, "async_cancel", {"task_id": tid4})
        print("[4] async_cancel ->", can)
        _e, s4 = jc(c, "async_status", {"task_id": tid4})
        print("[4] after cancel status =", s4.get("task", {}).get("status"))
        # running/终态再取消应失败
        _e, can2 = jc(c, "async_cancel", {"task_id": tid4})
        print("[4] cancel again ->", can2.get("ok"), can2.get("error", "")[:80])
    finally:
        try:
            os.remove(STOP)
        except OSError:
            pass

    # -------- 5) 列表 --------
    _e, lst = jc(c, "async_status", {})
    print("\n[5] recent tasks:", [(t["id"], t["status"], t["from"] + "->" + t["to"], "hop%s/%s" % (t["hop"], t["max_hops"])) for t in lst.get("tasks", [])[:8]])
    print("[5] relay counts:", {k: v for k, v in lst.get("relay", {}).items() if k != "dispatcher"})
    c.close()


if __name__ == "__main__":
    main()

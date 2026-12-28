#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""联调脚本：通过 MCP stdio 协议调用 hub 的每个 ask_* 工具，检查端到端链路。"""
import json
import subprocess
import sys
import threading
import time

HUB = r"E:\agent-hub\hub.py"


class Client:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, HUB, "--stdio"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "probe", "version": "1"}})
        self.notify("notifications/initialized")

    def _write(self, obj):
        self.p.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        self.p.stdin.flush()

    def notify(self, method, params=None):
        self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def rpc(self, method, params=None, timeout=600):
        self.n += 1
        mid = self.n
        self._write({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
        holder = []
        t = threading.Thread(target=lambda: holder.append(self.p.stdout.readline()), daemon=True)
        t.start()
        t.join(timeout)
        if not holder:
            raise TimeoutError("hub did not respond to %s in %ss" % (method, timeout))
        msg = json.loads(holder[0].decode("utf-8"))
        if "error" in msg:
            raise RuntimeError(msg["error"])
        return msg["result"]

    def call(self, name, args, timeout=600):
        r = self.rpc("tools/call", {"name": name, "arguments": args}, timeout=timeout)
        text = "".join(c.get("text", "") for c in r.get("content", []))
        return r.get("isError", False), text

    def close(self):
        try:
            self.p.stdin.close()
            self.p.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    c = Client()
    cases = [
        ("ask_codex", {"prompt": "Reply with exactly: PING_CODEX", "timeout_sec": 180}),
        ("ask_antigravity", {"prompt": "Reply with exactly: PING_AGY", "timeout_sec": 180}),
        ("ask_doubao", {"prompt": "请原样回复：PING_DB", "timeout_sec": 90}),
        ("ask_workbuddy", {"prompt": "Reply with exactly: PING_WB", "timeout_sec": 90}),
    ]
    for name, args in cases:
        t0 = time.time()
        is_err, text = c.call(name, args)
        print("=== %s  isError=%s  %.1fs" % (name, is_err, time.time() - t0))
        print(text[:600].replace("\n", " "))
        print()
    c.close()

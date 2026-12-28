#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agent-hub — 本机多 Agent 的 MCP 总线（零第三方依赖，Python 3.9+）

把 Codex / Antigravity / WorkBuddy / 豆包 串起来的本地 MCP server：
  * 每个客户端（MCP client）都挂载本 server（stdio 或 streamable-http）
  * 通过工具调用其他 Agent 的无头入口：
        Codex       -> codex exec
        Antigravity -> language_server 的 product.v1.ConversationService (本地 HTTP API)
        WorkBuddy   -> codebuddy CLI  (-p)
        Doubao      -> doubao-remote (CDP 驱动豆包桌面端)
  * 共享公告板（board）用于异步留言 / 交接

用法：
  python hub.py --stdio               # MCP stdio （给 Codex / Antigravity / WorkBuddy / 豆包 STDIO 连接器）
  python hub.py --http 18900          # MCP streamable-http  http://127.0.0.1:18900/mcp
"""
import argparse
import ctypes
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

VERSION = "1.2.1"
HUB_DIR = os.path.dirname(os.path.abspath(__file__))
BOARD_FILE = os.path.join(HUB_DIR, "board", "board.jsonl")
LOG_DIR = os.path.join(HUB_DIR, "logs")
TMP_DIR = os.path.join(HUB_DIR, "tmp")
HOME = os.path.expanduser("~")
HTTP_PORT_DEFAULT = 18900
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

for _d in (os.path.dirname(BOARD_FILE), LOG_DIR, TMP_DIR):
    os.makedirs(_d, exist_ok=True)

_BOARD_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()


def log(msg):
    try:
        line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with _LOG_LOCK:
            with open(os.path.join(LOG_DIR, "hub.log"), "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 路径探测
# --------------------------------------------------------------------------
def _env_path(*parts):
    return os.path.join(os.environ.get("LOCALAPPDATA", HOME), *parts)


def find_codex():
    """Codex CLI 可执行文件。"""
    cands = []
    pat = _env_path("OpenAI", "Codex", "bin", "*", "codex.exe")
    cands += glob.glob(pat)
    cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    if cands:
        return cands[0]
    return shutil.which("codex")


def find_node():
    cands = glob.glob(os.path.join(HOME, ".workbuddy", "binaries", "node", "versions", "*", "node.exe"))
    if cands:
        cands.sort(reverse=True)
        return cands[0]
    return shutil.which("node")


def find_workbuddy_cli():
    """优先独立完整 CodeBuddy CLI，否则使用 WorkBuddy 内置 CLI。"""
    native = os.path.join(HUB_DIR, "vendor", "codebuddy-native", "codebuddy.exe")
    if os.path.isfile(native) and os.path.isfile(os.path.join(
            os.path.dirname(native), "verified-version.txt")):
        return native
    # A standalone official CLI supplies the login TUI absent from desktop lite.
    standalone = os.path.join(HUB_DIR, "vendor", "codebuddy-cli", "node_modules",
                              "@tencent-ai", "codebuddy-code", "bin", "codebuddy")
    if os.path.isfile(standalone) and os.path.isfile(os.path.join(
            os.path.dirname(standalone), "..", "dist", "codebuddy.js")):
        return standalone
    cands = []
    for base in (os.environ.get("WORKBUDDY_HOME", ""), "E:\\workbuddy", "D:\\workbuddy",
                 os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "WorkBuddy")):
        if not base:
            continue
        cands += glob.glob(os.path.join(base, "versions", "*", "resources", "app.asar.unpacked", "cli", "bin", "codebuddy"))
        cands += glob.glob(os.path.join(base, "resources", "app.asar.unpacked", "cli", "bin", "codebuddy"))
    cands = [c for c in cands if os.path.isfile(c)]

    def _ver(p):
        m = re.search(r"versions[\\/]([0-9.]+)[\\/]", p)
        return [int(x) for x in m.group(1).split(".")] if m else [0]

    cands.sort(key=_ver, reverse=True)
    return cands[0] if cands else None


def find_doubao_remote():
    """doubao-remote 的 bin/doubao.js（本仓库 vendor 目录）。"""
    p = os.path.join(HUB_DIR, "vendor", "doubao-remote", "bin", "doubao.js")
    return p if os.path.isfile(p) else None


def find_doubao_exe():
    env = os.environ.get("DOUBAO_APP_EXE")
    if env and os.path.isfile(env):
        return env
    for p in ("E:\\Doubao\\Doubao.exe",
              _env_path("Programs", "Doubao", "Doubao.exe"),
              _env_path("Doubao", "Doubao.exe"),
              "C:\\Program Files\\Doubao\\Doubao.exe"):
        if os.path.isfile(p):
            return p
    return None


def ag_daemon_dir():
    return os.path.join(HOME, ".gemini", "antigravity", "daemon")


def _pid_alive(pid):
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except Exception:
            return False
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong(0)
        k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    except Exception:
        return False


def ag_servers():
    """Antigravity 运行中的 language_server 列表 [(port, csrf, pid)]，最新的排前面。"""
    out = []
    for f in glob.glob(os.path.join(ag_daemon_dir(), "hub_*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
            pid, port = int(d.get("pid", 0)), int(d.get("httpPort") or 0)
            if port and pid and _pid_alive(pid):
                out.append((port, d.get("csrfToken", ""), pid, os.path.getmtime(f)))
        except Exception:
            continue
    out.sort(key=lambda t: t[3], reverse=True)
    return [(p, c, pid) for p, c, pid, _ in out]


# --------------------------------------------------------------------------
# 子进程工具
# --------------------------------------------------------------------------
def decode_bytes(b):
    if not b:
        return ""
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", "replace")


def kill_tree(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    else:
        try:
            os.kill(pid, 9)
        except Exception:
            pass


def run_cmd(cmd, cwd=None, env=None, timeout=120, shell=False):
    """返回 (exit_code, stdout_text, stderr_text, timed_out)."""
    start = time.time()
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, shell=shell, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             creationflags=CREATE_NO_WINDOW)
    except FileNotFoundError as e:
        return -1, "", "executable not found: %s" % e, False
    timed_out = False
    try:
        out, err = p.communicate(timeout=max(1, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(p.pid)
        try:
            out, err = p.communicate(timeout=10)
        except Exception:
            out, err = b"", b""
    except Exception as e:  # noqa
        kill_tree(p.pid)
        return -1, "", "run error: %r" % e, False
    rc = p.returncode if p.returncode is not None else -9
    log("run %s -> rc=%s in %.1fs timeout=%s" % (os.path.basename(str(cmd[0])), rc, time.time() - start, timed_out))
    return rc, decode_bytes(out), decode_bytes(err), timed_out


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s):
    return ANSI_RE.sub("", s or "")


def parse_json_tail(text):
    """从 CLI 输出中解析最后一个 JSON 对象。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    i = text.find("{")
    j = text.rfind("}")
    while i != -1 and j > i:
        try:
            return json.loads(text[i:j + 1])
        except Exception:
            i = text.find("{", i + 1)
    return None


def child_env(marker=None):
    env = dict(os.environ)
    if env.get("TERM", "").lower() == "dumb":
        env.pop("TERM", None)
    if marker:
        env["AGENT_HUB_CALLER"] = marker
        env["AGENT_HUB_DEPTH"] = str(int(env.get("AGENT_HUB_DEPTH", "0") or 0) + 1)
    return env


def _recursion_blocked(agent):
    return os.environ.get("AGENT_HUB_CALLER") == agent


# --------------------------------------------------------------------------
# ask_codex
# --------------------------------------------------------------------------
def ask_codex(prompt, cwd=None, timeout_sec=300, sandbox="read-only", resume=None, keep_session=False):
    """resume: 已有会话 id（codex exec resume 续聊）；keep_session: 创建时保留会话以便续聊。"""
    exe = find_codex()
    if not exe:
        return False, "codex CLI 未找到（~/.codex 或 PATH 中没有 codex.exe）"
    if _recursion_blocked("codex"):
        return False, "recursion guard: 已经在 codex 会话里再次调用 ask_codex 被拒绝"
    cwd = cwd or HUB_DIR
    outfile = os.path.join(TMP_DIR, "codex_out_%s.txt" % uuid.uuid4().hex[:10])
    if resume:
        # resume 沿用该会话保存的 cwd / sandbox，不接受 -C / -s
        cmd = [exe, "exec", "resume", "--skip-git-repo-check", "-o", outfile,
               "-c", 'approval_policy="never"', resume, prompt]
    else:
        cmd = [exe, "exec", "--skip-git-repo-check", "--color", "never"]
        if not keep_session:
            cmd.append("--ephemeral")
        cmd += ["-s", sandbox, "-C", cwd, "-o", outfile,
                "-c", 'approval_policy="never"', prompt]
    rc, out, err, timed_out = run_cmd(cmd, cwd=cwd, env=child_env("codex"), timeout=timeout_sec)
    reply = ""
    try:
        if os.path.isfile(outfile):
            reply = open(outfile, encoding="utf-8", errors="replace").read().strip()
    except Exception:
        pass
    if not reply:
        # stdout 里是 TUI 风格的日志，取最后几行兜底
        txt = strip_ansi(out)
        lines = [l for l in txt.splitlines() if l.strip()]
        if lines:
            reply = "\n".join(lines[-12:]).strip()
    m = re.search(r"session id: ([0-9a-fA-F-]{8,})", strip_ansi(out) + "\n" + strip_ansi(err))
    sid = resume or (m.group(1) if m else None)
    info = {"ok": bool(reply) and not timed_out and rc == 0, "agent": "codex", "sandbox": sandbox,
            "cwd": cwd, "reply": reply, "exit_code": rc, "timed_out": timed_out, "session_id": sid}
    if timed_out:
        info["error"] = "timeout after %ss" % timeout_sec
    elif rc != 0 and not reply:
        info["error"] = (err or out)[-800:]
    return info["ok"], json.dumps(info, ensure_ascii=False)


# --------------------------------------------------------------------------
# ask_antigravity
# --------------------------------------------------------------------------
_AG_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ag_post(port, csrf, method, payload, timeout=30):
    url = "http://127.0.0.1:%d/product.v1.ConversationService/%s" % (port, method)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    })
    with _AG_OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _ag_transcript_path(cid):
    return os.path.join(HOME, ".gemini", "antigravity", "brain", cid,
                        ".system_generated", "logs", "transcript.jsonl")


def _ag_read_transcript(cid):
    p = _ag_transcript_path(cid)
    if not os.path.isfile(p):
        return []
    out = []
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return out


def find_ag_ls_exe():
    p = os.environ.get("ANTIGRAVITY_LS_EXE")
    if p and os.path.isfile(p):
        return p
    p = os.path.join(HOME, "AppData", "Local", "Programs", "antigravity", "resources", "bin", "language_server.exe")
    return p if os.path.isfile(p) else None


def _ag_planner_responses(cid):
    msgs = _ag_read_transcript(cid)
    return [m for m in msgs if m.get("type") == "PLANNER_RESPONSE"
            and m.get("status") == "DONE" and (m.get("content") or "").strip()]


def _ag_wait(port, csrf, cid, baseline, since_ts, timeout_sec):
    """等 baseline 之后的新 PLANNER_RESPONSE 且会话回到 IDLE。
    返回 (reply, state, model, timed_out)。"""
    deadline = time.time() + timeout_sec
    reply, last_model, last_state = "", None, None
    idle_since, missing_state = None, 0

    def fresh_pick():
        responses = _ag_planner_responses(cid)
        fresh = responses[baseline:] if len(responses) >= baseline else responses
        cand = [m for m in fresh if (m.get("created_at") or "") >= since_ts]
        return cand[-1] if cand else None

    while time.time() < deadline:
        time.sleep(1.0)
        try:
            resp = _ag_post(port, csrf, "GetConversation", {"conversationId": cid})
            conv2 = resp.get("conversation") or resp
            last_state = (conv2.get("state") or {}).get("runState")
        except Exception as e:
            last_state = "state-error: %r" % e
        m = fresh_pick()
        if m:
            reply = (m.get("content") or "").strip()
            last_model = m.get("model")
        if not last_state or str(last_state).startswith("state-error"):
            missing_state += 1
            done_state = missing_state >= 2 and bool(reply)
        else:
            missing_state = 0
            done_state = (last_state == "RUN_STATE_IDLE")
        if done_state:
            idle_since = idle_since or time.time()
            if time.time() - idle_since >= 1.2:
                m = fresh_pick()
                if m:
                    reply = (m.get("content") or "").strip()
                    last_model = m.get("model")
                if reply:
                    break
        else:
            idle_since = None
    return reply, last_state, last_model, (time.time() >= deadline)


def ask_antigravity(prompt, timeout_sec=420, model=None, conversation_id=None):
    """conversation_id 为空：新建会话；非空：通过 agentapi send-message 向已有会话续发（多轮）。"""
    if _recursion_blocked("antigravity"):
        return False, "recursion guard: 已经在 antigravity 会话里再次调用 ask_antigravity 被拒绝"
    servers = ag_servers()
    if not servers:
        return False, "Antigravity language_server 未运行（%s 下没有存活的 hub_*.json）" % ag_daemon_dir()
    last_err = None
    for port, csrf, pid in servers:
        try:
            if conversation_id:
                cid = conversation_id
                baseline = len(_ag_planner_responses(cid))
                since_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                ls_exe = find_ag_ls_exe()
                if not ls_exe:
                    return False, "找不到 Antigravity 的 language_server.exe（可设环境变量 ANTIGRAVITY_LS_EXE）"
                env = child_env("antigravity")
                env["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:%d" % port
                env["ANTIGRAVITY_CSRF_TOKEN"] = csrf
                rc, out, err, _ = run_cmd([ls_exe, "agentapi", "send-message", cid, prompt],
                                          cwd=TMP_DIR, env=env, timeout=60)
                sj = parse_json_tail(out)
                if not sj or sj.get("error") or not ((sj.get("response") or {}).get("sendMessage")):
                    last_err = "send-message 失败: %s %s" % (strip_ansi(out)[:300], strip_ansi(err)[:200])
                    continue
            else:
                title = "hub: " + re.sub(r"\s+", " ", prompt)[:40]
                body = {"title": title, "tags": ["agent-hub"], "prompt": [{"text": prompt}]}
                if model:
                    body["model"] = model
                data = _ag_post(port, csrf, "CreateConversation", body)
                conv = data.get("conversation") or {}
                cid = conv.get("id")
                if not cid:
                    last_err = "CreateConversation 响应缺少 conversation.id: %r" % (str(data)[:300])
                    continue
                baseline = 0
                since_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            t0 = time.time()
            reply, last_state, last_model, timed_out = _ag_wait(port, csrf, cid, baseline, since_ts, timeout_sec)
            ok = bool(reply)
            info = {"ok": ok, "agent": "antigravity", "reply": reply, "conversation_id": cid,
                    "model": last_model, "run_state": last_state, "elapsed_ms": int((time.time() - t0) * 1000),
                    "timed_out": timed_out}
            if not ok:
                info["error"] = "timeout" if timed_out else ("runState=%s, 没读到新的 PLANNER_RESPONSE" % last_state)
            if reply:
                return ok, json.dumps(info, ensure_ascii=False)
            last_err = json.dumps(info, ensure_ascii=False)
        except urllib.error.URLError as e:
            last_err = "连接 Antigravity language_server 失败: %r" % e
            continue
        except Exception as e:  # noqa
            last_err = "ask_antigravity error: %r" % e
            continue
    return False, last_err or "ask_antigravity failed"


# --------------------------------------------------------------------------
# ask_workbuddy
# --------------------------------------------------------------------------
def ask_workbuddy(prompt, cwd=None, timeout_sec=300):
    if _recursion_blocked("workbuddy"):
        return False, "recursion guard: 已经在 workbuddy 会话里再次调用 ask_workbuddy 被拒绝"
    node = find_node()
    cli = find_workbuddy_cli()
    native = bool(cli and cli.lower().endswith(".exe"))
    if not cli or (not native and not node):
        return False, "WorkBuddy CLI 未找到（node=%s, cli=%s）" % (node, cli)
    cwd = cwd or HUB_DIR
    cmd = ([cli] if native else [node, cli]) + ["-p", "--permission-mode", "dontAsk", prompt]
    env = child_env("workbuddy")
    # WorkBuddy ships only the lite bundle in recent desktop installations.
    # Its own launcher supports selecting it; the default headless/full bundles
    # may not exist. Keep this override local to the spawned CLI process.
    lite = os.path.join(os.path.dirname(cli), "..", "dist", "codebuddy-lite-wb.mjs")
    if not native and os.path.isfile(lite):
        env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] = "1"
    rc, out, err, timed_out = run_cmd(cmd, cwd=cwd, env=env, timeout=timeout_sec)
    text = strip_ansi(out).strip()
    combined = text + "\n" + strip_ansi(err)
    if "Authentication required" in combined or "Please use /login" in combined:
        return False, ("WorkBuddy/CodeBuddy CLI 尚未登录。运行 hub 的 bin/workbuddy-login.py，"
                       "在官方完整 CLI 中完成登录后重试；桌面内置精简包没有登录 TUI。")
    ok = rc == 0 and bool(text) and not timed_out
    info = {"ok": ok, "agent": "workbuddy", "reply": text, "exit_code": rc,
            "timed_out": timed_out, "cwd": cwd}
    if not ok:
        info["error"] = ("timeout after %ss" % timeout_sec) if timed_out else (strip_ansi(err)[-800:] or "empty reply")
    return ok, json.dumps(info, ensure_ascii=False)


# --------------------------------------------------------------------------
# ask_doubao （doubao-remote / CDP）
# --------------------------------------------------------------------------
def _doubao_run(args, timeout=120):
    node = find_node()
    js = find_doubao_remote()
    exe = find_doubao_exe()
    if not node or not js:
        return None, "doubao-remote 未安装（node=%s, js=%s）" % (node, js)
    env = child_env("doubao")
    if exe:
        env["DOUBAO_APP_EXE"] = exe
    rc, out, err, timed_out = run_cmd([node, js] + args, cwd=os.path.dirname(os.path.dirname(js)),
                                      env=env, timeout=timeout)
    data = parse_json_tail(out)
    return {"rc": rc, "data": data, "stderr": strip_ansi(err).strip()[-500:], "timed_out": timed_out}, None


def ask_doubao(prompt, timeout_sec=120):
    if _recursion_blocked("doubao"):
        return False, "recursion guard: 已经在 doubao 会话里再次调用 ask_doubao 被拒绝"
    st, e = _doubao_run(["status"], timeout=30)
    if e:
        return False, e
    if not (st["data"] or {}).get("ok"):
        en, e2 = _doubao_run(["ensure"], timeout=90)
        if e2:
            return False, e2
        if not (en["data"] or {}).get("ok"):
            return False, "豆包 ensure 失败: %s" % json.dumps(en["data"] or en, ensure_ascii=False)[:500]
    # 豆包每次都在「全新对话 + 快速模式」里问：
    # 快速对话模式 ask 稳定 5~8 秒；连续在旧对话里追问时偶发“发送点不动/工作模式先吐过程状态”，
    # 而 thread 的历史重放本就自带上下文，所以每次新开对话最稳（会在豆包侧栏留下一条对话记录）。
    def _fresh_ask(tsec):
        for args in (["call", "doubao_desktop_new_chat", "{}"], ["set-model", "快速"]):
            step, error = _doubao_run(args, timeout=30)
            data = (step or {}).get("data") or {}
            if error or not data.get("ok") or (step or {}).get("timed_out"):
                return None, "豆包准备失败 (%s): %s" % (
                    args[0], error or data.get("error") or (step or {}).get("stderr") or "timeout/empty result")
        # A successful navigation does not guarantee the editor has mounted yet.
        deadline = time.monotonic() + min(8, float(tsec))
        while True:
            ready, error = _doubao_run(["status"], timeout=10)
            data = (ready or {}).get("data") or {}
            if data.get("ok") and (data.get("page") or {}).get("composerChars") is not None:
                break
            if time.monotonic() >= deadline:
                return None, "豆包输入框未就绪: %s" % (error or data.get("error") or "composer not found")
            time.sleep(0.3)
        return _doubao_run(["ask", prompt, str(int(tsec * 1000))], timeout=tsec + 45)

    res, e = _fresh_ask(timeout_sec)
    if e:
        return False, e
    d = res["data"] or {}
    if not res["timed_out"] and not d.get("ok"):
        # 发送没成功（如页面不在对话视图、发送按钮没点上）：重开对话再试一次
        res2, e2 = _fresh_ask(timeout_sec)
        if not e2:
            d2 = res2["data"] or {}
            if d2.get("ok") and not res2["timed_out"]:
                res, d = res2, d2
    ok = bool(d.get("ok")) and not res["timed_out"]
    reply = d.get("reply") or ""

    def _is_interim(t):
        """豆包工作模式会先把过程状态（「正在工作中」等）当一条回复吐出来。"""
        t = (t or "").strip()
        if not t:
            return True
        if len(t) <= 40 and re.search(r"正在(工作|思考|分析|处理|检查|确认|调用|探索|查看|整理)|思考中|处理中|分析中|进行中|已完成思考|检查工具|确认工具|探索工具|调用工具|确认用户|检查(一下)?工具", t):
            return True
        return False

    if ok and _is_interim(reply):
        interim_deadline = time.time() + min(40, float(timeout_sec))
        while time.time() < interim_deadline:
            time.sleep(2.5)
            rr, _e3 = _doubao_run(["replies", "1"], timeout=20)
            cur = ((rr or {}).get("data") or {}).get("replies") or []
            txt2 = ((cur[0].get("text") if cur else "") or "").strip()
            if txt2:
                reply = txt2
                if not _is_interim(txt2):
                    break
            ok = ok or bool(reply)
    info = {"ok": ok and bool(reply), "agent": "doubao", "reply": reply, "images": d.get("images") or [],
            "waited_ms": d.get("waited_ms"), "timed_out": bool(d.get("timed_out")) or res["timed_out"]}
    if not info["ok"]:
        info["error"] = d.get("error") or res["stderr"] or "doubao 未返回回复（提示：豆包需处于「快速」模式，专家模式的思考过程可能被当回复）"
    return info["ok"], json.dumps(info, ensure_ascii=False)


# --------------------------------------------------------------------------
# 共享公告板
# --------------------------------------------------------------------------
def _board_read_all():
    if not os.path.isfile(BOARD_FILE):
        return []
    items = []
    with open(BOARD_FILE, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except Exception:
                continue
    return items


def board_post(author, text, to="all", kind="note"):
    author = (author or "anonymous").strip() or "anonymous"
    to = (to or "all").strip() or "all"
    kind = (kind or "note").strip() or "note"
    text = (text or "").strip()
    if not text:
        return False, "board_post: text 不能为空"
    with _BOARD_LOCK:
        items = _board_read_all()
        nid = (items[-1].get("id", 0) if items else 0) + 1
        entry = {"id": nid, "ts": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                 "author": author, "to": to, "kind": kind, "text": text}
        with open(BOARD_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            f.flush()
    return True, json.dumps({"posted": True, "id": nid, "entry": entry}, ensure_ascii=False)


def board_read(limit=20, author=None, to=None, kind=None, since_id=None):
    items = _board_read_all()
    if author:
        items = [x for x in items if x.get("author") == author]
    if to:
        items = [x for x in items if x.get("to") in (to, "all", "any")]
    if kind:
        items = [x for x in items if x.get("kind") == kind]
    if since_id is not None:
        items = [x for x in items if x.get("id", 0) > int(since_id)]
    try:
        limit = max(1, min(int(limit), 200))
    except Exception:
        limit = 20
    items = items[-limit:]
    lines = []
    for it in items:
        lines.append("#%(id)s  %(ts)s  %(author)s -> %(to)s  [%(kind)s]\n%(text)s" % {
            "id": it.get("id"), "ts": it.get("ts"), "author": it.get("author"),
            "to": it.get("to"), "kind": it.get("kind"), "text": it.get("text")})
    body = "\n\n".join(lines) if lines else "(公告板暂无符合条件的条目)"
    return True, "%s\n\n(board: %s, 返回 %d 条)" % (body, BOARD_FILE, len(items))


# --------------------------------------------------------------------------
# 多轮会话线程（threads）：同一 Agent 的持续对话；codex / antigravity 走原生续聊
# --------------------------------------------------------------------------
THREADS_DIR = os.path.join(HUB_DIR, "threads")
THREADS_INDEX = os.path.join(THREADS_DIR, "index.json")
_THREAD_LOCK = threading.Lock()
AGENTS = ("codex", "antigravity", "workbuddy", "doubao")
NATIVE_THREAD_AGENTS = ("codex", "antigravity")  # 原生续聊；doubao / workbuddy 用历史重放
os.makedirs(THREADS_DIR, exist_ok=True)


def _now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _slug(name):
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "")).strip("_")
    return (s or "thread")[:80]


def _thread_path(name):
    return os.path.join(THREADS_DIR, _slug(name) + ".jsonl")


def _load_index():
    if not os.path.isfile(THREADS_INDEX):
        return {}
    try:
        with open(THREADS_INDEX, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_index(idx):
    tmp = THREADS_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=2)
    os.replace(tmp, THREADS_INDEX)


def _append_thread(name, entry):
    with open(_thread_path(name), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _read_thread(name, limit=None):
    p = _thread_path(name)
    items = []
    if os.path.isfile(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except Exception:
                    continue
    return items[-int(limit):] if limit else items


def _replay_prompt(rec, message, max_chars=7000):
    hist = _read_thread(rec.get("name", ""))
    lines = []
    for h in hist[-14:]:
        who = "发起方" if h.get("role") == "user" else rec.get("agent", "对方")
        lines.append("%s: %s" % (who, (h.get("text") or "").replace("\n", " ")[:700]))
    hist_txt = ("\n".join(lines))[-max_chars:]
    if not hist_txt:
        return message
    return ("【这是你在 agent-hub 里的一段持续会话（thread: %s），此前往来如下】\n%s\n\n"
            "【对方的新消息】\n%s\n\n请基于上述上下文直接回复这条新消息；不要复述历史，不要提及本提示。"
            % (rec.get("name", ""), hist_txt, message))


def thread_send(thread, message, agent=None, cwd=None, sandbox=None, timeout_sec=None, model=None):
    """把 message 发进一段持续会话（thread）。
    - 新 thread 必须给 agent；已有 thread 会自动沿用绑定的 agent（给了不一致的 agent 会报错）。
    - codex: 首轮 codex exec（保留 session），后续 codex exec resume <session_id> 原生续聊。
    - antigravity: 首轮 CreateConversation，后续 agentapi send-message <cid> 原生续聊（同上下文、缓存命中）。
    - doubao / workbuddy: 以历史重放方式续聊（每次带上本 thread 最近往来）。
    """
    name = (thread or "").strip()
    message = (message or "").strip()
    if not name:
        return False, "thread_send: thread 不能为空（同一个 thread 名 + 同一个 agent 即一段持续会话）"
    if not message:
        return False, "thread_send: message 不能为空"
    agent = (agent or "").strip().lower() or None
    with _THREAD_LOCK:
        idx = _load_index()
        rec = idx.get(name)
        if rec and agent and agent != rec.get("agent"):
            return False, "thread '%s' 已绑定 agent=%s，不能换成 %s（要换 agent 请用新的 thread 名）" % (
                name, rec.get("agent"), agent)
        if rec:
            agent = rec.get("agent")
        if agent not in AGENTS:
            return False, "新建 thread 必须指定 agent ∈ {%s}" % ", ".join(AGENTS)
        if rec is None:
            rec = {"name": name, "agent": agent, "native_id": None, "cwd": cwd or HUB_DIR,
                   "sandbox": sandbox or "read-only", "model": model,
                   "created": _now_iso(), "updated": _now_iso(), "turns": 0}
            idx[name] = rec
            _save_index(idx)
    _append_thread(name, {"ts": _now_iso(), "role": "user", "agent": agent, "text": message})
    timeout_sec = int(timeout_sec or 300)
    try:
        if agent == "codex":
            ok, text = ask_codex(message, cwd=rec.get("cwd"), timeout_sec=timeout_sec,
                                 sandbox=sandbox or rec.get("sandbox") or "read-only",
                                 resume=rec.get("native_id"), keep_session=True)
        elif agent == "antigravity":
            ok, text = ask_antigravity(message, timeout_sec=timeout_sec,
                                       model=model or rec.get("model"),
                                       conversation_id=rec.get("native_id"))
        elif agent == "doubao":
            ok, text = ask_doubao(_replay_prompt(rec, message), timeout_sec=min(timeout_sec, 120))
        else:  # workbuddy
            ok, text = ask_workbuddy(_replay_prompt(rec, message), cwd=rec.get("cwd"), timeout_sec=timeout_sec)
    except Exception as e:  # noqa
        ok, text = False, "thread_send 执行异常: %r" % e
    try:
        info = json.loads(text)
        if not isinstance(info, dict):
            info = {"ok": False, "error": str(info)[:500]}
    except Exception:
        info = {"ok": False, "error": (text or "")[:800]}
    ok = bool(info.get("ok"))
    reply = info.get("reply") or ""
    with _THREAD_LOCK:
        idx = _load_index()
        rec = idx.get(name) or rec
        nid = info.get("session_id") or info.get("conversation_id") or rec.get("native_id")
        if ok and nid:
            rec["native_id"] = nid
        if ok:
            rec["turns"] = int(rec.get("turns", 0)) + 1
        rec["updated"] = _now_iso()
        idx[name] = rec
        _save_index(idx)
    native = agent in NATIVE_THREAD_AGENTS and bool(rec.get("native_id"))
    _append_thread(name, {"ts": _now_iso(), "role": "agent", "agent": agent, "ok": bool(ok),
                          "native": bool(native),
                          "text": reply or ("(失败) " + str(info.get("error") or (text or "")[:500]))})
    out = {"ok": bool(ok), "thread": name, "agent": agent, "reply": reply, "turn": rec.get("turns"),
           "native": native, "native_id": rec.get("native_id"), "model": info.get("model"),
           "elapsed_ms": info.get("elapsed_ms")}
    if not ok:
        out["error"] = info.get("error") or (text[:600] if isinstance(text, str) else "")
    return bool(ok), json.dumps(out, ensure_ascii=False)


def thread_read(thread, limit=30):
    thread = (thread or "").strip()
    rec = _load_index().get(thread)
    items = _read_thread(thread, limit=limit)
    if not rec and not items:
        return False, "thread '%s' 不存在（thread_list 查看已有 thread）" % thread
    rec = rec or {}
    lines = ["# thread: %s  agent=%s  turns=%s  native_id=%s  updated=%s" % (
        thread, rec.get("agent"), rec.get("turns"), rec.get("native_id") or "-", rec.get("updated", "-"))]
    for it in items:
        who = "发起方" if it.get("role") == "user" else (it.get("agent") or "agent")
        suffix = "" if it.get("ok", True) or it.get("role") == "user" else " (失败)"
        lines.append("\n[%s] %s%s:\n%s" % (it.get("ts", ""), who, suffix, it.get("text", "")))
    return True, "\n".join(lines)


def thread_list():
    idx = _load_index()
    if not idx:
        return True, "（还没有 thread）"
    rows = ["| thread | agent | turns | 续聊方式 | native_id | updated |",
            "| --- | --- | --- | --- | --- | --- |"]
    for name, r in sorted(idx.items(), key=lambda kv: kv[1].get("updated", ""), reverse=True):
        mode = "原生" if r.get("agent") in NATIVE_THREAD_AGENTS and r.get("native_id") else "历史重放"
        rows.append("| %s | %s | %s | %s | %s | %s |" % (name, r.get("agent"), r.get("turns"),
                                                          mode, r.get("native_id") or "-", r.get("updated", "")))
    return True, "\n".join(rows)


def discuss(topic=None, participants=None, rounds=1, context="", timeout_sec=180,
            max_reply_chars=1200, max_display_chars=2500):
    """让多个 Agent 就同一议题自动轮流发言（hub 担任主持人）。
    每个发言方只看到议题 + 背景 + 此前所有发言，直接互相回应，不需要用户居中转达。
    每个参与方内部用持久 thread（rt-<ts>-<agent>），最终记录写到 threads/discuss_<ts>.md。"""
    topic = (topic or "").strip()
    if not topic:
        return False, "discuss: topic 必填"
    if isinstance(participants, str):
        participants = [x for x in re.split(r"[,，\s、/]+", participants) if x]
    participants = [str(p).strip().lower() for p in (participants or []) if str(p).strip()]
    if not participants:
        return False, "discuss: participants 必填（例如 ['antigravity','codex']）"
    bad = [p for p in participants if p not in AGENTS]
    if bad:
        return False, "discuss: 不认识的 agent %s（可选 %s）" % (bad, ", ".join(AGENTS))
    try:
        rounds = max(1, min(int(rounds), 5))
    except Exception:
        rounds = 1
    try:
        timeout_sec = int(timeout_sec or 180)
    except Exception:
        timeout_sec = 180
    try:
        max_reply_chars = max(200, min(int(max_reply_chars or 1200), 6000))
    except Exception:
        max_reply_chars = 1200
    ts = time.strftime("%Y%m%d-%H%M%S")
    md_path = os.path.join(THREADS_DIR, "discuss_%s.md" % ts)
    utterances = []
    for r in range(1, rounds + 1):
        for p in participants:
            prev = ["[第%d轮 %s] %s" % (rr, pa, tx[:max_reply_chars]) for (rr, pa, _o, tx) in utterances]
            body = "【多方协同讨论 · 请直接发言】\n议题：%s\n" % topic
            if (context or "").strip():
                body += "背景：%s\n" % context.strip()[:2000]
            body += "参与方：%s（当前第 %d/%d 轮，发言方：%s）\n" % ("、".join(participants), r, rounds, p)
            if prev:
                body += ("\n此前发言：\n" + "\n\n".join(prev)[-9000:] + "\n\n")
                body += ("现在轮到你（%s）发言：针对议题与此前发言给出判断——同意/补充/反对及理由、"
                         "你看到的遗漏或风险、下一步建议。不要复述别人原文；若已收敛可简短表态。"
                         "不要调用 ask_*/thread_send/discuss 等工具。控制在 %d 字以内。" % (p, max_reply_chars))
            else:
                body += ("\n你（%s）是第一位发言者：给出你对议题的分析与建议；"
                         "不要调用 ask_*/thread_send/discuss 等工具。控制在 %d 字以内。" % (p, max_reply_chars))
            ok, text = thread_send("rt-%s-%s" % (ts, p), body, agent=p, timeout_sec=timeout_sec)
            try:
                info = json.loads(text)
                if not isinstance(info, dict):
                    info = {}
            except Exception:
                info = {}
            reply = (info.get("reply") or "").strip()
            real_ok = bool(ok and reply)
            if not real_ok:
                reply = "（%s 未给出有效发言：%s）" % (p, (info.get("error") or text or "")[:300])
            utterances.append((r, p, real_ok, reply))
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# 多方协同讨论 · %s\n\n- 时间：%s\n- 参与方：%s\n" % (topic, _now_iso(), "、".join(participants)))
        if (context or "").strip():
            f.write("\n## 背景\n\n%s\n" % context.strip())
        for (r, p, real_ok, tx) in utterances:
            f.write("\n## 第 %d 轮 · %s%s\n\n%s\n" % (r, p, "" if real_ok else "（失败）", tx))
    lines = ["# 多方协同讨论完成 · %s" % topic, "完整记录：%s" % md_path, ""]
    for (r, p, real_ok, tx) in utterances:
        lines.append("【第%d轮 · %s%s】\n%s\n" % (r, p, "" if real_ok else "（失败）", tx[:max_display_chars]))
    out = "\n".join(lines)
    if len(out) > 12000:
        out = out[:12000] + "\n…（已截断，完整记录见 %s）" % md_path
    return any(o for (_r, _p, o, _t) in utterances), out


# --------------------------------------------------------------------------
# 异步接力（relay）：async_send 入队 → HTTP 守护里的常驻 dispatcher 串行执行 →
# 结果写 task + 公告板；wake_back 且未到 max_hops 时创建回执任务自动唤醒发起方
# --------------------------------------------------------------------------
RELAY_DIR = os.path.join(HUB_DIR, "relay")
RELAY_TASKS = os.path.join(RELAY_DIR, "tasks")
RELAY_BEAT = os.path.join(RELAY_DIR, "dispatcher.json")
RELAY_STOP = os.path.join(RELAY_DIR, "STOP")
os.makedirs(RELAY_TASKS, exist_ok=True)
RELAY_MAX_QUEUE = 30
RELAY_MAX_HOPS_LIMIT = 3
RELAY_RATE_PER_MIN = 20


def _task_path(tid):
    return os.path.join(RELAY_TASKS, str(tid) + ".json")


def _task_read(tid):
    try:
        with open(_task_path(tid), encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else None
    except Exception:
        return None


def _task_write(t):
    path = _task_path(t["id"])
    tmp = path + ".tmp" + uuid.uuid4().hex[:6]
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _task_update(tid, **fields):
    t = _task_read(tid)
    if not t:
        return None
    t.update(fields)
    _task_write(t)
    return t


def _task_all():
    out = []
    for p in glob.glob(os.path.join(RELAY_TASKS, "*.json")):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and d.get("id"):
                out.append(d)
        except Exception:
            continue
    return out


def _task_new(frm, to, message, thread=None, wake_back=True, max_hops=1, hop=0, parent=None,
              timeout_sec=180, cwd=None, sandbox=None, model=None, source="tool"):
    ts = time.time()
    tid = time.strftime("%Y%m%d-%H%M%S", time.localtime(ts)) + "-" + uuid.uuid4().hex[:6]
    t = {"id": tid, "created": _now_iso(), "created_ts": ts, "from": frm, "to": to,
         "message": message, "thread": thread or ("relay-%s-to-%s" % (_slug(frm), _slug(to))),
         "wake_back": bool(wake_back), "max_hops": int(max_hops), "hop": int(hop), "parent": parent,
         "timeout_sec": int(timeout_sec), "cwd": cwd, "sandbox": sandbox, "model": model,
         "source": source, "status": "queued", "attempts": 0, "started": None, "finished": None,
         "reply": None, "error": None, "native_id": None, "wake_task": None}
    _task_write(t)
    return t


def _dispatcher_info():
    beat = {}
    try:
        if os.path.isfile(RELAY_BEAT):
            beat = json.load(open(RELAY_BEAT, encoding="utf-8"))
    except Exception:
        beat = {}
    pid = beat.get("pid")
    return {"pid": pid, "alive": bool(pid and _pid_alive(pid)), "current": beat.get("current"),
            "beat": beat.get("updated"), "stopped_flag": os.path.isfile(RELAY_STOP)}


def _relay_counts():
    c = {"queued": 0, "running": 0, "done": 0, "failed": 0, "cancelled": 0}
    for t in _task_all():
        s = t.get("status")
        if s in c:
            c[s] += 1
    c["dispatcher"] = _dispatcher_info()
    return c


def _relay_beat(current=None):
    try:
        tmp = RELAY_BEAT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "updated": _now_iso(), "current": current}, f, ensure_ascii=False)
        os.replace(tmp, RELAY_BEAT)
    except Exception:
        pass


def _task_view(t, full=False):
    v = {k: t.get(k) for k in ("id", "created", "from", "to", "thread", "hop", "max_hops", "wake_back",
                               "parent", "status", "attempts", "started", "finished", "native_id",
                               "wake_task", "source")}
    v["message"] = (t.get("message") or "")[:400]
    if t.get("reply"):
        v["reply"] = t["reply"][:20000] if full else t["reply"][:4000]
    if t.get("error"):
        v["error"] = t["error"][:2000]
    return v


def async_send(frm, to, message, thread=None, wake_back=True, max_hops=1, hop=0, parent=None,
               timeout_sec=180, cwd=None, sandbox=None, model=None, source="tool"):
    """把消息排进异步队列（不等结果，立即返回 task_id）。dispatcher 串行调用 to；完成后回执/唤醒 from。"""
    frm = (frm or "").strip()
    to = (to or "").strip().lower()
    message = (message or "").strip()
    if not frm:
        frm = (os.environ.get("AGENT_HUB_CALLER") or "").strip() or "anonymous"
    if not message:
        return False, "async_send: message 不能为空"
    if to not in AGENTS:
        return False, "async_send: to 必须是 %s 之一" % " / ".join(AGENTS)
    if frm == to:
        return False, "async_send: from 与 to 不能相同（%s）；同一 Agent 不能给自己排异步任务" % to
    if len(message) > 8000:
        message = message[:8000] + "\n…（已截断）"
    try:
        max_hops = max(0, min(int(max_hops if max_hops is not None else 1), RELAY_MAX_HOPS_LIMIT))
    except Exception:
        max_hops = 1
    try:
        timeout_sec = max(20, min(int(timeout_sec or 180), 900))
    except Exception:
        timeout_sec = 180
    if source == "tool":
        tasks = _task_all()
        active = [t for t in tasks if t.get("status") in ("queued", "running")]
        if len(active) >= RELAY_MAX_QUEUE:
            return False, "async_send: 队列已满（queued+running=%d ≥ %d），等消化后再发" % (len(active), RELAY_MAX_QUEUE)
        now = time.time()
        recent = [t for t in tasks if (t.get("created_ts") or 0) > now - 60]
        if len(recent) >= RELAY_RATE_PER_MIN:
            return False, ("async_send: 速率上限（近 60s 已建 %d 个任务 ≥ %d），疑似自动接力循环，"
                           "先用 async_status 检查或等 1 分钟" % (len(recent), RELAY_RATE_PER_MIN))
    if cwd and not os.path.isdir(cwd):
        return False, "async_send: cwd 不存在: %s" % cwd
    if sandbox not in (None, "", "read-only", "workspace-write"):
        return False, "async_send: sandbox 只能是 read-only / workspace-write"
    thread = (thread or "").strip() or ("relay-%s-to-%s" % (_slug(frm), to))
    t = _task_new(frm, to, message, thread=thread, wake_back=bool(wake_back), max_hops=max_hops, hop=hop,
                  parent=parent, timeout_sec=timeout_sec, cwd=cwd, sandbox=sandbox, model=model, source=source)
    info = {"ok": True, "queued": True, "task_id": t["id"], "from": frm, "to": to, "thread": thread,
            "wake_back": bool(wake_back), "max_hops": max_hops, "hop": hop,
            "dispatcher": _dispatcher_info()}
    if not info["dispatcher"]["alive"]:
        info["note"] = "dispatcher 未在运行：任务已入队，HTTP 守护启动后会自动处理（bin\\start-http.cmd）"
    if wake_back and frm not in AGENTS:
        info["note_wake"] = "from=%r 不是 Agent 名（%s），完成后不会自动唤醒，只能 async_status/公告板查看" % (frm, "/".join(AGENTS))
    return True, json.dumps(info, ensure_ascii=False)


def async_status(task_id=None):
    if task_id:
        t = _task_read(task_id)
        if not t:
            return False, "async_status: 没有任务 %s" % task_id
        return True, json.dumps({"ok": True, "task": _task_view(t, full=True), "path": _task_path(task_id)},
                                ensure_ascii=False, indent=2)
    tasks = sorted(_task_all(), key=lambda t: (t.get("created_ts") or 0, t.get("id") or ""), reverse=True)[:20]
    out = {"ok": True, "relay": _relay_counts(), "tasks": [_task_view(t, full=False) for t in tasks]}
    return True, json.dumps(out, ensure_ascii=False, indent=2)


def async_wait(task_id, timeout_sec=300):
    t = _task_read(task_id)
    if not t:
        return False, "async_wait: 没有任务 %s" % task_id
    deadline = time.time() + max(1, min(int(timeout_sec or 300), 1200))
    while time.time() < deadline:
        t = _task_read(task_id) or t
        if t.get("status") in ("done", "failed", "cancelled"):
            return True, json.dumps({"ok": t.get("status") == "done", "timed_out": False,
                                     "task": _task_view(t, full=True), "path": _task_path(task_id)},
                                    ensure_ascii=False)
        time.sleep(0.8)
    t = _task_read(task_id) or t
    return True, json.dumps({"ok": False, "timed_out": True, "status": t.get("status"),
                             "task": _task_view(t, full=True), "path": _task_path(task_id)},
                            ensure_ascii=False)


def async_cancel(task_id):
    t = _task_read(task_id)
    if not t:
        return False, "async_cancel: 没有任务 %s" % task_id
    if t.get("status") == "queued":
        _task_update(task_id, status="cancelled", finished=_now_iso(), error="cancelled by request")
        return True, json.dumps({"ok": True, "cancelled": True, "task_id": task_id}, ensure_ascii=False)
    return False, json.dumps({"ok": False,
                              "error": "任务当前状态 %s，只有 queued 能取消（running 无法中断子进程）" % t.get("status"),
                              "task": _task_view(t)}, ensure_ascii=False)


def _relay_process_one(task):
    tid = task["id"]
    cur = _task_read(tid) or task
    if cur.get("status") != "queued":
        return
    _relay_beat(current=tid)
    _task_update(tid, status="running", started=_now_iso(), attempts=int(cur.get("attempts") or 0) + 1)
    to = cur.get("to")
    frm = cur.get("from")
    thread = cur.get("thread") or ("relay-%s-to-%s" % (_slug(frm), to))
    ok, text = thread_send(thread, cur.get("message") or "", agent=to, cwd=cur.get("cwd"),
                           sandbox=cur.get("sandbox"), timeout_sec=cur.get("timeout_sec") or 180,
                           model=cur.get("model"))
    try:
        info = json.loads(text)
        if not isinstance(info, dict):
            info = {}
    except Exception:
        info = {}
    reply = (info.get("reply") or "").strip()
    real_ok = bool(ok and reply)
    err = "" if real_ok else str(info.get("error") or (text or ""))[:2000]
    if real_ok:
        _task_update(tid, status="done", finished=_now_iso(), reply=reply[:20000],
                     native_id=info.get("native_id"), model=info.get("model"))
        board_post(to, "[relay #%s] %s → %s 完成：\n%s" % (tid, frm, to, reply[:2000]),
                   to=str(frm or "all"), kind="result")
    else:
        _task_update(tid, status="failed", finished=_now_iso(), error=err)
        board_post(to, "[relay #%s] %s → %s 失败：%s" % (tid, frm, to, err[:800]),
                   to=str(frm or "all"), kind="result")
    # 自动回执：未到 max_hops 且发起方是 Agent → 反向创建唤醒任务
    if cur.get("wake_back") and frm in AGENTS and frm != to:
        hop = int(cur.get("hop") or 0)
        maxh = int(cur.get("max_hops") or 0)
        if hop < maxh:
            if real_ok:
                msg = ("【异步回执 · 来自 %s（任务 #%s，第 %d/%d 跳，经 agent-hub 自动唤醒）】\n"
                       "你此前经 async_send 发给 %s 的请求：\n%s\n\n对方已完成，答复如下：\n%s\n\n"
                       "请基于以上内容继续处理并给出你的最终答复（若这就是最终结果，直接整理给用户）。"
                       "注意：已是自动接力链的一部分，不要无休止再 async_send 互相转交；如确需追问请简短说明原因。"
                       % (to, tid, hop + 1, maxh, to, (cur.get("message") or "")[:600], reply[:6000]))
            else:
                msg = ("【异步回执 · 失败通知（任务 #%s，第 %d/%d 跳，经 agent-hub 自动唤醒）】\n"
                       "你此前经 async_send 发给 %s 的请求：\n%s\n\n对方未能完成：%s\n"
                       "请判断是否需要改用其他方式，或把失败情况交代给用户。"
                       % (tid, hop + 1, maxh, to, (cur.get("message") or "")[:600], err[:800]))
            child = _task_new(to, frm, msg, thread="relay-%s-to-%s" % (_slug(to), _slug(frm)),
                              wake_back=True, max_hops=maxh, hop=hop + 1, parent=tid,
                              timeout_sec=cur.get("timeout_sec") or 180, source="wake")
            _task_update(tid, wake_task=child["id"])
            log("relay %s ok=%s -> wake %s (%s -> %s hop %d/%d)" % (tid, real_ok, child["id"], to, frm, hop + 1, maxh))
            return
    log("relay %s finished ok=%s (%s)" % (tid, real_ok, "done" if real_ok else "failed"))


def _relay_loop():
    """HTTP 守护进程内的常驻 dispatcher：串行消费 relay/tasks 里 status=queued 的任务。"""
    log("relay dispatcher started pid=%s" % os.getpid())
    for t in _task_all():
        if t.get("status") == "running":
            if int(t.get("attempts") or 0) >= 2:
                _task_update(t["id"], status="failed", finished=_now_iso(), error="dispatcher 重启多次中断该任务")
            else:
                _task_update(t["id"], status="queued")
    while True:
        try:
            if os.path.isfile(RELAY_STOP):
                _relay_beat(current=None)
                time.sleep(2.0)
                continue
            tasks = _task_all()
            queued = [t for t in tasks if t.get("status") == "queued"]
            queued.sort(key=lambda t: (t.get("created_ts") or 0, t.get("id") or ""))
            _relay_beat(current=queued[0]["id"] if queued else None)
            if queued:
                _relay_process_one(queued[0])
            else:
                time.sleep(1.5)
        except Exception as e:  # noqa
            log("relay loop error: %r" % e)
            time.sleep(2.0)


def hub_status(probe=False):
    codex = find_codex()
    node = find_node()
    wb = find_workbuddy_cli()
    dbr = find_doubao_remote()
    dex = find_doubao_exe()
    ags = ag_servers()
    items = _board_read_all()
    st = {
        "hub": {"version": VERSION, "dir": HUB_DIR, "board": BOARD_FILE,
                "board_entries": len(items), "http_url": "http://127.0.0.1:%d/mcp" % HTTP_PORT_DEFAULT,
                "threads": len(_load_index()), "threads_dir": THREADS_DIR,
                "relay": _relay_counts(),
                "python": sys.executable, "node": node},
        "agents": {
            "codex": {"callable": bool(codex), "entry": "codex exec", "exe": codex},
            "antigravity": {"callable": bool(ags), "entry": "product.v1.ConversationService (language_server)",
                            "ls": [{"port": p, "pid": pid} for p, c, pid in ags]},
            "workbuddy": {"callable": bool(wb and node), "entry": "codebuddy -p (内置 CLI)",
                          "cli": wb, "note": "入口存在不代表已登录；内置精简 CLI 已自动适配，实际收发请用 probe=true 验证"},
            "doubao": {"callable": bool(dbr and node and dex), "entry": "doubao-remote (CDP)",
                       "remote_js": dbr, "app_exe": dex, "note": "豆包需处于「快速」模式"},
        },
    }
    if probe:
        st["probe"] = {}
        for name, fn, args in (("codex", ask_codex, ("Reply with exactly: HUB_OK", None, 120)),
                               ("antigravity", ask_antigravity, ("Reply with exactly: HUB_OK", 180)),
                               ("workbuddy", ask_workbuddy, ("Reply with exactly: HUB_OK", None, 120)),
                               ("doubao", ask_doubao, ("请原样回复：HUB_OK", 90))):
            try:
                ok, raw = fn(*args)
                st["probe"][name] = {"ok": ok, "raw": raw[:400]}
            except Exception as e:  # noqa
                st["probe"][name] = {"ok": False, "raw": repr(e)}
    return True, json.dumps(st, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# 工具清单
# --------------------------------------------------------------------------
S_CWD = {"type": "string", "description": "子 Agent 的工作目录（绝对路径），默认 E:\\agent-hub"}
TOOLS = [
    {
        "name": "hub_status",
        "description": "查看本机 Agent 总线状态：各 Agent（codex / antigravity / workbuddy / doubao）的入口是否可用、Antigravity language_server 端口、公告板条目数。probe=true 时会对每个 Agent 发一条最小探活消息（较慢、会消耗少量额度）。",
        "inputSchema": {"type": "object", "properties": {
            "probe": {"type": "boolean", "description": "是否真实探活每个 Agent，默认 false"}},
            "additionalProperties": False},
    },
    {
        "name": "ask_codex",
        "description": "把任务交给本机 Codex CLI 执行（codex exec，独立会话、非交互），返回其最终答复。适合代码分析/修改/审查等。",
        "inputSchema": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "给 Codex 的完整指令"},
            "cwd": S_CWD,
            "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"], "description": "默认 read-only；需要它改文件时才用 workspace-write"},
            "timeout_sec": {"type": "integer", "description": "超时秒数，默认 300"}},
            "required": ["prompt"], "additionalProperties": False},
    },
    {
        "name": "ask_antigravity",
        "description": "把任务交给本机 Antigravity（Google）Agent：通过其 language_server 的本地 ConversationService 新建会话并等待回复，返回最终答复与 conversation_id。任务会在 Antigravity 界面里留下一个标题为「hub: ...」的会话。",
        "inputSchema": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "给 Antigravity 的完整指令"},
            "model": {"type": "string", "description": "可选：flash_lite / flash / pro 或具体 model id，默认 flash"},
            "timeout_sec": {"type": "integer", "description": "超时秒数，默认 420"}},
            "required": ["prompt"], "additionalProperties": False},
    },
    {
        "name": "ask_workbuddy",
        "description": "把任务交给本机 WorkBuddy 的内置 codebuddy CLI 无头执行（codebuddy -p），返回最终答复。注意：CLI 需完成一次独立登录才可用，未登录会返回明确提示。",
        "inputSchema": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "给 WorkBuddy 的完整指令"},
            "cwd": S_CWD,
            "timeout_sec": {"type": "integer", "description": "超时秒数，默认 300"}},
            "required": ["prompt"], "additionalProperties": False},
    },
    {
        "name": "ask_doubao",
        "description": "把任务交给本机豆包桌面端（通过 CDP 驱动，doubao-remote），发送消息并等待其最终回复。注意：豆包需处于「快速」对话模式（专家模式会返回成段思考文本）；需要豆包应用在运行（会自动带调试端口拉起）。",
        "inputSchema": {"type": "object", "properties": {
            "prompt": {"type": "string", "description": "给豆包的完整消息"},
            "timeout_sec": {"type": "integer", "description": "等待回复的秒数，默认 120"}},
            "required": ["prompt"], "additionalProperties": False},
    },
    {
        "name": "board_post",
        "description": "往共享公告板（E:\\agent-hub\\board\\board.jsonl）贴一条消息，供其他 Agent 或用户异步读取。用于交接、留结论、提请求。",
        "inputSchema": {"type": "object", "properties": {
            "author": {"type": "string", "description": "发帖者（codex / antigravity / workbuddy / doubao / 用户名）"},
            "text": {"type": "string", "description": "正文（支持 Markdown）"},
            "to": {"type": "string", "description": "目标对象，默认 all"},
            "kind": {"type": "string", "enum": ["note", "request", "decision", "result"], "description": "条目类型，默认 note"}},
            "required": ["author", "text"], "additionalProperties": False},
    },
    {
        "name": "board_read",
        "description": "读取共享公告板的消息（按 id 升序，可取最近 limit 条或 since_id 之后的新消息）。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "最多返回条数，默认 20，最大 200"},
            "author": {"type": "string", "description": "只看某个 author"},
            "to": {"type": "string", "description": "只看发给某对象（含 all）的消息"},
            "kind": {"type": "string", "description": "按类型过滤"},
            "since_id": {"type": "integer", "description": "只返回 id 大于该值的条目"}},
            "additionalProperties": False},
    },
    {
        "name": "thread_send",
        "description": "在一条【持续会话 thread】里给某个 Agent 发消息并拿到回复；重复用同一个 thread 名 = 同一个 Agent 在同一对话里继续（codex 用 codex exec resume、antigravity 用 send-message 带原生上下文；doubao/workbuddy 自动带历史）。用于 Agent 之间【直接互相触发多轮对话】：把上一步的结论/追问直接发回同一 thread 即可，不需要经用户转述。新 thread 必须给 agent（codex/antigravity/workbuddy/doubao）；已有 thread 自动沿用绑定的 agent。",
        "inputSchema": {"type": "object", "properties": {
            "thread": {"type": "string", "description": "thread 名（自己起，同一 name 即同一会话，如 'nx500-lut-review'）"},
            "message": {"type": "string", "description": "这次给对方的新消息（含必要上下文）"},
            "agent": {"type": "string", "description": "新 thread 必填：codex / antigravity / workbuddy / doubao"},
            "cwd": S_CWD,
            "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"], "description": "仅 codex 首轮生效，默认 read-only"},
            "model": {"type": "string", "description": "仅 antigravity 首轮生效（flash_lite/flash/pro）"},
            "timeout_sec": {"type": "integer", "description": "本轮等待秒数，默认 300"}},
            "required": ["thread", "message"], "additionalProperties": False},
    },
    {
        "name": "thread_read",
        "description": "读取某个 thread 的往来记录（用户侧消息 + 各 Agent 回复）。",
        "inputSchema": {"type": "object", "properties": {
            "thread": {"type": "string", "description": "thread 名"},
            "limit": {"type": "integer", "description": "最多返回最近多少条，默认 30"}},
            "required": ["thread"], "additionalProperties": False},
    },
    {
        "name": "thread_list",
        "description": "列出所有 thread：绑定 agent、轮数、是否原生续聊、native id、更新时间。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "discuss",
        "description": "多方协同讨论：hub 当主持人，让 participants 按轮次【自动轮流发言】，每个发言方都能看到议题、背景和此前所有发言（直接互相回应/补充/反驳）。当用户要求“让 A 和 B 商量/讨论/对一下/互相 review”，在任一客户端调用一次即可，不用让用户居中传达。耗时≈参与方数×轮次×单次调用秒数（如 2 方 1 轮约 20~60 秒）；完整记录写入 threads/discuss_<时间戳>.md。",
        "inputSchema": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "讨论议题（一句话）"},
            "participants": {"type": "array", "items": {"type": "string"}, "description": "参与方列表，如 [\"antigravity\",\"codex\"]（codex/antigravity/workbuddy/doubao）"},
            "rounds": {"type": "integer", "description": "轮数，默认 1（最多 5）；每轮每个参与方各发言一次"},
            "context": {"type": "string", "description": "可选背景材料/约束/已定结论"},
            "timeout_sec": {"type": "integer", "description": "单次发言等待秒数，默认 180"},
            "max_reply_chars": {"type": "integer", "description": "要求每次发言的字数上限，默认 1200"}},
            "required": ["topic", "participants"], "additionalProperties": False},
    },
    {
        "name": "async_send",
        "description": "【异步接力】把任务/消息排进异步队列后立即返回 task_id（不等结果）。常驻 dispatcher（在 HTTP 守护进程里）会串行调用目标 Agent；完成后结果写入 task 与公告板；若 wake_back=true（默认）且未超过 max_hops，hub 会自动给 from 发起一个新任务——把对方答复作为【异步回执】发回给 from 的 Agent 继续处理（自动唤醒，无需用户居中）。from 必须填你的 Agent 名（codex/antigravity/workbuddy/doubao）才会被自动唤醒；from 非 Agent 名（如 user）时只执行不唤醒。默认 max_hops=1：A 发 B → B 答 → A 被唤醒给最终答复。防失控：队列上限 30、近 60s 最多 20 个新任务、max_hops 上限 3。",
        "inputSchema": {"type": "object", "properties": {
            "from": {"type": "string", "description": "发起方 Agent 名：codex / antigravity / workbuddy / doubao（被 hub 调起时也可写自己的名字）"},
            "to": {"type": "string", "description": "接收方 Agent：codex / antigravity / workbuddy / doubao（不能等于 from）"},
            "message": {"type": "string", "description": "要对方做的事/问的话（≤8000 字）"},
            "thread": {"type": "string", "description": "可选：该方向使用的持续会话名，默认 relay-<from>-to-<to>（同一方向多次异步任务共享上下文）"},
            "wake_back": {"type": "boolean", "description": "完成后是否自动唤醒 from（默认 true）；false 则只写结果+公告板"},
            "max_hops": {"type": "integer", "description": "自动回执最多跳数，默认 1，最大 3；0 等于不唤醒"},
            "timeout_sec": {"type": "integer", "description": "dispatcher 等对方单次回复的秒数，默认 180（20~900）"},
            "cwd": S_CWD,
            "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"], "description": "仅 codex 用"},
            "model": {"type": "string", "description": "仅 antigravity 首轮用（flash_lite/flash/pro）"}},
            "required": ["from", "to", "message"], "additionalProperties": False},
    },
    {
        "name": "async_status",
        "description": "查异步接力：给 task_id 返回该任务完整状态（status=queued/running/done/failed/cancelled、reply、error、hop/max_hops、wake_task 等）；不给则返回 dispatcher 心跳（alive/pid/current）与最近 20 个任务摘要。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string", "description": "可选：任务 id（async_send 返回的 task_id）"}},
            "additionalProperties": False},
    },
    {
        "name": "async_wait",
        "description": "同步等待某个异步任务结束（轮询 task 文件，直到 done/failed/cancelled 或超时）。把 async_send 当同步用：发完立刻 wait 拿结果；返回 {ok, timed_out, task}。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string", "description": "任务 id"},
            "timeout_sec": {"type": "integer", "description": "最多等多少秒，默认 300（1~1200）"}},
            "required": ["task_id"], "additionalProperties": False},
    },
    {
        "name": "async_cancel",
        "description": "取消尚未开始的异步任务（只有 status=queued 能取消；running 无法中断子进程，会返回说明）。",
        "inputSchema": {"type": "object", "properties": {
            "task_id": {"type": "string", "description": "任务 id"}},
            "required": ["task_id"], "additionalProperties": False},
    },
]


def call_tool(name, args):
    """执行工具，统一返回 (text, is_error)。底层 ask_*/board_* 返回 (ok, text)。"""
    args = args or {}
    try:
        if name == "hub_status":
            _ok, _text = hub_status(probe=bool(args.get("probe")))
            return _text, (not _ok)
        if name == "ask_codex":
            prompt = args.get("prompt")
            if not prompt:
                return "ask_codex: prompt 必填", True
            res = ask_codex(prompt, cwd=args.get("cwd"), timeout_sec=int(args.get("timeout_sec") or 300),
                            sandbox=args.get("sandbox") or "read-only")
        elif name == "ask_antigravity":
            prompt = args.get("prompt")
            if not prompt:
                return "ask_antigravity: prompt 必填", True
            res = ask_antigravity(prompt, timeout_sec=int(args.get("timeout_sec") or 420),
                                  model=args.get("model"))
        elif name == "ask_workbuddy":
            prompt = args.get("prompt")
            if not prompt:
                return "ask_workbuddy: prompt 必填", True
            res = ask_workbuddy(prompt, cwd=args.get("cwd"), timeout_sec=int(args.get("timeout_sec") or 300))
        elif name == "ask_doubao":
            prompt = args.get("prompt")
            if not prompt:
                return "ask_doubao: prompt 必填", True
            res = ask_doubao(prompt, timeout_sec=int(args.get("timeout_sec") or 120))
        elif name == "board_post":
            res = board_post(args.get("author"), args.get("text"), args.get("to", "all"), args.get("kind", "note"))
        elif name == "board_read":
            res = board_read(limit=args.get("limit", 20), author=args.get("author"), to=args.get("to"),
                             kind=args.get("kind"), since_id=args.get("since_id"))
        elif name == "thread_send":
            res = thread_send(args.get("thread"), args.get("message"), agent=args.get("agent"),
                              cwd=args.get("cwd"), sandbox=args.get("sandbox"),
                              timeout_sec=args.get("timeout_sec"), model=args.get("model"))
        elif name == "thread_read":
            res = thread_read(args.get("thread"), limit=args.get("limit", 30))
        elif name == "thread_list":
            res = thread_list()
        elif name == "discuss":
            res = discuss(topic=args.get("topic"), participants=args.get("participants"),
                          rounds=args.get("rounds", 1), context=args.get("context", ""),
                          timeout_sec=args.get("timeout_sec", 180),
                          max_reply_chars=args.get("max_reply_chars", 1200))
        elif name == "async_send":
            res = async_send(args.get("from"), args.get("to"), args.get("message"),
                             thread=args.get("thread"), wake_back=args.get("wake_back", True),
                             max_hops=args.get("max_hops", 1), timeout_sec=args.get("timeout_sec", 180),
                             cwd=args.get("cwd"), sandbox=args.get("sandbox"), model=args.get("model"))
        elif name == "async_status":
            res = async_status(args.get("task_id"))
        elif name == "async_wait":
            res = async_wait(args.get("task_id"), timeout_sec=args.get("timeout_sec", 300))
        elif name == "async_cancel":
            res = async_cancel(args.get("task_id"))
        else:
            return "unknown tool: %s" % name, True
        ok, text = res
        return text, (not ok)
    except Exception as e:  # noqa
        log("tool %s failed: %r" % (name, e))
        return "tool %s 执行异常: %r" % (name, e), True


# --------------------------------------------------------------------------
# JSON-RPC / MCP
# --------------------------------------------------------------------------
SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
INSTRUCTIONS = (
    "agent-hub: 本机多 Agent 总线，四个 Agent（codex / antigravity / workbuddy / doubao）可以经由这里【直接互相触发对话】，"
    "不需要用户居中转述。\n"
    "1) 跨 Agent 协作：用户让 A 和 B 互相商量/对接/Review 时，直接调用 discuss(topic, participants=[...]) 让它们自动轮流对话并取回结论；"
    "需要和同一个 Agent 多轮往返时用 thread_send(同一 thread 名反复调用) —— codex 与 antigravity 是原生续聊（同一会话上下文），doubao/workbuddy 自动带历史。\n"
    "2) 单次委托：ask_codex / ask_antigravity / ask_workbuddy / ask_doubao（各返回该 Agent 的最终答复，失败时带 error）。\n"
    "3) 【异步接力】async_send(from, to, message, wake_back=true, max_hops=1) 立即返回 task_id，不等结果；"
    "常驻 dispatcher 会调用 to，完成后自动把对方答复以【异步回执】作为新消息唤醒 from 的会话（from 填自己的 Agent 名）。"
    "收到以“【异步回执】”开头的消息 = 你是被自动唤醒的发起方：直接处理对方答复并给出最终答复，不要再次无谓地互相转交。"
    "用 async_status / async_wait 查任务，async_cancel 取消尚未开始的；dispatcher 不在时可让用户 bin\\start-http.cmd。\n"
    "4) 异步留言：board_post / board_read；thread_read / thread_list 查历史；hub_status 查各入口与 relay 状态。\n"
    "5) 你是被调用方时：对方的消息就是你要完成的请求；需要对方补充信息或需要再转给第三个 Agent，直接调用相应工具并在最后给出你的结论。\n"
    "6) 不要在 discuss 的参与方会话里再调用 ask_*/thread_send/discuss（会递归）。"
)


def rpc_error(mid, code, message, data=None):
    e = {"code": code, "message": message}
    if data is not None:
        e["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": e}


def handle_rpc(msg):
    """处理单条 JSON-RPC 消息；返回响应 dict，或 None（通知）。"""
    if not isinstance(msg, dict):
        return rpc_error(None, -32600, "invalid request")
    mid = msg.get("id")
    method = msg.get("method")
    if method is None:
        return None  # 客户端发来的 response，忽略
    params = msg.get("params") or {}
    try:
        if method == "tools/call":
            log("rpc tools/call name=%s id=%s" % (params.get("name"), mid))
        else:
            log("rpc %s id=%s" % (method, mid))
    except Exception:
        pass
    if method == "initialize":
        ver = params.get("protocolVersion")
        if ver not in SUPPORTED_VERSIONS:
            ver = "2025-06-18"
        result = {"protocolVersion": ver,
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "agent-hub", "version": VERSION},
                  "instructions": INSTRUCTIONS}
    elif method.startswith("notifications/"):
        return None
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        text, is_err = call_tool(name, args)
        result = {"content": [{"type": "text", "text": text}], "isError": bool(is_err)}
    elif method == "resources/list":
        result = {"resources": []}
    elif method == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif method == "prompts/list":
        result = {"prompts": []}
    elif method == "logging/setLevel":
        result = {}
    elif method == "resources/read":
        return rpc_error(mid, -32602, "no resources")
    else:
        return rpc_error(mid, -32601, "Method not found: %s" % method)
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": result}


# ------------------------------- stdio ------------------------------------
def serve_stdio():
    out_lock = threading.Lock()
    stdout = sys.stdout.buffer

    def send(obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with out_lock:
            stdout.write(data)
            stdout.flush()

    def worker(msg):
        try:
            resp = handle_rpc(msg)
        except Exception as e:  # noqa
            resp = rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32603, "internal error: %r" % e)
        if resp is not None:
            send(resp)

    log("stdio session started (pid=%s)" % os.getpid())
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except Exception as e:  # noqa
            send(rpc_error(None, -32700, "Parse error: %r" % e))
            continue
        # 每个请求独立线程，避免长任务阻塞 ping / 通知
        threading.Thread(target=worker, args=(msg,), daemon=True).start()
    log("stdio session ended")


# ------------------------------- http -------------------------------------
def serve_http(port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "agent-hub/" + VERSION

        def log_message(self, fmt, *args):
            log("http %s - %s" % (self.address_string(), fmt % args))

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Authorization")
            self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

        def _send_json(self, code, obj, extra=None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.path.split("?")[0] in ("/mcp", "/mcp/"):
                # 本服务不主动推送 SSE；按规范返回 405
                self._send_json(405, {"error": "SSE stream not offered; POST JSON-RPC to /mcp"})
            elif self.path.split("?")[0] in ("/", "/health"):
                self._send_json(200, {"ok": True, "server": "agent-hub", "version": VERSION,
                                      "endpoint": "/mcp", "tools": [t["name"] for t in TOOLS]})
            else:
                self._send_json(404, {"error": "not found"})

        def do_DELETE(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if self.path.split("?")[0] not in ("/mcp", "/mcp/"):
                self._send_json(404, {"error": "not found"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except Exception:
                n = 0
            raw = self.rfile.read(n) if n > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8", "replace"))
            except Exception as e:  # noqa
                self._send_json(400, rpc_error(None, -32700, "Parse error: %r" % e))
                return
            extra = {}
            if isinstance(payload, list):
                resps = [r for r in (handle_rpc(m) for m in payload) if r is not None]
                if not resps:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self._cors()
                    self.end_headers()
                    return
                self._send_json(200, resps, extra)
                return
            if isinstance(payload, dict) and payload.get("method") == "initialize":
                extra["Mcp-Session-Id"] = uuid.uuid4().hex
            if isinstance(payload, dict) and payload.get("id") is None and str(payload.get("method", "")).startswith("notifications/"):
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers()
                return
            resp = handle_rpc(payload)
            if resp is None:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers()
                return
            self._send_json(200, resp, extra)

    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    log("http listening on http://127.0.0.1:%d/mcp" % port)
    # 异步接力 dispatcher：只随 HTTP 守护进程常驻（开机自启的 18900 实例），stdio 实例不跑，避免重复消费
    threading.Thread(target=_relay_loop, daemon=True, name="relay-dispatcher").start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description="agent-hub MCP server")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--stdio", action="store_true", help="MCP over stdio（默认）")
    g.add_argument("--http", nargs="?", const=HTTP_PORT_DEFAULT, type=int, metavar="PORT",
                   help="MCP over streamable HTTP（默认端口 %d）" % HTTP_PORT_DEFAULT)
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()
    if args.version:
        print("agent-hub", VERSION)
        return
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore
    except Exception:
        pass
    if args.http is not None:
        serve_http(args.http)
    else:
        serve_stdio()


if __name__ == "__main__":
    main()

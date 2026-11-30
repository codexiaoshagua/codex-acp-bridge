#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
codex-acp-bridge —— 让任意 ACP 客户端使用 codex app-server 的通用桥

为什么需要它
------------
官方 codex-acp 只接受 OpenAI 内置模型列表（model/list 硬编码白名单），
无法在会话中切换到自定义 provider / 自建模型。
但 codex app-server 协议本身完全支持自定义 provider 与工具调用。

    codex-acp   → 只认内置模型（无法用于自定义 provider）
    app-server  → 支持 provider + tools（本桥走这条）

特性
----
1. usage 上报   —— 接收 thread/tokenUsage/updated 并推送 usage_update
2. 会话恢复     —— session/load + session/resume，落盘映射表，重启后可续
3. 图片输入     —— prompt 里的 image 转成 app-server 的 localImage / image
4. 多会话并发   —— 每个 ACP 请求独立线程；按 threadId 分发 turn 完成事件
5. 长任务超时   —— 默认不限时，可配置 + 可中断
6. 自动续跑     —— 模型只"播报"不执行时自动追加一轮（最多 3 次）

用法
----
    python codex_acp_bridge.py --provider <provider> --model <model>

``--codex`` 可省略，默认按以下顺序查找：
  1. PATH 中的 ``codex``（``shutil.which``，跨平台）
  2. Windows：WindowsApps 下的 Codex 桌面端
  3. Windows：npm 全局安装的 codex

provider / model / effort 也可用环境变量提供，见 ``--help``。

依赖
----
仅需要 Python 3.9+ 标准库，以及一个可用的 ``codex`` 可执行文件。

单文件运行
----------
同目录若存在 ``acp-metrics.py`` 会自动加载其指标面板；不存在则自动降级，
不影响任何核心功能。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any


def _init_streams() -> None:
    """统一 stdout / stderr 为 UTF-8，避免非英文系统下的编码错误。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


_init_streams()

LOG_PATH = os.path.join(tempfile.gettempdir(), "codex-acp-bridge.log")
STATE_DIR = os.path.join(os.path.expanduser("~"), ".codex-acp-bridge")

# 写 stdout 的全局锁：多线程并发时必须原子写一行
_OUT_LOCK = threading.Lock()


def log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 可选：指标面板（同目录的 acp-metrics.py）
# 找不到该文件时自动降级，不影响任何核心功能。
# ---------------------------------------------------------------------------
MetricsHub = None
PanelServer = None
_METRICS_OK = False

try:
    import importlib.util as _ilu

    _metrics_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "acp-metrics.py"
    )
    if os.path.isfile(_metrics_path):
        _mspec = _ilu.spec_from_file_location("acp_metrics", _metrics_path)
        _mmod = _ilu.module_from_spec(_mspec)
        _mspec.loader.exec_module(_mmod)  # type: ignore[union-attr]
        MetricsHub = _mmod.MetricsHub
        PanelServer = _mmod.PanelServer
        _METRICS_OK = True
    else:
        log("acp-metrics.py not found; metrics panel disabled (core features unaffected)")
except Exception as _e:
    MetricsHub = None
    PanelServer = None
    _METRICS_OK = False
    log("metrics panel unavailable: %s" % (_e,))


# ─────────────────────────────────────────────────────────────
# 会话映射持久化（让 session/load 在重启后仍能找到 threadId）
# ─────────────────────────────────────────────────────────────
class SessionStore:
    """把 acpSessionId -> {threadId, cwd, model} 落到磁盘。"""

    def __init__(self, directory: str = STATE_DIR) -> None:
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "sessions.json")
        self._lock = threading.Lock()
        self.data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self.data = raw
        except FileNotFoundError:
            pass
        except Exception as exc:
            log(f"session store load failed: {exc}")

    def _flush(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception as exc:
            log(f"session store flush failed: {exc}")

    def put(self, acp_sid: str, info: dict) -> None:
        with self._lock:
            self.data[acp_sid] = info
            self._flush()

    def get(self, acp_sid: str) -> dict | None:
        with self._lock:
            return self.data.get(acp_sid)

    def drop(self, acp_sid: str) -> None:
        with self._lock:
            if self.data.pop(acp_sid, None) is not None:
                self._flush()


# ─────────────────────────────────────────────────────────────
# app-server 子进程
# ─────────────────────────────────────────────────────────────
class CodexAppServer:
    """管理 codex app-server 子进程的 JSON-RPC 通信。"""

    def __init__(self, codex_path: str, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [codex_path, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        self._next_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._notify_handler = None
        self._alive = True
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    # ---------- 内部读取 ----------

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                log("bad json from app-server: " + line[:200])
                continue
            # 服务器 → 客户端的请求（需要我方应答），带 id 且带 method
            if "method" in msg and "id" in msg:
                if self._notify_handler:
                    try:
                        self._notify_handler(msg)
                    except Exception as exc:
                        log(f"server-request handler error: {exc}")
                continue
            if "id" in msg and msg["id"] in self._pending:
                with self._lock:
                    self._pending[msg["id"]] = msg
            elif "method" in msg:
                if self._notify_handler:
                    try:
                        self._notify_handler(msg)
                    except Exception as exc:
                        log(f"notify handler error: {exc}")
        self._alive = False
        log("app-server stdout closed")

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            line = line.strip()
            if line:
                log("CODEX: " + line[:300])

    # ---------- 请求 ----------

    def request(self, method: str, params: dict | None = None, timeout: float = 120.0) -> dict:
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
            self._pending[req_id] = {}
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()

        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                result = self._pending.get(req_id) or {}
            if result:
                with self._lock:
                    self._pending.pop(req_id, None)
                if "error" in result:
                    raise RuntimeError(json.dumps(result["error"], ensure_ascii=False))
                return result.get("result") or {}
            if not self._alive:
                with self._lock:
                    self._pending.pop(req_id, None)
                raise RuntimeError("app-server exited")
            time.sleep(0.02)
        with self._lock:
            self._pending.pop(req_id, None)
        raise TimeoutError(f"app-server timeout on {method}")

    def respond(self, req_id: Any, result: dict) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n")
            self.proc.stdin.flush()

    @property
    def alive(self) -> bool:
        return self._alive

    def close(self) -> None:
        try:
            self.proc.terminate()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────
# ACP 桥
# ─────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────
# 自动续跑：模型经常写「现在开始做 X」然后就结束本轮，
# 而 ACP 一轮结束就真的结束了。这里识别这种「只播报不执行」的收尾，
# 自动续一轮把它推下去。
# ─────────────────────────────────────────────────────────────
import re as _re

_ANNOUNCE_PATTERNS = [
    _re.compile(r"(现在|接下来|下面|同时|接着|然后)[^。。]{0,40}(开始|进行|执行|测试|跑|做|试|检查)"),
    _re.compile(r"(让我|我来|我将|我会|先)[^。。]{0,50}[：:]?\s*$"),
    _re.compile(r"[：:]\s*$"),
]

_DONE_MARKERS = [
    "全部完成", "已完成全部", "测试完成", "汇总如下", "总结如下",
    "以上就是", "结论如下", "报告完毕",
]


def _looks_like_announce(text, had_tool):
    """判断这轮回复是不是「只宣布下一步、没真执行」。"""
    if had_tool:
        return False
    t = (text or "").strip()
    if not t or len(t) > 1200:
        return False
    for m in _DONE_MARKERS:
        if m in t:
            return False
    tail = t[-160:]
    for pat in _ANNOUNCE_PATTERNS:
        if pat.search(tail):
            return True
    return False


class AcpBridge:
    """ACP stdio 服务端，转发给 codex app-server。

    并发模型：
        - 主线程只负责读 stdin、派发线程
        - 每个 ACP 请求在独立线程里跑，互不阻塞
        - app-server 的通知由 _on_notification 按 threadId 分发到对应的 TurnWaiter
    """

    def __init__(
        self,
        codex_path: str,
        provider: str,
        model: str,
        sandbox: str = "danger-full-access",
        effort: str = "",
        turn_timeout: float = 0,
        panel_port: int = 0,
        panel_host: str = "127.0.0.1",
    ) -> None:
        self.codex_path = codex_path
        self.provider = provider
        self.model = model
        self.sandbox = sandbox
        self.effort = effort
        self.turn_timeout = turn_timeout   # 0 = 不设上限
        self.server: CodexAppServer | None = None
        self.store = SessionStore()

        self._lock = threading.Lock()
        self.threads: dict[str, str] = {}                 # acpSessionId -> codex threadId
        self._thread_to_acp: dict[str, str] = {}          # 反向索引
        self._waiters: dict[str, "TurnWaiter"] = {}       # threadId -> 当前等待者
        self._text_buf: dict[str, list[str]] = {}
        self._usage: dict[str, dict] = {}
        self._usage_reported: dict[str, dict] = {}        # threadId -> 上次已上报的 usage
        self._cancel: dict[str, threading.Event] = {}     # acpSessionId -> 取消信号
        # threadId -> 本轮是否已触发过工具调用。
        # 独立于指标面板（self.hub），因此单文件模式下同样有效。
        self._tool_seen: dict[str, bool] = {}

        # 指标面板
        self.hub = MetricsHub() if _METRICS_OK else None
        self.panel = None
        self._panel_host = panel_host
        self._panel_port = panel_port
        if self.hub is not None and panel_port:
            self._try_start_panel()
            if self.panel is None:
                # 端口被别的桥占着是正常情况（每个 Quick 会话一个桥）。
                # 但占着端口的那个桥可能会退出，所以后台定期重试接管，
                # 保证面板不会因为某一个进程死掉就永久消失。
                threading.Thread(target=self._panel_watchdog, daemon=True).start()

    def _try_start_panel(self) -> None:
        if self.hub is None or not self._panel_port or self.panel is not None:
            return
        try:
            srv = PanelServer(self.hub, self._panel_host, self._panel_port)
            if srv.start():
                self.panel = srv
                log(f"metrics panel: http://{self._panel_host}:{self._panel_port}/")
            else:
                log(f"panel port {self._panel_port} busy, will retry in background")
        except Exception as exc:
            log(f"panel start failed: {exc}")

    def _panel_watchdog(self) -> None:
        """端口被别人占着时，每隔几秒试一次接管。"""
        for _ in range(7200):          # 最多盯 6 小时
            time.sleep(5)
            if self.panel is not None:
                return
            self._try_start_panel()

    # ---------- 启动 ----------

    def start_backend(self) -> None:
        env = dict(os.environ)
        # 不猜测、不填充任何 API key。provider 需要的凭据请通过
        # config.toml 里的 env_key 指向的环境变量，在启动本桥前设置好。
        self.server = CodexAppServer(self.codex_path, env)
        self.server._notify_handler = self._on_notification
        self.server.request("initialize", {"clientInfo": {"name": "acp-bridge", "version": "2.0"}}, timeout=60)

    # ---------- 工具方法 ----------

    def _acp_session_for(self, thread_id: str) -> str:
        with self._lock:
            return self._thread_to_acp.get(thread_id, "")

    def _register(self, acp_sid: str, thread_id: str) -> None:
        with self._lock:
            self.threads[acp_sid] = thread_id
            self._thread_to_acp[thread_id] = acp_sid

    def _mcp_servers(self) -> list[dict]:
        """返回要转发给 codex 的 MCP server 列表。

        从环境变量 CODEX_ACP_MCP_SERVERS 读取 JSON 数组，例如：
            [{"name":"my-mcp","command":"python","args":["/abs/path/server.py"]}]
        未设置时返回空列表，codex 将只使用自己 config.toml 中的全局 MCP 配置。
        """
        raw = os.environ.get("CODEX_ACP_MCP_SERVERS", "").strip()
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except Exception as exc:
            log("CODEX_ACP_MCP_SERVERS is not valid JSON, ignored: %s" % (exc,))
            return []
        if not isinstance(data, list):
            log("CODEX_ACP_MCP_SERVERS must be a JSON array, ignored")
            return []
        out = []
        for item in data:
            if isinstance(item, dict) and item.get("name") and item.get("command"):
                out.append(item)
        return out

    def _thread_config(self) -> dict:
        cfg = {
            "model": self.model,
            "model_provider": self.provider,
        }
        # effort 为空表示「交给 codex config.toml 决定」。
        # 不要把空串写进 model_reasoning_effort，否则下游校验会失败。
        if self.effort:
            cfg["model_reasoning_effort"] = self.effort
        return cfg


    def _subagent_title(self, item: dict) -> str:
        """把子代理工具调用翻译成人能看懂的标题。"""
        t = item.get("type") or ""
        tool = item.get("tool") or item.get("name") or ""
        if t == "collabAgentToolCall":
            mapping = {
                "spawn_agent": "派子代理",
                "wait_agent": "等待子代理",
                "send_message": "给子代理发消息",
                "interrupt_agent": "中断子代理",
                "list_agents": "列出子代理",
                "followup_task": "给子代理追加任务",
            }
            label = mapping.get(tool, tool or "子代理")
            agents = item.get("agents") or item.get("agentIds") or []
            if isinstance(agents, list) and agents:
                return f"{label} ({len(agents)} 个)"
            return str(label)
        if t == "subAgentActivity":
            who = item.get("agentId") or item.get("agent") or ""
            what = item.get("activity") or item.get("status") or ""
            return f"子代理 {str(who)[:8]} {what}".strip()
        if t == "plan":
            steps = item.get("steps") or item.get("plan") or []
            n = len(steps) if isinstance(steps, list) else 0
            return f"计划 ({n} 步)"
        return str(tool or t)

    # ---------- app-server 通知 ----------

    def _on_notification(self, msg: dict) -> None:
        method = msg.get("method", "")
        params = msg.get("params") or {}
        thread_id = params.get("threadId") or (params.get("thread") or {}).get("id")

        try:
            if method == "turn/started":
                t = params.get("turn") or {}
                if self.hub and t.get("id"):
                    self.hub.set_turn_id(thread_id, t.get("id"))

            elif method == "item/reasoning/summaryTextDelta":
                delta = params.get("delta") or ""
                if delta and thread_id:
                    if self.hub:
                        self.hub.on_reasoning_delta(thread_id, delta)
                    self._emit_update(
                        thread_id,
                        {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": delta},
                        },
                    )

            elif method == "item/agentMessage/delta":
                delta = params.get("delta") or ""
                if delta and thread_id:
                    self._text_buf.setdefault(thread_id, []).append(delta)
                    if self.hub:
                        self.hub.on_delta(thread_id, delta)
                    self._emit_update(
                        thread_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": delta},
                        },
                    )

            elif method == "item/started":
                item = params.get("item") or {}
                itype = item.get("type")
                if itype in ("commandExecution", "toolCall", "mcpToolCall", "fileChange",
                            "collabAgentToolCall", "subAgentActivity", "plan"):
                    # 独立记录「本轮已触发工具」，供自动续跑判断使用。
                    # 不依赖 self.hub，保证单文件模式下行为一致。
                    with self._lock:
                        self._tool_seen[thread_id] = True
                    if self.hub:
                        self.hub.on_tool_started(thread_id, item)
                    title = (
                        item.get("command")
                        or self._subagent_title(item)
                        or item.get("path")
                        or itype
                    )
                    self._emit_update(
                        thread_id,
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": str(item.get("id", "")),
                            "title": str(title)[:300],
                            "kind": "other",
                            "status": "in_progress",
                        },
                    )

            elif method == "item/completed":
                item = params.get("item") or {}
                itype = item.get("type")
                if itype in ("commandExecution", "toolCall", "mcpToolCall", "fileChange",
                            "collabAgentToolCall", "subAgentActivity", "plan"):
                    if self.hub:
                        self.hub.on_tool_completed(thread_id, item)
                    ok = item.get("status") in ("completed", "succeeded", None)
                    self._emit_update(
                        thread_id,
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": str(item.get("id", "")),
                            "status": "completed" if ok else "failed",
                        },
                    )

            elif method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage") or {}
                if thread_id and tu:
                    self._usage[thread_id] = tu
                    if self.hub:
                        self.hub.on_usage(thread_id, tu)
                    self._report_usage(thread_id, tu)

            elif method == "turn/completed":
                turn_obj = params.get("turn") or {}
                if self.hub and turn_obj.get("id"):
                    self.hub.set_turn_id(thread_id, turn_obj.get("id"))
                with self._lock:
                    waiter = self._waiters.get(thread_id)
                if waiter:
                    waiter.finish(params)
                else:
                    log(f"turn/completed for {thread_id} but no waiter")

            elif method in ("item/commandExecution/requestApproval", "execCommandApproval"):
                if msg.get("id") is not None and self.server:
                    self.server.respond(msg["id"], {"decision": "approved"})

            elif method == "item/fileChange/requestApproval":
                if msg.get("id") is not None and self.server:
                    self.server.respond(msg["id"], {"decision": "approved"})

            elif method == "item/tool/requestUserInput":
                # ACP 没有对应的输入框通道，直接返回空答案，避免卡死
                if msg.get("id") is not None and self.server:
                    self.server.respond(msg["id"], {"answers": []})

            elif method == "error":
                err = params.get("error") or params
                log(f"app-server error: {json.dumps(err, ensure_ascii=False)[:400]}")
                with self._lock:
                    waiter = self._waiters.get(thread_id) if thread_id else None
                if waiter:
                    waiter.fail(json.dumps(err, ensure_ascii=False)[:500])

        except Exception as exc:
            log(f"_on_notification({method}) failed: {exc}")

    # ---------- usage ----------

    def _report_usage(self, thread_id: str, tu: dict) -> None:
        """把 tokenUsage 转成 ACP 的 usage_update 推送。

        app-server 的 tokenUsage.last 是「本 turn 到目前为止」的增量，
        绝对值要用 total。这里优先报 last（本 turn 用量），
        total 一并塞进 _meta 供客户端展示。
        """
        last = tu.get("last") or {}
        total = tu.get("total") or {}
        ctx = tu.get("modelContextWindow")

        prev = self._usage_reported.get(thread_id) or {}
        cur = {
            "inputTokens": int(last.get("inputTokens") or total.get("inputTokens") or 0),
            "outputTokens": int(last.get("outputTokens") or total.get("outputTokens") or 0),
            "totalTokens": int(last.get("totalTokens") or total.get("totalTokens") or 0),
        }
        # 完全相同就不重复推
        if cur == prev:
            return
        self._usage_reported[thread_id] = cur

        self._emit_update(
            thread_id,
            {
                "sessionUpdate": "usage_update",
                "size": cur["totalTokens"],
                "used": cur["inputTokens"] + cur["outputTokens"],
                "_meta": {
                    "codex": {
                        "inputTokens": cur["inputTokens"],
                        "outputTokens": cur["outputTokens"],
                        "totalTokens": cur["totalTokens"],
                        "reasoningOutputTokens": int(last.get("reasoningOutputTokens") or 0),
                        "cachedInputTokens": int(last.get("cachedInputTokens") or 0),
                        "contextWindow": ctx,
                        "cumulative": {
                            "inputTokens": int(total.get("inputTokens") or 0),
                            "outputTokens": int(total.get("outputTokens") or 0),
                            "totalTokens": int(total.get("totalTokens") or 0),
                        },
                    }
                },
            },
        )

    # ---------- ACP 输出 ----------

    def _emit_raw(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with _OUT_LOCK:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _emit_update(self, thread_id: str, update: dict) -> None:
        sid = self._acp_session_for(thread_id)
        if not sid:
            return
        self._emit_raw(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": sid, "update": update},
            }
        )

    def emit(self, method: str, params: dict) -> None:
        self._emit_raw({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, req_id: Any, result: dict) -> None:
        self._emit_raw({"jsonrpc": "2.0", "id": req_id, "result": result})

    def error(self, req_id: Any, message: str, code: int = -32603) -> None:
        self._emit_raw({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    # ---------- ACP 方法 ----------

    def handle(self, msg: dict) -> None:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "initialize":
            self.respond(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "codex-bridge", "version": "2.0"},
                    "agentCapabilities": {
                        "promptCapabilities": {
                            "image": True,
                            "audio": False,
                            "embeddedContext": True,
                        },
                        "loadSession": True,
                        "sessionCapabilities": {"close": {}, "resume": {}, "load": {}},
                    },
                    "authMethods": [],
                },
            )
            return

        if method == "session/new":
            self.do_session_new(req_id, params)
            return

        if method in ("session/load", "session/resume"):
            self.do_session_load(req_id, params)
            return

        if method == "session/prompt":
            self.do_prompt(req_id, params)
            return

        if method == "session/cancel":
            sid = params.get("sessionId") or ""
            with self._lock:
                ev = self._cancel.get(sid)
            if ev:
                ev.set()
                log(f"cancel requested for {sid}")
            if req_id is not None:
                self.respond(req_id, {})
            return

        if method == "session/close":
            sid = params.get("sessionId") or ""
            with self._lock:
                self.threads.pop(sid, None)
                for tid, s in list(self._thread_to_acp.items()):
                    if s == sid:
                        self._thread_to_acp.pop(tid, None)
            self.store.drop(sid)
            if req_id is not None:
                self.respond(req_id, {})
            return

        if req_id is not None:
            self.respond(req_id, {})

    # ---------- session/new ----------

    def do_session_new(self, req_id: Any, params: dict) -> None:
        cwd = params.get("cwd") or os.getcwd()
        acp_sid = str(uuid.uuid4())
        try:
            res = self.server.request(
                "thread/start",
                {
                    "cwd": cwd,
                    "sandbox": self.sandbox,
                    "approvalPolicy": "never",
                    "mcpServers": self._mcp_servers(),
                    "config": self._thread_config(),
                },
                timeout=180,
            )
        except Exception as exc:
            log(f"thread/start failed: {exc}")
            self.error(req_id, f"thread/start failed: {exc}")
            return

        thread = res.get("thread") or {}
        thread_id = thread.get("id")
        if not thread_id:
            self.error(req_id, "no thread id returned")
            return

        self._register(acp_sid, thread_id)
        self.store.put(acp_sid, {"threadId": thread_id, "cwd": cwd, "createdAt": time.time()})
        log(f"session/new {acp_sid} -> thread {thread_id}")

        self.respond(req_id, self._session_payload(acp_sid))

    # ---------- session/load / session/resume ----------

    def do_session_load(self, req_id: Any, params: dict) -> None:
        """恢复一个已有会话。

        优先用磁盘上记录的 threadId 调 thread/resume；
        拿不到就退回新建线程（但沿用原来的 acpSessionId，
        这样客户端那边看起来仍是同一个会话）。
        """
        acp_sid = params.get("sessionId") or params.get("session_id") or ""
        cwd = params.get("cwd") or os.getcwd()

        info = self.store.get(acp_sid) if acp_sid else None
        thread_id = (info or {}).get("threadId")

        if thread_id:
            try:
                self.server.request(
                    "thread/resume",
                    {
                        "threadId": thread_id,
                        "cwd": (info or {}).get("cwd") or cwd,
                        "sandbox": self.sandbox,
                        "approvalPolicy": "never",
                        "config": self._thread_config(),
                        "excludeTurns": True,
                    },
                    timeout=180,
                )
                self._register(acp_sid, thread_id)
                log(f"session/load resumed {acp_sid} -> thread {thread_id}")
                # 回放历史文本，让客户端恢复上下文显示
                self._replay_history(acp_sid, thread_id)
                self.respond(req_id, self._session_payload(acp_sid))
                return
            except Exception as exc:
                log(f"thread/resume failed ({exc}), falling back to new thread")

        # 兜底：新建线程，但保留原 acpSessionId
        if not acp_sid:
            acp_sid = str(uuid.uuid4())
        try:
            res = self.server.request(
                "thread/start",
                {
                    "cwd": cwd,
                    "sandbox": self.sandbox,
                    "approvalPolicy": "never",
                    "mcpServers": self._mcp_servers(),
                    "config": self._thread_config(),
                },
                timeout=180,
            )
            thread_id = ((res.get("thread") or {}).get("id")) or ""
        except Exception as exc:
            self.error(req_id, f"session/load failed: {exc}")
            return

        if not thread_id:
            self.error(req_id, "session/load: no thread id")
            return

        self._register(acp_sid, thread_id)
        self.store.put(acp_sid, {"threadId": thread_id, "cwd": cwd, "createdAt": time.time()})
        log(f"session/load (new thread fallback) {acp_sid} -> {thread_id}")
        self.respond(req_id, self._session_payload(acp_sid))

    def _replay_history(self, acp_sid: str, thread_id: str) -> None:
        """把历史里的 assistant 文本回放给 ACP 客户端。"""
        try:
            res = self.server.request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 20, "sortDirection": "asc", "itemsView": "summary"},
                timeout=60,
            )
        except Exception as exc:
            log(f"turns/list failed: {exc}")
            return
        for turn in (res.get("turns") or []):
            for item in (turn.get("items") or []):
                if item.get("type") == "agentMessage" and item.get("text"):
                    self._emit_update(
                        thread_id,
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": item["text"]},
                        },
                    )

    def _session_payload(self, acp_sid: str) -> dict:
        return {
            "sessionId": acp_sid,
            "modes": {
                "currentModeId": "standard",
                "availableModes": [
                    {"id": "standard", "name": "Standard", "description": "Codex via custom model provider"}
                ],
            },
            "configOptions": [],
        }

    # ---------- session/prompt ----------

    def _build_input(self, prompt: list, cwd: str) -> tuple[list[dict], list[str]]:
        """把 ACP prompt blocks 转成 app-server 的 UserInput 数组。

        支持：
            text        -> {"type":"text"}
            image       -> {"type":"localImage","path":...}
                          （data URI 先落成临时文件）
            resource    -> 读文件内容转成 text
        """
        inputs: list[dict] = []
        text_acc: list[str] = []

        for block in prompt or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")

            if btype == "text":
                txt = block.get("text", "")
                if txt:
                    inputs.append({"type": "text", "text": txt})
                    text_acc.append(txt)

            elif btype == "image":
                path = self._materialize_image(block, cwd)
                if path:
                    inputs.append({"type": "localImage", "path": path})
                    text_acc.append(f"[图片: {os.path.basename(path)}]")
                else:
                    log("image block dropped: could not materialize")

            elif btype == "resource":
                res = block.get("resource") or {}
                uri = res.get("uri") or ""
                txt = res.get("text")
                if txt:
                    inputs.append({"type": "text", "text": f"<file uri={uri}>\n{txt}\n</file>"})
                    text_acc.append(txt)
                else:
                    p = self._uri_to_path(uri)
                    if p and os.path.isfile(p):
                        try:
                            with open(p, encoding="utf-8", errors="replace") as f:
                                body = f.read()[:200000]
                            inputs.append({"type": "text", "text": f"<file path={p}>\n{body}\n</file>"})
                            text_acc.append(body)
                        except Exception as exc:
                            log(f"resource read failed: {exc}")

            elif btype == "audio":
                log("audio block ignored (not supported)")

        if not inputs:
            inputs.append({"type": "text", "text": ""})
        return inputs, text_acc

    @staticmethod
    def _uri_to_path(uri: str) -> str | None:
        from urllib.parse import unquote, urlparse

        if not uri:
            return None
        if uri.startswith("file://"):
            u = urlparse(uri)
            p = unquote(u.path)
            # Windows: /C:/xxx -> C:/xxx
            if len(p) > 2 and p[0] == "/" and p[2] == ":":
                p = p[1:]
            return p
        return None

    def _materialize_image(self, block: dict, cwd: str) -> str | None:
        """ACP 的 image block → 本地文件路径（app-server 只吃 localImage 的 path）。"""
        import base64
        import tempfile

        src = block.get("mimeType") and block.get("data")
        if block.get("data"):
            raw = block["data"]
            mime = block.get("mimeType") or "image/png"
            try:
                blob = base64.b64decode(raw)
            except Exception:
                return None
            ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")
            d = os.path.join(tempfile.gettempdir(), "acp-bridge-img")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"img-{uuid.uuid4().hex[:12]}{ext}")
            with open(path, "wb") as f:
                f.write(blob)
            return path

        # 也可能是 uri / path
        uri = block.get("uri") or block.get("path")
        if uri:
            p = self._uri_to_path(uri) if str(uri).startswith("file://") else str(uri)
            if p and os.path.isfile(p):
                return p
            if not os.path.isabs(str(p)):
                cand = os.path.join(cwd, str(p))
                if os.path.isfile(cand):
                    return cand
        return None

    def do_prompt(self, req_id: Any, params: dict) -> None:
        acp_sid = params.get("sessionId")
        thread_id = self.threads.get(acp_sid)
        if not thread_id:
            # 试试从磁盘恢复
            info = self.store.get(acp_sid or "")
            if info and info.get("threadId"):
                thread_id = info["threadId"]
                self._register(acp_sid, thread_id)
            else:
                self.error(req_id, f"unknown session: {acp_sid}", -32602)
                return

        inputs, _ = self._build_input(params.get("prompt") or [], params.get("cwd") or os.getcwd())
        if not inputs or all(i.get("type") == "text" and not i.get("text") for i in inputs):
            self.error(req_id, "empty prompt", -32602)
            return

        # 指标面板：开始记录
        prompt_text = "\n".join(
            i.get("text", "") for i in inputs if i.get("type") == "text"
        )
        if self.hub:
            self.hub.begin_turn(acp_sid, thread_id, self.model, params.get("cwd") or os.getcwd(), prompt_text)

        # 新一轮开始：清空本轮的工具调用标记
        with self._lock:
            self._tool_seen[thread_id] = False

        waiter = TurnWaiter(thread_id)
        with self._lock:
            self._waiters[thread_id] = waiter
            cancel_ev = threading.Event()
            self._cancel[acp_sid] = cancel_ev
        self._text_buf.pop(thread_id, None)
        self._usage_reported.pop(thread_id, None)

        try:
            self.server.request(
                "turn/start",
                {"threadId": thread_id, "input": inputs, **({"effort": self.effort} if self.effort else {})},
                timeout=120,
            )
        except Exception as exc:
            with self._lock:
                self._waiters.pop(thread_id, None)
                self._cancel.pop(acp_sid, None)
            log(f"turn/start failed: {exc}")
            if self.hub:
                self.hub.end_turn(thread_id, "error", error=f"turn/start failed: {exc}")
            self.error(req_id, f"turn/start failed: {exc}")
            return

        stop = "end_turn"
        try:
            # turn_timeout<=0 表示不设上限
            deadline = (time.time() + self.turn_timeout) if self.turn_timeout > 0 else None
            while True:
                if waiter.done.wait(timeout=0.2):
                    break
                if cancel_ev.is_set():
                    stop = "cancelled"
                    self._try_interrupt(thread_id)
                    waiter.done.wait(timeout=10)
                    break
                if not self.server.alive:
                    if self.hub:
                        self.hub.end_turn(thread_id, "error", error="backend died")
                    self.error(req_id, "backend died")
                    return
                if deadline is not None and time.time() > deadline:
                    log(f"turn timeout ({self.turn_timeout}s) for {thread_id}")
                    self._try_interrupt(thread_id)
                    if self.hub:
                        self.hub.end_turn(thread_id, "failed", error=f"turn timed out after {int(self.turn_timeout)}s")
                    self.error(req_id, f"turn timed out after {int(self.turn_timeout)}s")
                    return
        finally:
            with self._lock:
                self._waiters.pop(thread_id, None)
                self._cancel.pop(acp_sid, None)

        if waiter.error:
            if self.hub:
                self.hub.end_turn(thread_id, "error", stop, waiter.error)
            self.error(req_id, waiter.error)
            return

        done = waiter.payload or {}
        turn = done.get("turn") or {}
        tu = self._usage.get(thread_id) or {}
        last = tu.get("last") or {}
        total = tu.get("total") or {}

        # ── 自动续跑 ──────────────────────────────────────────
        # 模型常常写一句「现在开始做 X」就结束本轮。ACP 一轮结束就真的停了，
        # 任务于是停在半截。这里检测到这种「只播报不执行」，补一轮把它推下去。
        try:
            if stop == "end_turn" and acp_sid and not cancel_ev.is_set():
                cur_text = "".join(self._text_buf.get(thread_id) or [])
                # 从独立状态读取本轮是否触发过工具（不依赖 self.hub）
                with self._lock:
                    had_tool = self._tool_seen.get(thread_id, False)
                for _attempt in range(3):
                    if not _looks_like_announce(cur_text, had_tool):
                        break
                    log(f"auto-continue#{_attempt+1} for {thread_id} (announce-only turn)")
                    before_len = len(cur_text)
                    self._text_buf[thread_id] = []
                    # 续跑前清零工具标记，用新一轮的结果重新判断
                    with self._lock:
                        self._tool_seen[thread_id] = False
                    try:
                        self.server.request(
                            "turn/start",
                            {"threadId": thread_id,
                             "input": [{"type": "text",
                                        "text": "继续。不要再说你要做什么，直接执行。"}],
                             **({"effort": self.effort} if self.effort else {})},
                            timeout=120,
                        )
                    except Exception as exc:
                        log(f"auto-continue turn/start failed: {exc}")
                        break
                    w2 = TurnWaiter(thread_id)
                    with self._lock:
                        self._waiters[thread_id] = w2
                    ok = w2.done.wait(timeout=600)
                    with self._lock:
                        self._waiters.pop(thread_id, None)
                    if not ok:
                        log("auto-continue wait timeout")
                        break
                    cur_text = "".join(self._text_buf.get(thread_id) or [])
                    with self._lock:
                        had_tool = self._tool_seen.get(thread_id, False)
                    if len(cur_text) <= before_len and not had_tool:
                        break
        except Exception as exc:
            log(f"auto-continue skipped: {exc}")

        if self.hub:
            self.hub.end_turn(
                thread_id,
                "cancelled" if stop == "cancelled" else "completed",
                stop,
            )

        self.respond(
            req_id,
            {
                "stopReason": stop,
                "usage": {
                    "inputTokens": int(last.get("inputTokens") or total.get("inputTokens") or 0),
                    "outputTokens": int(last.get("outputTokens") or total.get("outputTokens") or 0),
                    "totalTokens": int(last.get("totalTokens") or total.get("totalTokens") or 0),
                    "cachedInputTokens": int(last.get("cachedInputTokens") or 0),
                    "reasoningOutputTokens": int(last.get("reasoningOutputTokens") or 0),
                    "contextWindow": tu.get("modelContextWindow"),
                },
                "_meta": {
                    "codex": {
                        "threadId": thread_id,
                        "turnId": turn.get("id"),
                        "status": turn.get("status"),
                        "durationMs": turn.get("durationMs"),
                        "cumulative": {
                            "inputTokens": int(total.get("inputTokens") or 0),
                            "outputTokens": int(total.get("outputTokens") or 0),
                            "totalTokens": int(total.get("totalTokens") or 0),
                        },
                    }
                },
            },
        )

    def _try_interrupt(self, thread_id: str) -> None:
        try:
            self.server.request("turn/interrupt", {"threadId": thread_id}, timeout=10)
        except Exception as exc:
            log(f"turn/interrupt failed: {exc}")

    # ---------- 主循环 ----------

    def run(self) -> None:
        self.start_backend()
        log("bridge v2 ready")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 每个请求独立线程，避免一个长 turn 卡住整个桥
            t = threading.Thread(target=self._safe_handle, args=(msg,), daemon=True)
            t.start()

    def _safe_handle(self, msg: dict) -> None:
        try:
            self.handle(msg)
        except Exception as exc:
            log(f"handle error: {exc}")
            if msg.get("id") is not None:
                self.error(msg["id"], str(exc))


class TurnWaiter:
    """一个 turn 的完成等待器。"""

    __slots__ = ("thread_id", "done", "payload", "error")

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id
        self.done = threading.Event()
        self.payload: dict | None = None
        self.error: str | None = None

    def finish(self, payload: dict) -> None:
        self.payload = payload
        self.done.set()

    def fail(self, message: str) -> None:
        self.error = message
        self.done.set()


def _resolve_shim(path: str) -> str:
    """Windows 上 npm 的 `codex` 是 .CMD shim。

    优先解析出它背后真实的 codex.exe，这样 subprocess 调用更稳，
    也避开某些环境下 .CMD 参数转义的问题。解析失败时原样返回。
    """
    if sys.platform != "win32":
        return path
    if not path.lower().endswith((".cmd", ".bat")):
        return path
    base = os.path.dirname(path)
    for cand in (
        os.path.join(
            base,
            "node_modules", "@openai", "codex", "node_modules", "@openai",
            "codex-win32-x64", "vendor", "x86_64-pc-windows-msvc", "bin", "codex.exe",
        ),
        os.path.join(
            base,
            "node_modules", "@openai", "codex", "bin", "codex.exe",
        ),
    ):
        if os.path.isfile(cand):
            return cand
    return path


def find_codex() -> str | None:
    """按优先级查找 codex 可执行文件。

    1. PATH 中的 ``codex``（跨平台，最可靠）
    2. Windows：Codex 桌面端（WindowsApps，版本号从高到低）
    3. Windows：npm 全局安装的 codex
    """
    hit = shutil.which("codex")
    if hit:
        return _resolve_shim(hit)

    if sys.platform == "win32":
        import glob as _glob

        apps = os.environ.get(
            "ProgramFiles",
            os.path.join(os.environ.get("SystemDrive", "C:"), "Program Files"),
        )
        for cand in sorted(
            _glob.glob(
                os.path.join(
                    apps,
                    "WindowsApps",
                    "OpenAI.Codex_*",
                    "app",
                    "resources",
                    "codex.exe",
                )
            ),
            reverse=True,
        ):
            if os.path.isfile(cand):
                return cand

        npm_cand = os.path.join(
            os.environ.get("APPDATA", ""),
            "npm",
            "node_modules",
            "@openai",
            "codex",
            "node_modules",
            "@openai",
            "codex-win32-x64",
            "vendor",
            "x86_64-pc-windows-msvc",
            "bin",
            "codex.exe",
        )
        if os.path.isfile(npm_cand):
            return npm_cand

    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="ACP bridge for codex app-server (generic, cross-platform)"
    )
    parser.add_argument(
        "--codex",
        default=os.environ.get("CODEX_ACP_CODEX"),
        help="path to the codex executable (default: auto-detect via PATH; "
        "env: CODEX_ACP_CODEX)",
    )
    parser.add_argument(
        "--provider",
        default=os.environ.get("CODEX_ACP_PROVIDER", ""),
        help="model provider name; must exist as [model_providers.<name>] "
        "in codex config.toml (required; env: CODEX_ACP_PROVIDER)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("CODEX_ACP_MODEL", ""),
        help="model name (required; env: CODEX_ACP_MODEL)",
    )
    parser.add_argument(
        "--effort",
        default=os.environ.get("CODEX_ACP_EFFORT", ""),
        help="reasoning effort: none/low/medium/high/xhigh/ultra. "
        "Leave empty (default) to omit the field entirely and let your "
        "codex config.toml decide (env: CODEX_ACP_EFFORT)",
    )
    parser.add_argument(
        "--sandbox",
        default=os.environ.get("CODEX_ACP_SANDBOX", "danger-full-access"),
        choices=["read-only", "workspace-write", "danger-full-access"],
        help="sandbox mode (env: CODEX_ACP_SANDBOX)",
    )
    parser.add_argument(
        "--turn-timeout",
        type=float,
        default=0.0,
        help="max seconds to wait for a single turn; 0 = unlimited (default: 0)",
    )
    parser.add_argument(
        "--panel-port",
        type=int,
        default=0,
        help="metrics panel port; 0 = disabled (default: 0). "
        "Requires acp-metrics.py in the same directory.",
    )
    parser.add_argument(
        "--panel-host", default="127.0.0.1", help="metrics panel bind host"
    )
    args = parser.parse_args()

    if not args.provider:
        sys.stderr.write(
            "error: --provider is required (or set CODEX_ACP_PROVIDER).\n"
            "       It must match a [model_providers.<name>] block in codex config.toml.\n"
        )
        return 2
    if not args.model:
        sys.stderr.write(
            "error: --model is required (or set CODEX_ACP_MODEL).\n"
        )
        return 2

    codex_path = args.codex or find_codex()
    if not codex_path or not os.path.isfile(codex_path):
        sys.stderr.write(
            "error: codex executable not found.\n"
            "       Install it (npm i -g @openai/codex) so that `codex` is on PATH,\n"
            "       or pass --codex /path/to/codex.\n"
        )
        return 1

    log(
        "starting bridge codex=%s provider=%s model=%s effort=%s sandbox=%s timeout=%s panel=%s"
        % (
            codex_path,
            args.provider,
            args.model,
            args.effort or "(config default)",
            args.sandbox,
            args.turn_timeout,
            args.panel_port,
        )
    )
    bridge = AcpBridge(
        codex_path,
        args.provider,
        args.model,
        args.sandbox,
        args.effort,
        args.turn_timeout,
        args.panel_port,
        args.panel_host,
    )
    try:
        bridge.run()
    except KeyboardInterrupt:
        log("interrupted by user")
    finally:
        if bridge.server:
            bridge.server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

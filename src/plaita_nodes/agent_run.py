"""AgentRunNode —— 经 agentproc 调用 Agent CLI（recursive / claude / …）。

设计（ADR-2026-08-27）：
- 配置层复用 flowcast 的 agents.json / providers.json（见 config.py）；
- 执行层走 agentproc Python SDK 的 in-process executor 机制；
- ``recursive-direct`` 是本包注册的直调执行器，语义照搬 flowcast 的
  ``runRecursiveDirect``：``recursive --workspace . --output-format json
  [--model M] [--max-steps N] [--allow-tools A,B] run "<prompt>"``，stdout 末尾为单个 JSON
  对象，取 ``.result`` 为回复、``.is_error`` 为失败。
- 输出：``{"text", "cli", "model", "session_id", "usage", "dry_run"}``，
  下游用 ``$NODE.<id>.text`` 引用。``model`` 供观测侧（plaita.obs 的
  generation 判定）归因 token 用量：profile.model → RECURSIVE_MODEL → agent 名。
- ``details=true`` 时 recursive 走 stream-json 输出，节点解析内部事件
  （工具调用、文本轮）为 ``observations`` 列表附进输出，供观测侧在
  agent span 下建子 observation——打开"agent 内部循环"的可见性。

日志脱敏：任何路径都不打印 apiKey / ANTHROPIC_AUTH_TOKEN。

沙箱执行（docs/sandbox-drivers-design.md v2.1）：节点声明 ``workspace``（infra 注册表
``.plaita/sandboxes.json`` 里的名字，可表达式）即进沙箱——driver 产包裹 argv，
agentproc runner 仍是唯一执行者；密钥只经 envfile 进容器，回传经 canary 脱敏。
``repo`` 直跑路径与无 workspace 的存量 flow 行为逐字节不变。

多租户 fail-closed（#5）：租户上下文非 default 时 ``repo`` 直跑默认拒绝
（``PLAITA_ALLOW_HOST_AGENT_RUN=1`` 由部署方显式放开）——直跑是 agent CLI 在
worker 宿主上免审批执行，只有沙箱才有 VM 边界。流式辅助路径
``recursive_stream_turn`` 同样在 Popen 前按 ``_tenant_guard`` 具名拒绝
（pn#20），其宿主 env 也经白名单重建。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import threading
from typing import Any, ClassVar, Dict, Optional

from pydantic import Field

from plaita import Node

from ._retry import DeterministicError
from ._subprocess_env import build_subprocess_env
from ._tenant_guard import refuse_non_default_tenant
from .config import EXECUTOR_ALIASES, resolve_agent


class AgentRunError(RuntimeError):
    pass


#: 宿主锁定型 executor：用宿主机器上的 CLI 二进制 + 本机登录态，不接受外部
#: provider 端点。这些 executor **不能在 workspace 沙箱内执行**（见
#: `_execute_sandboxed` 的 fail-closed 说明）。
#:
#: 判定口径与 config.py 的 `_MODEL_ONLY_TRANSLATORS` 对齐：该表列出的即
#: 「model 直接进 env、不需要 provider bundle」的执行器（当前只有 cursor）。
#: 新增此类 executor 时**两处都要登记**——这里决定「能否进沙箱」，那边决定
#: 「model 怎么进 env」。若两边不一致，会出现「沙箱里静默跑默认模型」这类
#: 难查的降级（2026-10-11 评审发现）。
_HOST_LOCKED_EXECUTORS = frozenset({"cursor"})


def _host_locked_executors() -> frozenset:
    """宿主锁定型 executor 名集合（可经 env 覆盖用于测试/灰度）。"""
    import os as _os

    raw = (_os.environ.get("PLAITA_HOST_LOCKED_EXECUTORS") or "").strip()
    if raw:
        return frozenset(x.strip() for x in raw.split(",") if x.strip())
    return _HOST_LOCKED_EXECUTORS

class AgentRunConfigError(AgentRunError, DeterministicError):
    """确定性配置/安全拒绝——不被 ``retryTimes`` 重试（A2R7-04）。

    覆盖：多租户直跑拒绝、执行器未接入、沙箱/凭据注册缺失、workspace 空值
    等「同参数重跑必然同样失败」的错误。Agent 自身非零退出 / ``is_error``
    仍按瞬态 ``AgentRunError`` 保留重试。
    """


def _ap_exit_cancelled() -> int:
    """agentproc 的 EXIT_CANCELLED（125）。agentproc 缺席时回退字面量——本常
    量在运行器契约层固定，直跑与沙箱两条路径共用。"""
    try:
        from agentproc.runner import EXIT_CANCELLED
        return int(EXIT_CANCELLED)
    except Exception:  # noqa: BLE001 — 可选依赖缺席
        return 125


_log = logging.getLogger(__name__)

# 多租户直跑 fail-closed（#5）：租户任务的 agent 默认只能进沙箱（``workspace``），
# 宿主直跑要部署方显式放开——直跑 = agent CLI 在 worker 宿主上免审批执行，
# 能读平台凭据与其它租户的产物。
HOST_RUN_OPT_OUT_ENV = "PLAITA_ALLOW_HOST_AGENT_RUN"
_opt_out_warned = False


def _multi_tenant_scope() -> Optional[str]:
    """多租户档的当前租户 id；单租户（无租户上下文 / default 租户）→ None。"""
    try:
        from plaita.tenant_context import DEFAULT_TENANT_ID, current_tenant
    except ImportError:  # plaita 0.5.x 无租户上下文 = 单租户
        return None
    tenant = current_tenant() or DEFAULT_TENANT_ID
    return None if tenant == DEFAULT_TENANT_ID else tenant


def _host_run_denied() -> Optional[str]:
    """宿主直跑应被拒时返回租户 id（None = 放行）。

    单机信任部署可显式设 ``PLAITA_ALLOW_HOST_AGENT_RUN=1`` 回到历史行为
    （每次进程生命周期内告警一次）。
    """
    tenant = _multi_tenant_scope()
    if tenant is None:
        return None
    if os.environ.get(HOST_RUN_OPT_OUT_ENV, "").strip() == "1":
        global _opt_out_warned
        if not _opt_out_warned:
            _opt_out_warned = True
            _log.warning("多租户 agent 宿主直跑被 %s=1 放行（tenant=%s）："
                         "agent 及其子进程可读宿主凭据，仅限单机信任部署",
                         HOST_RUN_OPT_OUT_ENV, tenant)
        return None
    return tenant


def _run_lock_key(workspace: str, run_key: Optional[str] = None) -> str:
    """遗言锁键 = workspace 绝对路径 (+ run 作用域)。

    同 workspace 的并发 run 各持一把锁：后开工者的 preflight 看不到兄弟 run
    的锁，不会把对方仍存活的 agent 当孤儿 killpg。
    """
    ws = os.path.abspath(workspace)
    return f"{ws}#{run_key}" if run_key else ws


try:  # POSIX：跨进程串行化。Windows 无 fcntl，退化为进程内 RLock。
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - 平台差异
    _fcntl = None

_GUARD_LOCKS: Dict[str, threading.RLock] = {}
_GUARD_LOCKS_LOCK = threading.Lock()
_GUARD_DEPTH = threading.local()


def _guard_path(lock_key: str) -> str:
    """与遗言锁同目录的 guard 文件（不污染 workspace / git 工作区）。"""
    from agentproc.run_lock import lock_path_for

    path = lock_path_for(lock_key)
    return str(path.with_name(path.name + ".guard"))


def _guard_rlock(guard_path: str) -> threading.RLock:
    with _GUARD_LOCKS_LOCK:
        lock = _GUARD_LOCKS.get(guard_path)
        if lock is None:
            lock = _GUARD_LOCKS[guard_path] = threading.RLock()
        return lock


@contextlib.contextmanager
def _run_lock_guard(lock_key: str):
    """把同一遗言锁键上的 preflight / 写锁 / 清锁串行化（A2R12-01/02）。

    竞态根因是「check → act」之间没有互斥：两个 stream 调用可同时越过
    preflight，后写者覆盖先写者的锁；`cleanup_stale_run` 的「读记录 → 判
    pid → unlink」之间也可能插入一次新锁写入，慢清理者随后删掉新锁。

    进程内用可重入 RLock（console 多线程共享 ``host-<pid>`` 键），跨进程用
    guard 文件的 ``flock``。可重入是必需的：``recursive_stream_turn`` 持锁
    跨 preflight→Popen→write，而 ``preflight_workspace`` 自身也要在直接调用
    时持锁（keeper reaper / 非流式路径）。
    """
    guard_path = _guard_path(lock_key)
    depths = getattr(_GUARD_DEPTH, "depths", None)
    if depths is None:
        depths = _GUARD_DEPTH.depths = {}
    if depths.get(guard_path):
        depths[guard_path] += 1
        try:
            yield
        finally:
            depths[guard_path] -= 1
        return

    with _guard_rlock(guard_path):
        try:
            os.makedirs(os.path.dirname(guard_path), exist_ok=True)
            fh = open(guard_path, "a+b")
        except OSError as exc:  # 锁目录不可写：保底进程内互斥，不阻断开工
            _log.warning("遗言锁 guard 文件不可用（仅进程内互斥）：%s: %s",
                         guard_path, exc)
            fh = None
        try:
            if fh is not None and _fcntl is not None:
                try:
                    _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
                except OSError as exc:  # pragma: no cover - 文件系统不支持
                    _log.warning("遗言锁 guard flock 失败（仅进程内互斥）：%s: %s",
                                 guard_path, exc)
            depths[guard_path] = 1
            try:
                yield
            finally:
                depths.pop(guard_path, None)
                if fh is not None and _fcntl is not None:
                    try:
                        _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
                    except OSError:  # pragma: no cover - 关闭 fd 即释放
                        pass
        finally:
            if fh is not None:
                fh.close()


def _clear_run_lock_owned(lock_key: str, pid: int) -> bool:
    """只清归属 ``pid`` 的遗言锁；兄弟 run 的锁原样保留（A2R12-01）。

    旧路径的 ``clear_run_lock`` 无条件 unlink：先结束者会删掉已由兄弟 run
    重建的锁，留下「活进程 + 无锁」——下一次 preflight 看到 clean 即放行
    并发写。#19 的终止语义不变：调用方仍在确认进程终态后才走到这里。
    """
    from agentproc import run_lock as _run_lock

    with _run_lock_guard(lock_key):
        path = _run_lock.lock_path_for(lock_key)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            owner = int(record["pid"])
        except FileNotFoundError:
            return True  # 已无锁可清
        except (OSError, ValueError, TypeError, KeyError):
            _log.warning("遗言锁不可读，保留给下一次 preflight 处置：%s", path)
            return False
        if owner != int(pid):
            _log.warning(
                "遗言锁归属不符，拒绝清除：lock=%s expected_pid=%s owner_pid=%s",
                path, pid, owner)
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return True
        except OSError as exc:
            _log.warning("遗言锁清除失败（保留给下一次 preflight）：%s: %s",
                         path, exc)
            return False
        return True


def preflight_workspace(workspace: str, *, run_key: Optional[str] = None,
                        grace_secs: float = 10.0) -> dict:
    """kill-before-start：开工前清理同 workspace 的孤儿 agent 进程组（G3）。

    孤儿 = worker 被 SIGKILL/OOM 硬死后遗存、仍在写 worktree 的 agent CLI
    进程组，经 agentproc 遗言锁（run_lock）定位。任一新 agent 开工前都应走
    这里——时序上保证「旧的死了新的才开工」，根除并发写。busy（疑似占用但
    身份无法核实）→ AgentRunError：宁可不开工也不并发写。
    供 AgentRunNode 直跑路径与 keeper reaper（WIP 快照前）复用。

    ``run_key`` 非空时锁键带 run 作用域：只清本 run 的锁，同 workspace 其它
    run 的 live agent 与锁一律不碰。

    「读记录 → 判 pid → unlink」在 ``_run_lock_guard`` 内执行，与同一键上的
    spawn/write/clear 互斥，清理者不会用旧快照删掉重建后的新锁（A2R12-02）。
    """
    from agentproc.run_lock import RunLockBusy, cleanup_stale_run

    lock_key = _run_lock_key(workspace, run_key)
    try:
        with _run_lock_guard(lock_key):
            info = cleanup_stale_run(lock_key, grace_secs=grace_secs)
    except RunLockBusy as exc:
        raise AgentRunError(f"workspace 孤儿清场未完成，拒绝开工：{exc}") from exc
    if info.get("action") in ("killed", "stale"):
        _log.warning("preflight 清理孤儿 agent：workspace=%s run_key=%s action=%s pid=%s command=%s",
                     os.path.abspath(workspace), run_key or "", info.get("action"),
                     info.get("pid"), info.get("command") or "")
    return info


# 沙箱模式 runner 超时 = 沙箱内墙钟 + 余量（设计 §6.4：宿主兜底，击杀权在沙箱内）
_RUNNER_TIMEOUT_MARGIN = 120


def _kill_process_group(proc: subprocess.Popen) -> None:
    """超时兜底：SIGKILL 整个进程组并回收（同 capture/gate 的击杀形态）。

    Popen 侧 start_new_session 使子进程自成进程组，killpg 连 agent 拉起的
    子树一起清；Windows 无 killpg（AttributeError），退回单进程 kill。
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


# ── recursive 直调执行器（语义 = flowcast runRecursiveDirect）──────────

def _make_recursive_handlers():
    # `_ctx` 是 agentproc 的**可选**第 4 参（`{"permission": ...}`，随
    # efc95e7「fail-closed permission posture」引入）。此处必须显式接收：
    # agentproc 恒以**位置参数**调用（`build_args_fn(msg, sid, env, ctx)`），
    # 签名不匹配会直接抛
    #   build_args() takes 3 positional arguments but 4 were given
    # ⇒ **整个 recursive 执行器不可用**。本仓 2026-10-11 实测复现。
    # 注：recursive-direct 无 permission 桥接（`--permission-mode auto` 已写死
    # 在 argv 里），故此处不使用 ctx，仅保持签名兼容。
    def build_args(message: str, session_id: str, env: dict,
                   _ctx: Optional[Dict[str, Any]] = None) -> list:
        bin_name = env.get("RECURSIVE_BIN", "recursive")
        args = [bin_name, "--workspace", env.get("RECURSIVE_WORKSPACE", "."),
                "--output-format", env.get("RECURSIVE_OUTPUT_FORMAT", "json"),
                # 无头自动化语义：recursive-direct 无 permission 桥接，
                # 不显式放行时工具调用会发 control_request 等待批准直至挂起
                "--permission-mode", "auto"]
        if env.get("RECURSIVE_MODEL"):
            args += ["--model", env["RECURSIVE_MODEL"]]
        if env.get("RECURSIVE_MAX_STEPS"):
            args += ["--max-steps", str(env["RECURSIVE_MAX_STEPS"])]
        if env.get("RECURSIVE_ALLOW_TOOLS"):
            # 工具白名单（agent 档案 env，逗号分隔）：不在名单里的工具在 run 之前
            # 从 recursive 的注册表移除。管线用它关掉后台子智能体
            # （run_background / check_background）——子智能体的模型请求没有
            # 超时，主 agent 会一直等到执行总预算把整轮掐掉（issue-keeper#36）。
            args += ["--allow-tools", str(env["RECURSIVE_ALLOW_TOOLS"])]
        if session_id:
            # 会话续跑（L2）：resume 是独立子命令（--resume 旗标不能与子命令
            # 同用），message 走 -p/--message。子进程无 TTY = resume 的
            # orphan tool_call 走默认 abort——会话由我方管线写入，不应有孤儿；
            # headless/输出格式等全局旗标与 run 共用（前置已加）。
            args += ["resume", session_id, "--message", message]
        else:
            args += ["run", message]
        return args

    return {"build_args": build_args}


# ── stream-json 内部事件 → 观测 observations ────────────────────────────
# recursive --output-format stream-json 是 Claude 兼容 NDJSON：
#   {"type":"system","subtype":"init",...}（跳过）
#   {"type":"stream_event",...}（原始增量，跳过）
#   {"type":"assistant","message":{content:[{type:"tool_use",name,id,input}|
#                                         {type:"text",text}], model, ...}}
#   {"type":"user","message":{content:[{type:"tool_result",tool_use_id,content}]}}
#   {"type":"result",...,"usage":{...}}（终态对象，聚合 usage 由它出）

_DETAILS_CAP = 50  # 单次 agent 运行的观测条数上限，防超长会话撑爆 trace

#: A2R8-05：协议行缓冲上限。此前 ``protocol_lines`` 无界 append——20k 行 ×
#: 1 KiB 常驻约 19.8 MiB，长会话/恶意输出可线性撑大 worker 内存。行数与
#: UTF-8 字节双闸，任一触界即停止驻留后续行，并留一条非 JSON 标记行。
MAX_PROTOCOL_LINES = 10_000
MAX_PROTOCOL_BYTES = 4 * 1024 * 1024


class _ProtocolLineBuffer:
    """有界协议行缓冲（A2R8-05）。

    超限后**继续消费但不驻留**：runner 的回调仍被调用，后续行直接丢弃，
    避免把截断变成执行失败。截断事实通过两条渠道暴露：末尾追加一条非 JSON
    标记行（``parse_stream_details`` / usage 扫描会跳过），以及 WARNING 日志。
    标记行不计入行/字节上限（上限外至多一条），保证截断永远可观测。
    """

    def __init__(self, *, redactor: Any = None,
                 max_lines: Optional[int] = None,
                 max_bytes: Optional[int] = None):
        self._redactor = redactor
        self._max_lines = MAX_PROTOCOL_LINES if max_lines is None else max_lines
        self._max_bytes = MAX_PROTOCOL_BYTES if max_bytes is None else max_bytes
        self._lines: list[str] = []
        self._bytes = 0
        self.truncated = False

    @property
    def lines(self) -> list[str]:
        """已驻留的协议行（截断时最后一条为标记行）。"""
        return self._lines

    def append(self, line: str) -> None:
        if self.truncated:
            return
        text = self._redactor.redact(line) if self._redactor is not None else line
        if not isinstance(text, str):  # 防御：驱动若回调 bytes/其他类型
            text = str(text)
        size = len(text.encode("utf-8", "surrogatepass"))
        if len(self._lines) >= self._max_lines or self._bytes + size > self._max_bytes:
            self._mark_truncated(observed_lines=len(self._lines) + 1,
                                 observed_bytes=self._bytes + size)
            return
        self._lines.append(text)
        self._bytes += size

    def _mark_truncated(self, *, observed_lines: int, observed_bytes: int) -> None:
        kept_lines, kept_bytes = len(self._lines), self._bytes
        self.truncated = True
        self._lines.append(
            "[plaita] protocol_lines truncated: kept "
            f"{kept_lines} lines / {kept_bytes} bytes "
            f"(limits {self._max_lines} lines / {self._max_bytes} bytes)"
        )
        _log.warning(
            "agent 协议行超过上限，已截断：kept=%d lines/%d bytes，"
            "limits=%d lines/%d bytes，首个越界行=%d/%d",
            kept_lines, kept_bytes, self._max_lines, self._max_bytes,
            observed_lines, observed_bytes,
        )


def parse_stream_details(lines) -> list[dict]:
    """把 recursive stream-json 行流解析为观测 observations 列表。

    - ``assistant`` 的 tool_use 与后续 ``user`` 的 tool_result 按 tool_use_id
      配对 → ``{"type":"span","name":"tool:<名>","input","output"}``
    - ``assistant`` 的 text 块 → ``{"type":"generation","name":"turn:<n>",
      "model","output"}``（逐轮 usage 本仓 provider 不上报，留空）
    - system / stream_event / result 行跳过；超出 _DETAILS_CAP 截断。
    """
    observations: list[dict] = []
    pending_tools: dict[str, dict] = {}  # tool_use_id → tool_use block
    turn_no = 0
    for raw in lines:
        line = raw.strip() if isinstance(raw, str) else ""
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = event.get("type")
        if etype == "assistant":
            message = event.get("message") or {}
            model = message.get("model")
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use":
                    pending_tools[block.get("id")] = block
                elif btype == "text" and (block.get("text") or "").strip():
                    turn_no += 1
                    observations.append({
                        "type": "generation", "name": f"turn:{turn_no}",
                        "model": model, "output": block.get("text"),
                    })
        elif etype == "user":
            message = event.get("message") or {}
            for block in message.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                tool_use = pending_tools.pop(block.get("tool_use_id"), None)
                if tool_use is None:
                    continue
                result = block.get("content")
                if isinstance(result, list):  # content block 数组 → 拼文本
                    result = "\n".join(
                        b.get("text", "") for b in result
                        if isinstance(b, dict) and b.get("type") == "text")
                observations.append({
                    "type": "span", "name": f"tool:{tool_use.get('name')}",
                    "input": tool_use.get("input"),
                    "output": result,
                })
        if len(observations) >= _DETAILS_CAP:
            break
    return observations[:_DETAILS_CAP]


def register_recursive_direct() -> None:
    """注册 recursive-direct 执行器到 agentproc。

    agentproc 是可选依赖：只在调用本函数时（``AgentRunNode`` 执行前、
    或 :func:`recursive_stream_turn`）才 import。不在模块级调用，
    保证未安装 agentproc 时 ``import plaita_nodes`` 仍然可用。
    """
    from agentproc import EXECUTORS

    if "recursive-direct" not in EXECUTORS:
        EXECUTORS["recursive-direct"] = {
            "cli_name": "recursive",
            "install_hint": "brew install kongjie/tap/recursive（或 cargo build --release）",
            # plain：stdout 整体作为 reply（recursive --output-format json 输出单个
            # JSON 对象而非 NDJSON），由本节点再做 .result 提取。
            "plain": True,
            "make_handlers": _make_recursive_handlers,
        }


def extract_recursive_result(stdout: str) -> dict:
    """从 recursive 的 stdout 提取末尾 JSON 对象（``--output-format json`` 为
    “单个结果对象收尾”）。

    策略：优先取**行首 ``{`` 起始**的最后一个可解析对象（日志噪声多出现在行中）；
    退回首个 ``{"`` 的括号配对扫描（跳过字符串内花括号，与 flowcast
    extractRecursiveJson 同款）；全部失败则把原文当 result 返回。
    """
    line_starts: list[int] = []
    lines = stdout.split("\n")
    offset = 0
    for line in lines:
        if line.lstrip().startswith("{"):
            line_starts.append(offset)
        offset += len(line) + 1
    find_idx = stdout.find('{"')

    # 扫描顺序：行首对象从后往前优先（结果对象在末尾），find('{"') 兜底
    scan_order = list(reversed(line_starts))
    if find_idx >= 0:
        scan_order.append(find_idx)

    for start in scan_order:
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(stdout)):
            ch = stdout[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(stdout[start:i + 1])
                    except json.JSONDecodeError:
                        break
    return {"result": stdout, "is_error": False, "raw": True}


class AgentRunNode(Node):
    """运行一个 Agent CLI 并返回其文本回复。

    JSON 字段：
    - ``agent``: agents.json 里的名字（默认 ``glm-52``），支持表达式
    - ``prompt``: prompt 文本，支持 ``{% ... %}`` 模板表达式
    - ``repo``: 工作目录（recursive 的 ``--workspace``；默认进程 cwd）
    - ``workspace``: 沙箱 workspace 名（``.plaita/sandboxes.json`` 注册表，支持表达式；
      与 ``repo`` 互斥——workspace=沙箱执行，repo=宿主直跑）。未注册名 fail-closed；
      求值为空硬失败（$INPUT 缺键静默 None 防线，设计 §4）
    - ``timeout_secs``: 超时秒数（默认 1800；flowcast 的 recursive 直路径无超时，
      这里是行为改进）
    - ``details``: 为 true 时收集 agent 内部事件（工具调用、文本轮）为输出
      里的 ``observations`` 列表，供观测侧建子 observation——recursive 切
      stream-json 后解析全文；claude-code 本走 stream-json，经协议行回调收集
    - ``dry_run``: 为 true（或流程 globalContext.dry_run=true）时不真正调用，
      返回 fake 文本
    - ``session``: 会话 id（支持表达式）。非空时 recursive 走 ``resume <sid>
      --message <prompt>`` 续会话而非 ``run``——断点续跑（L2）的接线面：前序
      run 的输出 ``session_id`` / 会话存储里检索到的 id 喂回来即续上下文。
      空/None = 全新 run（行为不变）。

    输出：``{"text", "cli", "model", "session_id", "usage", "dry_run"}``；
    ``details=true`` 且 recursive 时额外带 ``observations``。
    """

    node_type: ClassVar[str] = "agentrun"
    node_name: ClassVar[str] = "Agent 运行"

    agent: Optional[Any] = "glm-52"
    prompt: Optional[Any] = None
    repo: Optional[Any] = None
    workspace: Optional[Any] = None
    # 会话 id（支持表达式）：非空 → recursive 走 resume 续会话（L2 断点续跑）
    session: Optional[Any] = None
    # Any 而非 int：DSL 传参下是表达式串（issue-pipeline v0.3 per-repo 预算），
    # execute 内求值后转 int（pydantic 构造期会拒收 str 进 int 字段）
    timeout_secs: Any = Field(default=1800)
    details: bool = False
    dry_run: bool = False

    def validate(self) -> None:
        """构建期互斥校验（由 FlowBuilder.validate 调用；JSON 直载路径是 warning
        降级，运行期另有硬守卫）。"""
        if self.workspace is not None and self.repo is not None:
            raise AgentRunConfigError(
                "workspace 与 repo 互斥：workspace=沙箱执行，repo=宿主直跑路径，二选一")

    def execute(self, execution: Any) -> dict:
        agent_name = str(execution.evaluate(self.agent)) if self.agent is not None else "glm-52"
        prompt = execution.evaluate(self.prompt) if self.prompt is not None else ""
        repo = execution.evaluate(self.repo) if self.repo else None
        # 会话续跑（L2）：空/None 退化为全新 run；非空 → executor 侧 resume 形态
        session_id = str(execution.evaluate(self.session) or "") if self.session is not None else ""
        dry = self.dry_run or bool(execution.get_global_variable("dry_run", False))

        if dry:
            preview = prompt[:80] + ("…" if len(prompt) > 80 else "")
            return {"text": f"[dry-run] {agent_name} would run: {preview}",
                    "cli": agent_name, "model": None, "session_id": "",
                    "usage": None, "dry_run": True}

        # 沙箱分支（设计 §4/§8）：声明 workspace 即进沙箱；dry 最先判已保证
        # dry 下不解析注册表、不解析凭据、零 driver 调用。
        if self.workspace is not None:
            if repo:
                raise AgentRunConfigError(
                    "workspace 与 repo 互斥：workspace=沙箱执行，repo=宿主直跑路径，二选一")
            return self._execute_sandboxed(execution, agent_name, str(prompt))

        denied_tenant = _host_run_denied()
        if denied_tenant:
            raise AgentRunConfigError(
                f"多租户（tenant={denied_tenant}）不允许 agent 宿主直跑：节点声明 "
                f"workspace 走沙箱执行（VM 边界 + 密钥只经 envfile 进容器）；"
                f"单机信任部署可显式设 {HOST_RUN_OPT_OUT_ENV}=1 放行")

        profile = resolve_agent(agent_name, repo=repo)
        executor = profile["executor"]

        # kill-before-start（G3）：直跑路径的 workspace 即 agent 的工作目录，
        # 开工前清掉同 workspace 的孤儿；本次 spawn 也落遗言锁供下轮清理。
        # ``repo`` 缺省时工作区就是进程 cwd（节点文档的默认语义）——同构守卫
        # 不能只在 ``if repo:`` 里：默认 cwd 的孤儿 agent 同样会并发写，且没有
        # 遗言锁让下一次 run 看见（A2R7-08）。
        # 沙箱路径不走此门：VM 边界 + WorkspaceLease 已各管一摊。
        workspace = str(repo) if repo else os.getcwd()
        # run 作用域取 execution_id（每 dispatch 唯一）⇒ 原子锁文件按 run 分开；
        # 无 execution_id 的执行桩回退裸 workspace 键（今日行为）。同 _execute_sandboxed。
        run_scope = str(getattr(execution, "execution_id", "") or "")
        run_lock_key = _run_lock_key(workspace, run_scope or None)
        preflight_workspace(workspace, run_key=run_scope or None)

        # agentproc 延迟到执行时才 import（可选依赖，见 register_recursive_direct）
        register_recursive_direct()
        from agentproc import EXECUTORS as AP_EXECUTORS

        # 显式别名映射优先；否则若 agentproc 已内置同名 executor（或测试桩）直接使用
        ap_executor = EXECUTOR_ALIASES.get(executor, executor)
        if ap_executor not in AP_EXECUTORS:
            raise AgentRunConfigError(
                f"执行器 '{executor}' 未接入（agentproc 可用：{sorted(AP_EXECUTORS)}）；"
                f"如需其他 CLI 请在 agentproc executor 层扩展或加 EXECUTOR_ALIASES 映射"
            )

        from agentproc.runner import RunOptions
        from agentproc.runner import run as agentproc_run

        extra_env = dict(profile["env"])
        extra_env.setdefault("RECURSIVE_WORKSPACE", repo or ".")
        # details：recursive 切 stream-json 输出（plain 路径 reply=完整 stdout，
        # 全文后解析）；claude-code 本就走 stream-json（NDJSON 路径），经
        # on_protocol_line 收集原始行。两者事件同构（Claude 兼容），共用解析器。
        want_details = bool(execution.evaluate(self.details)) if self.details is not None else False
        if want_details and executor == "recursive":
            extra_env["RECURSIVE_OUTPUT_FORMAT"] = "stream-json"
        # 协议行始终收集（有界内存：A2R8-05）：executor 在进程内 NDJSON 路径
        # 不回调通用 usage 捕获（claude-code 的 parse_event 不产 usage），节点的
        # usage/observations 都从这里取。
        protocol = _ProtocolLineBuffer()

        def _on_protocol_line(line: str) -> None:
            protocol.append(line)

        # 观测归因（Langfuse generation 需 model 字段）：profile 显式 model →
        # provider 翻译出的执行器模型 env → agent 名兜底
        model = (profile.get("model")
                 or extra_env.get("RECURSIVE_MODEL")
                 or extra_env.get("CLAUDE_MODEL")
                 or agent_name)
        result = agentproc_run(
            {"executor": ap_executor},
            RunOptions(message=str(prompt), session_id=session_id,
                       extra_env=extra_env,
                       # ★ cwd=repo：**必须显式传**，否则 agent 继承【调度进程的 cwd】
                       # 而非目标仓（2026-10-11 端到端实测发现）。
                       #
                       # 危害：agent 在错误目录里干活 —— 它会读错仓的代码、把改动
                       # 写到别处，而 `has_changes` 查的是 worktree ⇒ 判「agent
                       # made no changes」⇒ **任务被静默丢弃**（不报错）。
                       # 实测：impl_agent=cursor-sonnet46 的 run，cursor 会话
                       # meta.json 记录 `cwd=/Users/kong/projects/infra4agent/issue-keeper`
                       # （= 我发起 bridge 的目录），而目标仓是 /tmp/e2e-repo。
                       #
                       # 对照：同文件 recursive **直调**路径（:703）一直有 `cwd=workspace`
                       # ⇒ 这才是正确形态；agentproc 路径遗漏了。
                       # 影响面：全部 14 个 agentproc executor（cursor/claude-code/
                       # codex/deepseek/…），非仅 cursor。
                       # repo 缺省时显式传 cwd：与 preflight/遗言锁用的是同一个
                       # workspace（进程 cwd），锁键与实际工作目录不会漂移。
                       cwd=workspace,
                       run_lock_key=run_lock_key,
                       timeout_secs=int(execution.evaluate(self.timeout_secs) or 1800),
                       # 协作式取消（2026-10 波次③步内中断）：worker 取消监听命中
                       # 标志键即置位 execution.cancel_event，agentproc 在等待子
                       # 进程期间观察到置位则分级击杀 agent 进程组（SIGTERM →
                       # kill_grace → SIGKILL），不再白等满 timeout_secs（默认
                       # 1800s）。无 cancel_event 的执行（单测/local 旧路径）→
                       # None，退化为纯超时驱动（现状）。
                       cancel_event=getattr(execution, "cancel_event", None),
                       on_protocol_line=_on_protocol_line),
        )
        if getattr(result, "exit_code", 0) == _ap_exit_cancelled():
            raise AgentRunError("agent 执行被取消（cancel_event 命中）")
        if result.error or result.exit_code != 0:
            raise AgentRunError(result.error or f"{agent_name} 退出码 {result.exit_code}")

        text, usage, observations = self._interpret_result(
            executor=executor, result=result, protocol_lines=protocol.lines,
            want_details=want_details)

        out = {"text": text, "cli": executor, "model": model,
               "session_id": result.session_id,
               "usage": usage, "dry_run": False}
        if observations is not None:
            out["observations"] = observations
        return out

    def _interpret_result(self, *, executor: str, result: Any,
                          protocol_lines: list, redactor: Any = None,
                          want_details: bool = False):
        """agentproc RunResult → (text, usage, observations)。

        直跑与沙箱两条路径共用；``redactor`` 非 None 时（沙箱路径）reply 与
        错误文案先过 canary 脱敏再解析（设计 §7.1）。协议行在追加时已脱敏。
        """
        red = (lambda t: t) if redactor is None else redactor.redact
        reply = red(result.reply)
        text = reply
        usage = result.usage
        observations: Optional[list[dict]] = None
        if executor == "recursive":
            parsed = extract_recursive_result(reply)
            if parsed.get("is_error"):
                raise AgentRunError(
                    f"recursive is_error: {red(str(parsed.get('result'))[:300])}")
            text = str(parsed.get("result") or "")
            # plain 直调路径 agentproc 解析不到 NDJSON 事件，usage 兜底取自
            # 结果对象本体（recursive --output-format json 自带 usage 字段）
            usage = result.usage or parsed.get("usage")
            if want_details:
                observations = parse_stream_details(reply.splitlines())
        elif protocol_lines:
            # claude-code 等流式执行器：终态 result 事件的 usage 兜底
            for raw in protocol_lines:
                stripped = raw.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "result" and isinstance(event.get("usage"), dict):
                    usage = result.usage or event["usage"]
                    break
            if want_details:
                observations = parse_stream_details(protocol_lines)
        return text, usage, observations

    @staticmethod
    def _resolve_spec_env(value: Any) -> str:
        """注册表 env 值：字面量（加载时已 ${VAR} 插值）或凭据引用
        ``{"credential": 名, "field": 字段(默认 token)}``（经 plaita.credentials）。"""
        if isinstance(value, dict) and value.get("credential"):
            from plaita.credentials import CredentialError, get_credential
            try:
                bundle = get_credential(str(value["credential"]))
            except CredentialError as exc:
                raise AgentRunConfigError(f"沙箱凭据解析失败：{exc}") from exc
            field_name = str(value.get("field") or "token")
            resolved = bundle.get(field_name)
            if resolved is None:
                raise AgentRunConfigError(
                    f"凭据 '{value['credential']}' 缺少字段 {field_name}")
            return str(resolved)
        return str(value)

    def _execute_sandboxed(self, execution: Any, agent_name: str, prompt: str) -> dict:
        """workspace 沙箱执行（设计 §3/§4/§6/§7）。

        顺序即纪律：注册表 fail-closed → lease 快速失败 → 凭据/env 白名单 →
        envfile(0600) → ensure（含抢占清残与幂等 provision）→ runner 执行 →
        失败 enforce → 脱敏回传；finally 焚 envfile、释放租约。
        """
        from . import sandbox as sb
        from .sandbox_docker import DockerDriver  # noqa: F401  # import 即注册 docker driver

        ws_key = execution.evaluate(self.workspace)
        ws_key = "" if ws_key is None else str(ws_key).strip()
        if not ws_key:
            raise AgentRunConfigError(
                "workspace 求值为空——拒绝执行（$INPUT 缺键会静默 None，"
                "空名会让所有迭代共享同一沙箱，设计 §4 None 静默守卫）")
        execution_id = str(getattr(execution, "execution_id", "") or "")
        if not execution_id:
            raise AgentRunConfigError(
                "execution 缺少 execution_id，无法派生 workspace handle")

        spec = sb.load_sandboxes().get(ws_key)
        if spec is None:
            raise AgentRunConfigError(
                f"workspace '{ws_key}' 未注册（fail-closed，运行期不自动创建）："
                f"请在 .plaita/sandboxes.json 定义后按名引用")
        # provision.git.branch 允许 flow 表达式（首个引用节点求值；须确定性，设计 §4）
        git = (spec.provision or {}).get("git")
        if isinstance(git, dict) and git.get("branch") is not None:
            git["branch"] = str(execution.evaluate(git.get("branch")) or "").strip() or None

        driver = sb.get_driver(spec.driver)
        if driver is None:
            raise AgentRunConfigError(
                f"沙箱 driver '{spec.driver}' 未注册（可用：{sorted(sb.SANDBOX_DRIVERS)}）")

        profile = resolve_agent(agent_name, repo=None)
        executor = profile["executor"]
        register_recursive_direct()
        from agentproc import EXECUTORS as AP_EXECUTORS

        ap_executor = EXECUTOR_ALIASES.get(executor, executor)
        if ap_executor not in AP_EXECUTORS:
            raise AgentRunConfigError(
                f"执行器 '{executor}' 未接入（agentproc 可用：{sorted(AP_EXECUTORS)}）；"
                f"如需其他 CLI 请在 agentproc executor 层扩展或加 EXECUTOR_ALIASES 映射"
            )
        # ── fail-closed：宿主锁定型 CLI 不进沙箱（2026-10-11，评审发现）──
        # 「锁定型」= 用**宿主机器上的 CLI 二进制 + 本机登录态**，不接受外部
        # provider 端点（见 config.py `_MODEL_ONLY_TRANSLATORS` 的 cursor）。
        # 这类 executor 进沙箱必失败，且失败形态是**误导性的**：
        #   ① 容器里根本没装该 CLI ⇒ `command not found`（跑到容器才报，
        #      此时 preflight 建 worktree + setup_command 已烧掉几十分钟）；
        #   ② 即便装了，也没有宿主登录态（凭据在宿主 keychain/配置里）；
        #   ③ 更隐蔽：沙箱分支的 env 白名单只透传 `RECURSIVE_MODEL`/
        #      `RECURSIVE_MAX_STEPS`（见下方 for knob），**CURSOR_MODEL 被丢弃**
        #      ⇒ 即使前两条都通了，模型选择会**静默退回 CLI 默认**。
        # 故在此显式拒绝，把「静默错跑」变成「响亮失败」。
        _host_locked = _host_locked_executors()
        if ap_executor in _host_locked:
            raise AgentConfigError(
                f"executor '{ap_executor}' 是宿主锁定型 CLI（依赖宿主二进制与"
                f"登录态），不能在 workspace 沙箱内执行——请为该 agent 段改用"
                f"沙箱可承载的 executor（如 recursive），或把该段移出沙箱路径。"
                f"（当前 profile: {agent_name}）"
            )

        sandbox_executor = sb.register_sandbox_executor(ap_executor)

        from agentproc.runner import RunOptions
        from agentproc.runner import run as agentproc_run

        wall_secs = int(execution.evaluate(self.timeout_secs) or 1800)
        runner_timeout = wall_secs + _RUNNER_TIMEOUT_MARGIN

        # env 白名单 = provider 翻译/agents.json env + 注册表 env；密钥只进 envfile
        env_whitelist = dict(profile["env"])
        for key, value in (spec.env or {}).items():
            env_whitelist[str(key)] = self._resolve_spec_env(value)
        redactor = sb.Redactor(env_whitelist)

        lease = sb.WorkspaceLease(
            sb.default_lease_store(), sb.handle_id(execution_id, ws_key),
            ttl=runner_timeout + 60.0)
        lease.acquire()  # 冲突 → SandboxLeaseError（快速失败，error 终态 + 指引重投）
        envfile = sb.write_envfile(env_whitelist)
        # 沙箱路径同样有界（A2R8-05）；脱敏在入缓冲前完成，字节按脱敏后计。
        protocol = _ProtocolLineBuffer(redactor=redactor)

        def _on_protocol_line(line: str) -> None:
            protocol.append(line)

        try:
            lease.start_heartbeat()
            handle = driver.ensure(spec, execution_id, ws_key)

            extra_env = sb.sandbox_extra_env(handle, spec, wall_secs, envfile,
                                             execution_id)
            extra_env["RECURSIVE_WORKSPACE"] = handle.path  # 容器内路径（非宿主路径）
            # argv 旋钮（非密钥）：build_args 组装 argv 需要它们；密钥不走 extra_env。
            # RECURSIVE_ALLOW_TOOLS 与宿主直跑路径同构（#23）：沙箱里的 agent 同样要
            # 受工具白名单约束——否则档案里剔除的后台子智能体工具一进沙箱就回来了。
            for knob in ("RECURSIVE_MODEL", "RECURSIVE_MAX_STEPS", "RECURSIVE_ALLOW_TOOLS"):
                if profile["env"].get(knob):
                    extra_env[knob] = profile["env"][knob]
            want_details = bool(execution.evaluate(self.details)) if self.details is not None else False
            if want_details and executor == "recursive":
                extra_env["RECURSIVE_OUTPUT_FORMAT"] = "stream-json"
            model = (profile.get("model")
                     or extra_env.get("RECURSIVE_MODEL")
                     or agent_name)

            result = agentproc_run(
                {"executor": sandbox_executor},
                RunOptions(message=prompt, extra_env=extra_env,
                           timeout_secs=runner_timeout,
                           # 协作式取消（波次③）：命中即击杀宿主侧包装进程组，
                           # 沙箱内的 driver.enforce 兜底最终击杀权（设计 §6.4）。
                           cancel_event=getattr(execution, "cancel_event", None),
                           on_protocol_line=_on_protocol_line),
            )
            if getattr(result, "exit_code", 0) == _ap_exit_cancelled():
                driver.enforce(handle)
                raise AgentRunError("agent 沙箱执行被取消（cancel_event 命中）")
            if result.error or result.exit_code != 0:
                driver.enforce(handle)  # 最终击杀权在 driver（设计 §6.4）
                raise AgentRunError(
                    redactor.redact(result.error or f"{agent_name} 退出码 {result.exit_code}"))

            text, usage, observations = self._interpret_result(
                executor=executor, result=result, protocol_lines=protocol.lines,
                redactor=redactor, want_details=want_details)
        finally:
            sb.burn_envfile(envfile)
            lease.release()

        out = {"text": text, "cli": executor, "model": model,
               "session_id": result.session_id,
               "usage": usage, "dry_run": False}
        if observations is not None:
            out["observations"] = observations
        out["workspace"] = handle.snapshot(env_names=env_whitelist.keys())
        return out


def recursive_stream_turn(task: str, *, workspace: str, profile: str = "glm-52",
                          model: Optional[str] = None,
                          max_steps: Optional[int] = None,
                          timeout_secs: int = 1800,
                          run_key: Optional[str] = None):
    """以流式方式跑一轮 recursive Agent（生成器：yield 事件 dict）。

    事件序列：
        {"type": "line", "text": str}            # agent 原始输出行（宿主可实时展示）
        {"type": "done", "ok": bool, "result": str, "error": str}
    供宿主进程（如 plaita-console 的 AI 流程生成）把编码 Agent 作为生成后端复用。
    消费方提前关闭生成器（SSE 断连 / ``gen.close()``）会终止 agent 进程组，
    确认终态后才释放遗言锁（#19）。

    pn#20：流式路径与非流式路径同构——非 default 租户在 ``Popen`` 之前具名
    拒绝（fail-closed）。流式宿主同样在 worker 宿主上免审批执行 agent CLI，
    不能因为调用面不同就绕过租户闸。
    """
    refuse_non_default_tenant("recursive_stream_turn")

    import time as _time

    workspace_abs = os.path.abspath(workspace)
    # 无 execution 上下文的宿主（console）：默认以宿主进程为 run 身份，避免两个
    # console 进程同 workspace 互相当孤儿杀；需要跨重启清场时由宿主显式传稳定 run_key。
    scope = run_key or f"host-{os.getpid()}"
    lock_key = _run_lock_key(workspace_abs, scope)

    register_recursive_direct()
    agent = resolve_agent(profile)
    env_extra = dict(agent["env"])
    env_extra.setdefault("RECURSIVE_WORKSPACE", workspace)
    if model:
        env_extra["RECURSIVE_MODEL"] = model
    handlers = _make_recursive_handlers()
    if agent.get("model"):
        env_extra.setdefault("RECURSIVE_MODEL", agent["model"])
    argv = handlers["build_args"](task, "", env_extra)
    # 子进程必须拿到 provider 凭证 env（否则无凭证运行得到空回复）；宿主
    # 其余环境经公共层白名单过滤，不整份继承（见 _subprocess_env）
    proc_env = build_subprocess_env(env_extra)
    from agentproc import run_lock as _run_lock
    # A2R12-01/02：preflight 的「查」与 spawn 后的「写锁」必须在同一临界区。
    # 否则两个调用都能越过 preflight（第二个看不到第一个尚未落盘的锁），后
    # 写者覆盖先写者的遗言锁；stale 清理也可能用旧快照删掉随后重建的新锁。
    with _run_lock_guard(lock_key):
        preflight_workspace(workspace_abs, run_key=scope)
        # 独立进程组：超时 killpg 连 agent 拉起的子树一起清（同 capture/gate 形态）
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=workspace, env=proc_env,
                                start_new_session=True)
        try:
            lock_path = _run_lock.write_run_lock(lock_key, proc.pid, argv)
            if lock_path is None:
                # A2R8-07 余量：write_run_lock 对 OSError（磁盘满/权限）是
                # best-effort 返回 None（agentproc.run_lock 契约）。只捕获
                # 异常会漏掉这条真实故障路径——agent 会无锁继续跑，成为
                # 下一次 preflight 看不见的孤儿。这里显式升级为写锁失败。
                raise AgentRunError(
                    "流式 agent 遗言锁写入失败（write_run_lock 返回 None："
                    "磁盘满/权限/锁目录不可写）")
        except BaseException:
            # A2R12-03：Popen 已成功但写锁失败（磁盘满/权限/注入异常）时，
            # 旧实现的 finally 尚未建立 → agent 继续跑且没有遗言锁，成为
            # 下一次 preflight 看不见的无锁孤儿。先终止并回收进程组，再
            # 按 pid 归属清掉可能已落盘的半截锁，最后原样抛出。
            _log.error("流式 agent 写遗言锁失败，终止已 spawn 的进程组 pid=%s"
                       "（workspace=%s）", proc.pid, workspace_abs)
            _kill_process_group(proc)
            try:
                _clear_run_lock_owned(lock_key, proc.pid)
            except Exception as exc:  # noqa: BLE001 — 不掩盖原始写锁异常
                _log.warning("写锁失败后的清锁异常（保留给 preflight）：%s", exc)
            raise
    try:
        yield from _stream_turn_body(proc, timeout_secs)
    finally:
        # 消费方提前关闭（SSE 断连 / gen.close()）→ GeneratorExit 在本层
        # finally 展开。必须先终止 agent 进程组并确认终态，再清遗言锁；
        # 反过来（旧实现）留下「进程仍活 + 锁已删」，下一次 preflight 看到
        # clean 即放行 → 同 workspace 无锁并发写（#19）。
        if _terminate_stream_process(proc):
            # 只清归属本 proc 的锁：兄弟 run 可能已在本锁被判 stale 后重建
            # 新锁，无条件 unlink 会再次留下「活进程 + 无锁」（A2R12-01）。
            _clear_run_lock_owned(lock_key, proc.pid)
        else:
            _log.error(
                "流式 agent pid=%s 未能确认终止，保留遗言锁 %s（workspace=%s）"
                "供下次 preflight 清场",
                proc.pid, lock_key, workspace_abs)


def _terminate_stream_process(proc: subprocess.Popen) -> bool:
    """收尾流式 agent：确保进程组已终止并回收；True = 已确认终态。

    正常完成时 ``_stream_turn_body`` 已 wait 过子进程 → 不杀、立即返回。
    提前关闭/异常退出时 SIGKILL 整组并做有界回收。返回 False 表示进程仍
    可能存活（kill 被拒 / D 状态 / 回收超时）：调用方**不得清锁**，把清场
    留给下一次 preflight 的 kill-before-start。
    """
    if proc.poll() is None:
        _kill_process_group(proc)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return False
    return True


def _stream_turn_body(proc: subprocess.Popen, timeout_secs: int):
    import time as _time

    lines: list[str] = []
    deadline = _time.monotonic() + timeout_secs
    timed_out = {"flag": False}

    def _drain_stderr() -> None:
        # stderr 排水线程：stderr=PIPE 却无人消费时，子进程写满管道缓冲
        # （Linux 上 ~64KB）即阻塞，stdout 永不 EOF → 调用方永久挂死。
        try:
            for _ in proc.stderr:  # type: ignore[union-attr]
                pass
        except (ValueError, OSError):
            pass

    finished = threading.Event()

    def _enforce_deadline() -> None:
        # 看门狗线程：deadline 到而进程仍在跑 → 击杀整个进程组。逐行读
        # stdout 只在行到达时才有机会检查 deadline，进程无输出挂死时
        # 只有这条路能保证调用方不永久阻塞。
        #
        # 正常完成时必须立刻退出（A2R11-06）：旧实现无条件 sleep(remaining)，
        # 短流的每次正常完成都会把线程睡满 timeout_secs（默认 1800s），
        # console 高频生成按 turn 线性累积。
        remaining = deadline - _time.monotonic()
        if remaining > 0 and finished.wait(remaining):
            return
        if finished.is_set():
            return
        if proc.poll() is None:
            timed_out["flag"] = True
            _kill_process_group(proc)

    threading.Thread(target=_drain_stderr, daemon=True).start()
    watchdog = threading.Thread(target=_enforce_deadline, daemon=True)
    watchdog.start()
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            yield {"type": "line", "text": line.rstrip("\n")}
            lines.append(line)

        # stdout EOF 后等退出，仍受 deadline 约束（历史实现 proc.wait() 无限等、
        # timed_out 在 wait 之后才判——进程挂死时调用方永久阻塞且超时形同虚设）。
        # 看门狗击杀后 stdout 同样 EOF，wait 会立即返回被杀退出码。
        try:
            proc.wait(timeout=max(deadline - _time.monotonic(), 0.0))
        except subprocess.TimeoutExpired:
            timed_out["flag"] = True
            _kill_process_group(proc)
    finally:
        # 正常完成 / 消费者提前 close：唤醒看门狗并短 join，线程不按
        # timeout_secs 滞留。看门狗若已在 killpg 中，join 超时也不影响
        # 终止语义（daemon 线程，且 killpg 自身有界）。
        finished.set()
        watchdog.join(timeout=1.0)

    stdout = "".join(lines)
    if timed_out["flag"]:
        yield {"type": "done", "ok": False, "result": "", "error": f"agent 超时（>{timeout_secs}s）"}
        return
    parsed = extract_recursive_result(stdout)
    if parsed.get("is_error"):
        yield {"type": "done", "ok": False, "result": "",
               "error": f"recursive is_error: {str(parsed.get('result'))[:300]}"}
        return
    yield {"type": "done", "ok": True, "result": parsed.get("result") or "", "error": ""}

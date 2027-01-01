#!/usr/bin/env python3
"""Stdio MCP server for GeminiDock-Win — 与原版 macOS 版工具名、参数、返回结构保持一致。

工具：
  dispatch(dir, brief_text, timeout?, timeout_min?, model?, background?, wait_seconds?)
  followup(conv_id, dir, text, timeout?, timeout_min?, model?, background?, wait_seconds?)
  status(all?, task_id?)

零第三方依赖；tools/call 走线程池并发，长任务等待期间 status / ping 立即返回。
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CLI_BIN = Path(os.environ.get("GEMINIDOCK_BIN") or os.environ.get("GEMINI_APP_RUN_BIN") or (SCRIPT_DIR / "geminidock.py"))

_STATE_ENV = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
if _STATE_ENV and _STATE_ENV.strip():
    STATE_DIR = Path(_STATE_ENV.strip())
elif os.name == "nt":
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
else:
    STATE_DIR = Path.home() / ".local" / "share" / "geminidock-win"

DEFAULT_WAIT_SECONDS = 145.0
BACKGROUND_PROBE_SECONDS = 2.5
MAX_SYNC_WAIT_SECONDS = 165.0
BRIEF_TTL_SECONDS = 86400.0

_SEQ_LOCK = threading.Lock()
_SEQ_COUNTER = 0
_STDOUT_LOCK = threading.Lock()


def _next_stamp() -> str:
    global _SEQ_COUNTER
    with _SEQ_LOCK:
        _SEQ_COUNTER += 1
        seq = _SEQ_COUNTER
    return f"{int(time.time())}-{os.getpid()}-{seq}-{uuid.uuid4().hex[:8]}"


def _reap_detached_proc(proc: subprocess.Popen, *cleanup_paths: Path | None) -> None:
    try:
        proc.wait()
    except Exception:
        pass
    finally:
        for path in cleanup_paths:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


def _spawn_kwargs() -> dict:
    kw: dict = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return kw


SERVER_INFO = {"name": "geminidock-win", "version": "0.11.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": (
            "向本机 Chrome 里的 Gemini 网页版派发一个独立的编码/文档/调研任务。Windows 版通过浏览器自动化驱动 Gemini 网页，"
            "成果写回 <dir>/.gemini-task/<task_id>/result.md。默认最多等待 145 秒，超时未完成则保留后台进程并优雅返回 "
            "running 状态与 task_id/conv_id（不触发客户端 3 分钟报错）；传 background=true 可在 2.5 秒健康检查后立即后台返回。"
            "等待期间同一连接的 status 查询不会被阻塞。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "brief_text": {"type": "string", "description": "任务书正文内容（会完整内联进发给 Gemini 的消息）"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout）",
                },
                "model": {"type": "string", "description": "可选：指定模型名称（实验性）；不传则沿用界面当前模型"},
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": (
            "在已有 Gemini 网页对话（conv_id）中继续追问，沿用该对话上下文。默认最多等待 145 秒，超时不杀进程转为返回 running；"
            "传 background=true 可异步后台执行。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID（dispatch 返回的 conv_id）"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "后台任务自身总超时（分钟），默认 15", "default": 15},
                "timeout_min": {
                    "type": "number",
                    "description": "可选：显式指定分钟单位的后台总超时（优先于 timeout）",
                },
                "model": {"type": "string", "description": "可选：指定模型名称（实验性）"},
                "background": {
                    "type": "boolean",
                    "description": "是否异步后台派发（仅短检不阻塞），默认 false",
                    "default": False,
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "同步模式下 MCP 最多等待秒数（默认 145，上限 165；超时不杀任务，转为返回 running）",
                    "default": 145,
                },
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 GeminiDock 任务状态；传入 task_id 时直接返回该任务结构化状态及已生成的 result.md 内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务（未传 task_id 时生效）", "default": False},
                "task_id": {"type": "string", "description": "可选，指定任务 ID（如 20261229-093500-<UUID>）或 PID 查询单任务详情与 result.md"},
            },
        },
    },
]


def _cleanup_old_files(folder: Path, max_age_sec: float = BRIEF_TTL_SECONDS) -> None:
    if not folder.is_dir():
        return
    cutoff = time.time() - max_age_sec
    for item in folder.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            continue


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_json_safe(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _find_task_by_pid(pid: int) -> dict:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir():
        return {}
    for path in sorted(tasks_dir.glob("*.json"), key=_safe_mtime, reverse=True):
        data = _read_json_safe(path)
        if data.get("pid") == pid:
            return data
    return {}


def _find_conv_id_for_result(result_path: str) -> str:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir() or not result_path:
        return ""
    for path in sorted(tasks_dir.glob("*.json"), key=_safe_mtime, reverse=True):
        data = _read_json_safe(path)
        if data.get("result_path") == result_path and data.get("conv_id"):
            return str(data["conv_id"])
    return ""


def _read_text_safe(path_str: str) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259
            return False
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_bool_arg(args: dict, key: str, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if not low:
            return default
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise ValueError(f"参数 {key} 必须是布尔值")


def _resolve_timeout_minutes(args: dict) -> float:
    raw = args.get("timeout_min")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = args.get("timeout")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 15.0
    if isinstance(raw, bool):
        raise ValueError("timeout/timeout_min 必须是大于 0 的有限数字")
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise ValueError("timeout/timeout_min 必须是大于 0 的有限数字")
    return val


def _resolve_wait_seconds(args: dict) -> float:
    raw = args.get("wait_seconds")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_WAIT_SECONDS
    if isinstance(raw, bool):
        raise ValueError("wait_seconds 必须是非负有限数字")
    val = float(raw)
    if not math.isfinite(val) or val < 0:
        raise ValueError("wait_seconds 必须是非负有限数字")
    return val


def _require_str_arg(args: dict, key: str, *, forbid_leading_dash: bool = False) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"缺少必填字符串参数: {key}")
    if "\x00" in val:
        raise ValueError(f"参数 {key} 包含非法空字节")
    if forbid_leading_dash and val.strip().startswith("-"):
        raise ValueError(f"参数 {key} 不能以 '-' 开头")
    return val


def _optional_str_arg(args: dict, key: str, *, allow_int: bool = False, forbid_leading_dash: bool = False) -> str:
    val = args.get(key)
    if val is None:
        return ""
    if isinstance(val, bool):
        raise ValueError(f"参数 {key} 类型无效")
    if allow_int and isinstance(val, int):
        s = str(val)
    elif isinstance(val, str):
        s = val.strip()
    else:
        raise ValueError(f"参数 {key} 必须是字符串")
    if "\x00" in s:
        raise ValueError(f"参数 {key} 包含非法空字节")
    if forbid_leading_dash and s.startswith("-"):
        raise ValueError(f"参数 {key} 不能以 '-' 开头")
    return s


def _build_running_payload(pid: int, task_meta: dict, conv_id: str, log_path: Path, reason: str) -> dict:
    found_cid = conv_id or str(task_meta.get("conv_id") or "")
    result_path = str(task_meta.get("result_path") or "")
    return {
        "status": "running",
        "pid": pid,
        "task_id": str(task_meta.get("task_id") or ""),
        "conv_id": found_cid,
        "result_path": result_path,
        "log_path": str(log_path),
        "message": reason,
    }


def _run_dispatch(
    project_dir: str,
    brief_text: str,
    timeout: float,
    conv_id: str = "",
    background: bool = False,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    model: str = "",
) -> dict:
    briefs_dir = STATE_DIR / "mcp-briefs"
    logs_dir = STATE_DIR / "mcp-logs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_files(briefs_dir)
    _cleanup_old_files(logs_dir)

    stamp = _next_stamp()
    brief_path = briefs_dir / f"brief-{stamp}.md"
    brief_path.write_text(brief_text, encoding="utf-8")
    out_path = logs_dir / f"out-{stamp}.log"
    log_path = logs_dir / f"run-{stamp}.log"

    cmd = [sys.executable, "-I", "-X", "utf8", str(CLI_BIN), "--dir", project_dir, "--brief", str(brief_path), "--timeout", str(timeout)]
    if conv_id:
        cmd.extend(["--conv-id", conv_id])
    if (model or "").strip():
        cmd.extend(["--model", model.strip()])

    out_file = out_path.open("w", encoding="utf-8")
    log_file = log_path.open("w", encoding="utf-8")
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=out_file,
                stderr=log_file,
                text=True,
                env=os.environ.copy(),
                close_fds=True,
                **_spawn_kwargs(),
            )
        except OSError as exc:
            for tmp_p in (brief_path, out_path, log_path):
                try:
                    tmp_p.unlink(missing_ok=True)
                except OSError:
                    pass
            return {"isError": True, "content": [{"type": "text", "text": f"启动 {CLI_BIN} 失败: {exc}"}]}
    finally:
        out_file.close()
        log_file.close()

    effective_wait = BACKGROUND_PROBE_SECONDS if background else min(max(0.1, float(wait_seconds)), MAX_SYNC_WAIT_SECONDS)
    deadline = time.monotonic() + effective_wait
    rc: int | None = None
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))

    task_meta = _find_task_by_pid(proc.pid)
    if rc is None:
        if not task_meta:
            probe_end = time.monotonic() + 0.5
            while time.monotonic() < probe_end:
                rc = proc.poll()
                if rc is not None:
                    break
                task_meta = _find_task_by_pid(proc.pid)
                if task_meta:
                    break
                time.sleep(0.05)
        else:
            rc = proc.poll()

    if rc is None:
        threading.Thread(target=_reap_detached_proc, args=(proc, out_path, brief_path), daemon=True).start()
        reason = (
            "任务已转入后台执行，请勿重派；稍后调用 status(task_id=...) 或读取 result_path 验收。"
            if background
            else f"已等待 {effective_wait:.0f}s 任务仍在后台运行（已避免触发 3 分钟 MCP 超时），请勿重派；稍后调用 status(task_id=...) 查看进度。"
        )
        payload = _build_running_payload(proc.pid, task_meta, conv_id, log_path, reason)
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    stdout_text = _read_text_safe(str(out_path)).strip()
    stderr_text = _read_text_safe(str(log_path)).strip()
    try:
        brief_path.unlink(missing_ok=True)
        out_path.unlink(missing_ok=True)
    except OSError:
        pass

    if rc != 0:
        err = stderr_text or stdout_text or f"exit {rc}"
        return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {rc}): {err}"}]}

    result_path = ""
    if stdout_text:
        cand = stdout_text.splitlines()[-1].strip()
        if cand and (Path(cand).is_file() or not task_meta.get("result_path")):
            result_path = cand
    if not result_path:
        result_path = str(task_meta.get("result_path") or "")

    result_text = _read_text_safe(result_path)
    found_cid = conv_id or str(task_meta.get("conv_id") or "") or _find_conv_id_for_result(result_path)
    payload = {
        "status": "done",
        "task_id": str(task_meta.get("task_id") or ""),
        "result_path": result_path,
        "conv_id": found_cid,
        "result": result_text,
    }
    if task_meta.get("model"):
        payload["model"] = str(task_meta["model"])
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def _is_within_dir(path: Path, root: Path) -> bool:
    try:
        return path.resolve().parent == root
    except OSError:
        return False


def _find_task_by_id(tid: str) -> dict:
    tasks_dir = STATE_DIR / "tasks"
    if not tasks_dir.is_dir() or not tid:
        return {}
    if "/" in tid or "\\" in tid or "\x00" in tid or ".." in tid or tid.startswith("."):
        return {}
    try:
        tasks_root = tasks_dir.resolve()
    except OSError:
        return {}
    # 扫描 tasks 目录并校验目录边界（防符号链接逃逸）；不按 mtime 猜测旧版重复 task_id 对应哪个项目。整数 PID 仍兼容旧调用。
    records: list[dict] = []
    for path in tasks_dir.glob("*.json"):
        if not _is_within_dir(path, tasks_root):
            continue
        data = _read_json_safe(path)
        if data:
            records.append(data)
    matches = [d for d in records if str(d.get("task_id") or "") == tid]
    if not matches and tid.isdecimal():
        matches = [d for d in records if str(d.get("pid") or "") == tid]
    if len(matches) > 1:
        raise ValueError(
            f"任务标识 {tid} 存在多个记录，无法安全选取；请核对 PID/目录："
            + ", ".join(f"PID={d.get('pid')} dir={d.get('dir')}" for d in matches)
        )
    return matches[0] if matches else {}


def _run_status(show_all: bool = False, task_id: str = "") -> dict:
    tid = (task_id or "").strip()
    if tid:
        try:
            meta = _find_task_by_id(tid)
        except ValueError as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        if not meta:
            return {"isError": True, "content": [{"type": "text", "text": f"未找到任务记录：{tid}"}]}
        status_val = str(meta.get("status") or meta.get("app_state") or "unknown")
        error_val = str(meta.get("error") or "")
        pid_raw = meta.get("pid")
        try:
            pid_int = int(pid_raw) if pid_raw is not None else 0
        except (TypeError, ValueError):
            pid_int = 0
        if status_val in ("queued", "dispatching", "running") and pid_int > 0 and not _pid_alive(pid_int):
            # 进程可能刚好写完终态后退出：复读一次，避免把刚完成的任务误报为 exited
            try:
                refreshed = _find_task_by_id(tid)
            except ValueError as exc:
                return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            if refreshed:
                meta = refreshed
                status_val = str(meta.get("status") or meta.get("app_state") or "unknown")
                error_val = str(meta.get("error") or "")
            if status_val in ("queued", "dispatching", "running"):
                status_val = "exited"
                error_val = error_val or "轮询进程已异常退出"
        result_path = str(meta.get("result_path") or "")
        payload = {
            "task_id": str(meta.get("task_id") or tid),
            "status": status_val,
            "conv_id": meta.get("conv_id") or "",
            "dir": meta.get("dir") or "",
            "pid": meta.get("pid"),
            "elapsed_sec": meta.get("elapsed_sec"),
            "error": error_val,
            "exit_code": meta.get("exit_code"),
            "result_path": result_path,
            "result": _read_text_safe(result_path),
        }
        if meta.get("model"):
            payload["model"] = str(meta["model"])
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}

    cmd = [sys.executable, "-I", "-X", "utf8", str(CLI_BIN), "status"] + (["--all"] if show_all else [])
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=os.environ.copy(),
            close_fds=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {"isError": True, "content": [{"type": "text", "text": "执行 status 超时 (>30s)"}]}
    except OSError as exc:
        return {"isError": True, "content": [{"type": "text", "text": f"启动 {CLI_BIN} status 失败: {exc}"}]}
    text = (proc.stdout or proc.stderr or "").strip()
    return {
        "isError": proc.returncode != 0,
        "content": [{"type": "text", "text": text or f"exit {proc.returncode}"}],
    }


def _valid_rpc_id(raw_id) -> bool:
    return isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)


def handle_request(req: dict) -> dict | None:
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: request must be a JSON object"}}

    method = req.get("method")
    has_id = "id" in req
    req_id = req.get("id")
    raw_params = req.get("params")

    if not isinstance(method, str) or not method.strip():
        safe_id = req_id if _valid_rpc_id(req_id) else None
        return {"jsonrpc": "2.0", "id": safe_id, "error": {"code": -32600, "message": "Invalid Request: method must be a non-empty string"}}

    if method == "notifications/initialized" or not has_id:
        return None
    if not _valid_rpc_id(req_id):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: id must be a string or integer"}}

    if raw_params is None:
        params = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: params must be an object"}}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        raw_args = params.get("arguments")
        if raw_args is None:
            args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: arguments must be an object"}}
        try:
            if name == "dispatch":
                res = _run_dispatch(
                    _require_str_arg(args, "dir", forbid_leading_dash=True),
                    _require_str_arg(args, "brief_text"),
                    _resolve_timeout_minutes(args),
                    background=_parse_bool_arg(args, "background", False),
                    wait_seconds=_resolve_wait_seconds(args),
                    model=_optional_str_arg(args, "model", forbid_leading_dash=True),
                )
            elif name == "followup":
                res = _run_dispatch(
                    _require_str_arg(args, "dir", forbid_leading_dash=True),
                    _require_str_arg(args, "text"),
                    _resolve_timeout_minutes(args),
                    conv_id=_require_str_arg(args, "conv_id", forbid_leading_dash=True).strip(),
                    background=_parse_bool_arg(args, "background", False),
                    wait_seconds=_resolve_wait_seconds(args),
                    model=_optional_str_arg(args, "model", forbid_leading_dash=True),
                )
            elif name == "status":
                res = _run_status(
                    _parse_bool_arg(args, "all", False),
                    task_id=_optional_str_arg(args, "task_id", allow_int=True),
                )
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        except (TypeError, ValueError) as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Invalid params: {exc}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _emit_json(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _dispatch_worker(req: dict) -> None:
    try:
        resp = handle_request(req)
    except Exception as exc:
        req_id = req.get("id")
        if req_id is None:
            return
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": f"Internal error: {exc}"}}
    if resp is not None:
        _emit_json(resp)


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    with concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-worker") as pool:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(req, dict):
                _emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: request must be a JSON object"}})
                continue
            method = req.get("method")
            if method == "tools/call":
                pool.submit(_dispatch_worker, req)
            else:
                _dispatch_worker(req)
    return 0


if __name__ == "__main__":
    sys.exit(main())

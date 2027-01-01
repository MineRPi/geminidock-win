"""gd_heal.py — 长任务自愈（Windows 版）：健康指标 / 慢卡判定 / Gemini.exe 自动重启 / 保持唤醒。

对齐 macOS 原版 GeminiDock 的自愈语义并适配 Windows：
  · 指标 `native_metrics.jsonl`：记录每次 probe（附着 + 首读）与 dispatch（发送）的耗时与超时；
  · 慢/卡判定：最近 5 次 probe 耗时中位数 > 15s，或连续 2 次 dispatch 超时（发送失败/MAYBE_SENT）；
  · 触发（派发/追问开始前、持有 dispatch.lock 时）：
      1) 命中慢/卡判定 → 输入框有未发送草稿先备份到 draft-backups/ → 重启 Gemini.exe → 重启后探活；
      2) 主动预防：Gemini.exe 连续运行 ≥ 20h（72000s）且无运行中任务、输入框无草稿 → 重启；
  · 冷却：两次自动重启间隔 ≥ 30 分钟（1800s），重启后的旧指标不再计入慢判定；
  · 用户手动关闭/Gemini.exe 崩溃：等待循环立即感知并中止（不强行拉起，见 gd_native 的窗口存活检查）；
  · 保持唤醒：长任务等待期间 SetThreadExecutionState(ES_SYSTEM_REQUIRED) 防止系统休眠。

环境变量（同时兼容原版名称）：
  GEMINI_APP_RUN_DISABLE_AUTO_RESTART=1      关闭自动重启
  GEMINI_APP_RUN_ENABLE_AUTO_RESTART=1       强制开启（测试/排查用）
  GEMINI_APP_RESTART_COOLDOWN_SECS           重启冷却秒数（默认 1800）
  GEMINI_APP_MAX_UPTIME_SECS                 运行时长阈值秒数（默认 72000）
  GEMINI_APP_SLOW_PROBE_MEDIAN_SEC           慢阈值秒数（默认 15）
  GEMINIDOCK_TASK_IDLE_STALL_SEC             任务模式停顿判定秒数（默认 120）
  GEMINIDOCK_NEEDS_ATTENTION_SEC             需要注意判定秒数（默认 300）
  GEMINIDOCK_NO_KEEP_AWAKE=1                 关闭等待期间的防休眠
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import datetime
import itertools
import json
import os
import statistics
import subprocess
import time
from pathlib import Path

MAX_METRICS_LINES = 200
KEEP_METRICS_LINES = 100
SLOW_PROBE_WINDOW = 5
SLOW_DISPATCH_TIMEOUT_STREAK = 2
APP_MAX_UPTIME_SEC = 72000.0
APP_RESTART_COOLDOWN_SEC = 1800.0
SLOW_PROBE_MEDIAN_SEC = 15.0
TASK_IDLE_STALL_SEC = 120.0
NEEDS_ATTENTION_FAIL_SEC = 300.0
MIN_THRESHOLD = 0.1


# --------------------------------------------------------------------------- #
# 路径与状态文件
# --------------------------------------------------------------------------- #


def _state_dir() -> Path:
    env = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
    if env and env.strip():
        return Path(env.strip())
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
    return Path.home() / ".local" / "share" / "geminidock-win"


def metrics_path() -> Path:
    return _state_dir() / "native_metrics.jsonl"


def health_path() -> Path:
    return _state_dir() / "app_health.json"


def alerts_path() -> Path:
    return _state_dir() / "alerts.jsonl"


def _env_float(names: tuple[str, ...], default: float, minimum: float = MIN_THRESHOLD) -> float:
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if raw:
            try:
                return max(minimum, float(raw))
            except ValueError:
                pass
    return default


def get_restart_cooldown_sec() -> float:
    return _env_float(("GEMINI_APP_RESTART_COOLDOWN_SECS", "GEMINIDOCK_RESTART_COOLDOWN_SECS"), APP_RESTART_COOLDOWN_SEC)


def get_app_max_uptime_sec() -> float:
    return _env_float(("GEMINI_APP_MAX_UPTIME_SECS", "GEMINIDOCK_APP_MAX_UPTIME_SECS"), APP_MAX_UPTIME_SEC)


def get_slow_probe_median_sec() -> float:
    return _env_float(("GEMINI_APP_SLOW_PROBE_MEDIAN_SEC", "GEMINIDOCK_SLOW_PROBE_MEDIAN_SEC"), SLOW_PROBE_MEDIAN_SEC)


def task_idle_stall_sec() -> float:
    return _env_float(("GEMINIDOCK_TASK_IDLE_STALL_SEC", "GEMINI_APP_TASK_IDLE_STALL_SEC"), TASK_IDLE_STALL_SEC)


def needs_attention_fail_sec() -> float:
    return _env_float(("GEMINI_APP_NEEDS_ATTENTION_FAIL_SECS", "GEMINIDOCK_NEEDS_ATTENTION_SEC"), NEEDS_ATTENTION_FAIL_SEC)


def is_auto_restart_enabled() -> bool:
    if os.name != "nt":
        return False
    if (os.environ.get("GEMINI_APP_RUN_DISABLE_AUTO_RESTART") or "").strip() == "1":
        return False
    if (os.environ.get("GEMINI_APP_RUN_ENABLE_AUTO_RESTART") or "").strip() == "1":
        return True
    if (os.environ.get("GEMINIDOCK_DISABLE_AUTO_RESTART") or "").strip() == "1":
        return False
    return True


def fmt_duration(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.0f}秒"
    if sec < 3600:
        return f"{sec / 60:.1f}分钟"
    return f"{sec / 3600:.1f}小时"


# --------------------------------------------------------------------------- #
# 指标 / 健康状态 / 告警
# --------------------------------------------------------------------------- #


_TMP_SEQ = itertools.count(1)


def _atomic_write_text(path: Path, text: str) -> None:
    """唯一临时文件 + os.replace 原子落盘；失败清理残留临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{next(_TMP_SEQ)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def record_metric(op: str, duration_sec: float, ok: bool = True, timeout: bool = False, code: int = 0) -> None:
    """追加一条 probe / dispatch 指标到滚动文件 native_metrics.jsonl。"""
    if op not in ("probe", "dispatch"):
        return
    try:
        p = metrics_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": round(time.time(), 4),
            "op": op,
            "duration_sec": round(max(0.0, float(duration_sec)), 4),
            "ok": bool(ok),
            "timeout": bool(timeout),
            "code": int(code),
        }
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        lines = p.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_METRICS_LINES:
            kept = "\n".join(lines[-KEEP_METRICS_LINES:]) + "\n"
            _atomic_write_text(p, kept)
    except OSError:
        pass


def load_metrics(since_ts: float = 0.0) -> list[dict]:
    p = metrics_path()
    if not p.exists():
        return []
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            if float(item.get("ts") or 0.0) <= since_ts:
                continue
            out.append(item)
    except OSError:
        return []
    return out


def load_health() -> dict:
    p = health_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_health(state: dict) -> None:
    try:
        _atomic_write_text(health_path(), json.dumps(state, ensure_ascii=False, indent=2))
    except OSError:
        pass


def record_alert(kind: str, text: str) -> None:
    """把自愈事件追加到 alerts.jsonl（本地排障用，无外部依赖）。"""
    try:
        p = alerts_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": round(time.time(), 4), "at": datetime.datetime.now().isoformat(timespec="seconds"), "kind": kind, "text": text}
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 慢/卡判定
# --------------------------------------------------------------------------- #


def evaluate_app_slow(metrics: list[dict] | None = None, *, since_ts: float | None = None) -> tuple[bool, str, dict]:
    """按最近指标判断 Gemini 应用是否变慢/卡死。

    判据：
      1) 最近 5 次 probe 耗时中位数 > 慢阈值（默认 15s）；
      2) 最近 2 次 dispatch 全部超时（发送未确认 / MAYBE_SENT）。
    """
    if metrics is None:
        if since_ts is None:
            since_ts = float(load_health().get("last_restart_ts") or 0.0)
        metrics = load_metrics(since_ts=since_ts)
    slow_thresh = get_slow_probe_median_sec()

    probe_samples = [float(m.get("duration_sec") or 0.0) for m in metrics if m.get("op") == "probe"]
    recent_probe = probe_samples[-SLOW_PROBE_WINDOW:]
    probe_median = statistics.median(recent_probe) if recent_probe else 0.0
    if len(recent_probe) >= SLOW_PROBE_WINDOW and probe_median > slow_thresh:
        return (
            True,
            f"最近 {len(recent_probe)} 次附着/首读中位数 {probe_median:.1f}s > {slow_thresh:.1f}s",
            {"reason_type": "probe_slow", "probe_median_sec": round(probe_median, 2), "sample_count": len(recent_probe)},
        )

    dispatch_samples = [m for m in metrics if m.get("op") == "dispatch"]
    recent_dispatch = dispatch_samples[-SLOW_DISPATCH_TIMEOUT_STREAK:]
    if len(recent_dispatch) >= SLOW_DISPATCH_TIMEOUT_STREAK and all(bool(m.get("timeout")) for m in recent_dispatch):
        return (
            True,
            f"连续 {len(recent_dispatch)} 次发送超时/未确认",
            {"reason_type": "dispatch_timeout_streak", "timeout_streak": len(recent_dispatch), "probe_median_sec": round(probe_median, 2), "sample_count": len(recent_probe)},
        )

    return False, "ok", {"probe_median_sec": round(probe_median, 2), "sample_count": len(recent_probe)}


# --------------------------------------------------------------------------- #
# 进程健康：运行时长 / 运行中任务 / 草稿检查
# --------------------------------------------------------------------------- #


def get_gemini_uptime_sec() -> float | None:
    """Gemini.exe 主窗口所属进程已连续运行的秒数（取不到返回 None）。"""
    if os.name != "nt":
        return None
    try:
        import gd_native as gn

        hwnd = gn.find_main_window()
        if not hwnd:
            return None
        pid = wt.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.GetProcessTimes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x1000, False, int(pid.value))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            created = wt.FILETIME()
            exited = wt.FILETIME()
            kernel = wt.FILETIME()
            user = wt.FILETIME()
            if not k32.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
                return None
            ft = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
            if ft <= 0:
                return None
            created_epoch = (ft - 116444736000000000) / 1e7
            return max(0.0, time.time() - created_epoch)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ctypes.get_last_error() == 5
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def has_running_tasks() -> bool:
    """是否存在其它仍在运行中的 geminidock 任务（用于判断能否做主动预防重启）。

    注意排除当前进程自身：派发流程在进入 _run_native 时已把本任务写成 queued/dispatching，
    且本任务此时尚未开始对话，不应算作「正在执行」。
    """
    tdir = _state_dir() / "tasks"
    if not tdir.is_dir():
        return False
    my_pid = os.getpid()
    for p in tdir.glob("*.json"):
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(st, dict):
            continue
        pid = int(st.get("pid") or 0)
        if pid == my_pid:
            continue
        if st.get("status") == "running" and _pid_alive(pid):
            return True
    return False


def inspect_composer_draft() -> tuple[bool, int, str]:
    """只读检查 Gemini 输入框是否有未发送草稿（不激活窗口、不碰剪贴板）。"""
    try:
        import gd_native as gn

        if not gn.find_main_window():
            return False, 0, ""
        g = gn.NativeGemini()
        g.connect(launch=False, timeout=10.0)
        val, blank = g._value()
        text = (val or "").strip()
        if not blank and text:
            return True, len(text), text
    except Exception:
        pass
    return False, 0, ""


# --------------------------------------------------------------------------- #
# 重启 Gemini.exe
# --------------------------------------------------------------------------- #


def _wait_no_main_window(sec: float) -> bool:
    import gd_native as gn

    dl = time.monotonic() + sec
    while time.monotonic() < dl:
        if not gn.find_main_window():
            return True
        time.sleep(0.5)
    return not gn.find_main_window()


def _taskkill_gemini() -> None:
    with contextlib.suppress(Exception):
        subprocess.run(
            ["taskkill", "/F", "/IM", "Gemini.exe", "/T"],
            capture_output=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def _minimize_window(hwnd: int) -> None:
    """把窗口还原为最小化（用 SetWindowPlacement，不激活、不切换动画）。"""
    if not hwnd:
        return
    try:
        import gd_native as gn

        wp = gn._WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(gn._WINDOWPLACEMENT)
        if gn._user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            wp.showCmd = 2  # SW_SHOWMINIMIZED
            gn._user32.SetWindowPlacement(hwnd, ctypes.byref(wp))
    except Exception:
        pass


def _show_bottom(hwnd: int) -> None:
    """贴底显示（不激活、不置顶）：新启动的窗口必须先渲染一次，UIA 树才建得起来。"""
    if not hwnd:
        return
    try:
        import gd_native as gn

        gn._user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        time.sleep(0.15)
        gn._user32.SetWindowPos(hwnd, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM, NOSIZE|NOMOVE|NOACTIVATE
    except Exception:
        pass


def restart_gemini_app(log=None, probe_timeout: float = 60.0) -> dict:
    """重启 Gemini 应用：WM_CLOSE → 等退出 → 兜底强杀 → 重新启动（尽量最小化不抢前台）→ 探活。

    返回 {"restarted": bool, "detail": str, "elapsed_sec": float, "probe_sec": float}。
    """
    try:
        import gd_native as gn
    except Exception as exc:  # pragma: no cover
        return {"restarted": False, "detail": f"导入 gd_native 失败：{exc}", "elapsed_sec": 0.0, "probe_sec": 0.0}
    say = log or (lambda *_: None)
    t0 = time.monotonic()
    try:
        prev_fg = int(gn._user32.GetForegroundWindow() or 0)
    except Exception:
        prev_fg = 0

    hwnd = gn.find_main_window()
    if hwnd:
        with contextlib.suppress(Exception):
            gn._user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if not _wait_no_main_window(15.0):
            with contextlib.suppress(Exception):
                pid = wt.DWORD(0)
                gn._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    k32.OpenProcess.restype = ctypes.c_void_p
                    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
                    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                    k32.CloseHandle.argtypes = [ctypes.c_void_p]
                    h = k32.OpenProcess(0x0001, False, int(pid.value))  # PROCESS_TERMINATE
                    if h:
                        k32.TerminateProcess(h, 1)
                        k32.CloseHandle(h)
            _wait_no_main_window(5.0)
    if gn._app_pids():
        _taskkill_gemini()
        _wait_no_main_window(5.0)

    exe = gn.app_exe()
    if not exe:
        return {"restarted": False, "detail": "未找到 Gemini.exe（未安装？）", "elapsed_sec": round(time.monotonic() - t0, 2), "probe_sec": 0.0}
    t_launch = time.monotonic()
    try:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": gn.launch_env(),  # 剥掉 agent/MCP 继承的 HTTP(S)_PROXY，否则冷启动可能空白加载不出来
        }
        if os.name == "nt":
            # 与 gd_native.connect 正常启动方式保持一致（不额外注入 STARTUPINFO，避免影响 Electron 子进程）
            kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([str(exe)], **kwargs)
    except Exception as exc:
        return {"restarted": False, "detail": f"启动 Gemini.exe 失败：{exc}", "elapsed_sec": round(time.monotonic() - t0, 2), "probe_sec": 0.0}

    deadline = time.monotonic() + max(15.0, probe_timeout)
    hwnd = 0
    while time.monotonic() < deadline:
        hwnd = gn.find_main_window() or 0
        if hwnd:
            break
        time.sleep(0.25)
    if not hwnd:
        return {"restarted": False, "detail": f"重启后等待主窗口超时（{probe_timeout:.0f}s）", "elapsed_sec": round(time.monotonic() - t0, 2), "probe_sec": 0.0}

    # 新启动的窗口先压回最小化静默加载（不弹在用户面前、不抢前台）；过宽限期后再由 connect 贴底显示促渲染
    gn.minimize_window(hwnd)
    with contextlib.suppress(Exception):
        if prev_fg and prev_fg != hwnd and int(gn._user32.GetForegroundWindow() or 0) == int(hwnd):
            from gd_native import restore_foreground

            restore_foreground(prev_fg)
    grace = float(getattr(gn, "LAUNCH_GRACE_SEC", 6.0))
    remain = grace - (time.monotonic() - t_launch)
    if remain > 0:
        time.sleep(remain)

    probe_t0 = time.monotonic()
    ready = False
    err = ""
    try:
        gem = gn.NativeGemini(log=say)
        gem.connect(launch=False, timeout=max(10.0, min(probe_timeout, deadline - time.monotonic())))
        st = gem.snapshot()
        ready = bool((st.get("title") or "").strip()) and int(st.get("doc_len") or 0) > 0
        if ready:
            # 应用重启后可能恢复上次会话里未发送的草稿（会话缓存）：备份到 draft-backups/ 后清空，避免后续派发被草稿保护拦截
            try:
                val, blank = gem._value()
                if not blank and (val or "").strip():
                    bak = ""
                    with contextlib.suppress(Exception):
                        bak = str(gn.backup_draft(val))
                    say(f"[自愈] 重启后应用恢复了未发送草稿（{len(val.strip())} 字），已备份到 {bak or '（备份失败）'} 并清空")
                    gem._clear_prompt_bg(timeout=10.0)
            except Exception:
                pass
    except Exception as exc:
        err = str(exc)
    probe_sec = time.monotonic() - probe_t0
    # 探活期间窗口可能又被应用自己显示出来/抢到前台：压回最小化，并把被抢的前台还给用户原窗口
    hwnd2 = gn.find_main_window() or hwnd
    _minimize_window(hwnd2)
    time.sleep(0.4)
    with contextlib.suppress(Exception):
        from gd_native import restore_foreground

        for _ in range(6):
            if prev_fg and prev_fg != hwnd2 and int(gn._user32.GetForegroundWindow() or 0) == int(hwnd2):
                if restore_foreground(prev_fg):
                    break
                hwnd2 = gn.find_main_window() or hwnd2
                _minimize_window(hwnd2)
            time.sleep(0.4)
    elapsed = time.monotonic() - t0
    if ready:
        detail = f"重启后探活 {probe_sec:.1f}s（总重启耗时 {elapsed:.1f}s）"
    else:
        detail = f"重启后未就绪：{err or '未知错误'}（耗时 {elapsed:.1f}s）"
    return {"restarted": ready, "detail": detail, "elapsed_sec": round(elapsed, 2), "probe_sec": round(probe_sec, 2)}


# --------------------------------------------------------------------------- #
# 自动重启入口
# --------------------------------------------------------------------------- #


def maybe_auto_restart(*, trigger: str = "dispatch", log=None) -> dict:
    """在派发/追问开始前调用（建议在持有派发锁时）：按健康度/运行时长决定是否自动重启。"""
    say = log or (lambda *_: None)
    res: dict = {"restarted": False}
    if os.name != "nt":
        res["skipped"] = "not-windows"
        return res
    if not is_auto_restart_enabled():
        res["skipped"] = "disabled"
        return res
    now = time.time()
    health = load_health()
    last_ts = float(health.get("last_restart_ts") or 0.0)
    cooldown = get_restart_cooldown_sec()
    if last_ts > 0.0 and (now - last_ts) < cooldown:
        res["skipped"] = "cooldown"
        res["remaining_sec"] = round(cooldown - (now - last_ts), 1)
        return res

    is_slow, reason, details = evaluate_app_slow(since_ts=last_ts)
    draft_backup = ""
    if is_slow:
        has_draft, dlen, dtext = inspect_composer_draft()
        if has_draft:
            try:
                import gd_native as gn

                draft_backup = str(gn.backup_draft(dtext))
            except Exception:
                draft_backup = ""
            say(f"[自愈] 检测到输入框未发送草稿（{dlen} 字），故障重启前已备份至 {draft_backup or '（备份失败）'}")
    else:
        uptime = get_gemini_uptime_sec()
        max_up = get_app_max_uptime_sec()
        if uptime is None or uptime < max_up:
            res["skipped"] = "healthy"
            return res
        if has_running_tasks():
            res["skipped"] = "busy_tasks"
            return res
        has_draft, dlen, _ = inspect_composer_draft()
        if has_draft:
            say(f"[自愈] 跳过主动预防重启：检测到 Gemini 输入框存在未发送草稿（{dlen} 字），待发送或清空后再重启。")
            res["skipped"] = "composer_draft"
            return res
        reason = f"主动预防：Gemini.exe 已连续运行 {fmt_duration(uptime)}（超过 {fmt_duration(max_up)}）且无运行中任务"

    say(f"[自愈] 触发 Gemini 应用自动重启（入口={trigger}）：{reason}")
    out = restart_gemini_app(log=say)
    now2 = time.time()
    health["last_restart_ts"] = round(now2, 4)
    health["last_restart_at"] = datetime.datetime.fromtimestamp(now2).isoformat(timespec="seconds")
    health["last_restart_reason"] = reason
    health["last_restart_ok"] = bool(out.get("restarted"))
    health["restart_count"] = int(health.get("restart_count") or 0) + 1
    save_health(health)
    record_alert("app_restart", f"Gemini 应用自动重启｜原因：{reason}｜结果：{out.get('detail')}")
    say(f"[自愈] {out.get('detail')}")
    res.update(
        {
            "restarted": bool(out.get("restarted")),
            "reason": reason,
            "detail": out.get("detail"),
            "elapsed_sec": out.get("elapsed_sec"),
            "draft_backup_path": draft_backup,
        }
    )
    return res


# --------------------------------------------------------------------------- #
# 保持唤醒（防止长任务等待期间系统自动休眠）
# --------------------------------------------------------------------------- #

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


@contextlib.contextmanager
def keep_awake(log=None):
    """等待长任务期间阻止系统休眠（SetThreadExecutionState）；退出时恢复默认电源行为。"""
    if os.name != "nt" or (os.environ.get("GEMINIDOCK_NO_KEEP_AWAKE") or "").strip() == "1":
        yield
        return
    k32 = ctypes.windll.kernel32
    set_state = None
    try:
        set_state = k32.SetThreadExecutionState
        set_state.argtypes = [ctypes.c_uint]
        set_state.restype = ctypes.c_uint
        set_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    except Exception:
        set_state = None
    try:
        yield
    finally:
        if set_state is not None:
            with contextlib.suppress(Exception):
                set_state(_ES_CONTINUOUS)

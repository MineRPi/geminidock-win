"""gd_native.py — 驱动官方 Windows 版 Gemini 桌面应用（Electron，Gemini.exe）的 UIA 后端。

原理：Windows UI Automation（UIA，对应 macOS 的 AXUIElement）。
  · 读取：Document 的 TextPattern 取整页文本；枚举 Button/Hyperlink 识别“发送 / 停止回答 / 发起新对话”。
  · 零弹窗纯后台（默认）：用 SW_SHOWNOACTIVATE 把最小化窗口“贴底显示”（z 序最底层，不激活、不抢前台、
    不动键鼠/剪贴板），让 Chromium 继续渲染并持续刷新 UIA 无障碍树；输入用 UIA ValuePattern.SetValue
    （异步，轮询回读校验），发送/按钮走 UIA Invoke / SelectionItem / Toggle，只有悬停才出现的按钮用
    PostMessage 投递鼠标消息。若某步把前台抢到了 Gemini 窗口，立即还给用户原窗口；结束恢复最小化。
  · 回退：设 GEMINIDOCK_NATIVE_FOREGROUND=1 强制旧行为；或后台通道没走通时回退到旧方案
    （窗口短暂前置 + SendInput 键入 + Enter 发送）。
  · 应用原因：Gemini.exe 启动时主动拒绝 remote-debugging-port / inspect / no-sandbox 等调试开关
    （见 app.asar src/main.js 的开关黑名单），所以 Electron 的 CDP 不可用，UIA 是唯一正路。

依赖：comtypes（纯 Python 包）。缺失时自动 pip install --target <状态目录>/pylibs，不污染全局环境。
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from gd_web import ConvLost, ConvNotFound, NeedsAttention, NotLoggedIn, PageNotReady, ReplyTimeout, SendFailed, TaskStalled, WebError

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:  # 仅 Windows 可用
    _user32 = None
    _k32 = None

ULONG_PTR = ctypes.c_size_t

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_A = 0x41
VK_DELETE = 0x2E
SW_RESTORE = 9
SW_MINIMIZE = 6
SW_SHOWNOACTIVATE = 4
HWND_BOTTOM = 1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
VK_ESCAPE = 0x1B


# --------------------------------------------------------------------------- #
# Win32 SendInput 封装
# --------------------------------------------------------------------------- #


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    return _INPUT(type=1, u=_INPUTUNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)))


def _send_inputs(inputs: list[_INPUT]) -> int:
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _tap(vk: int, scan: int = 0) -> None:
    _send_inputs([_key(vk, scan), _key(vk, scan, KEYEVENTF_KEYUP)])


def _ctrl_key(vk: int) -> None:
    _send_inputs([_key(VK_CONTROL), _key(vk), _key(vk, 0, KEYEVENTF_KEYUP), _key(VK_CONTROL, 0, KEYEVENTF_KEYUP)])


def _shift_enter() -> None:
    _send_inputs([_key(VK_SHIFT), _key(VK_RETURN, 0x1C), _key(VK_RETURN, 0x1C, KEYEVENTF_KEYUP), _key(VK_SHIFT, 0, KEYEVENTF_KEYUP)])


def _type_text(text: str, guard=None) -> bool:
    """逐字符 Unicode 注入。'\n' → Shift+Enter（不触发发送）；guard() 返回 False 时中止。"""
    batch: list[_INPUT] = []
    for ch in text:
        if ch == "\r":
            continue
        if guard is not None and not guard():
            return False
        if ch == "\n":
            if batch:
                _send_inputs(batch)
                batch = []
            _shift_enter()
            continue
        if ch == "\t":
            ch = " "
        code = ord(ch)
        if code == 0:
            continue
        batch.append(_key(0, code, KEYEVENTF_UNICODE))
        batch.append(_key(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        if len(batch) >= 96:
            _send_inputs(batch)
            batch = []
    if batch:
        _send_inputs(batch)
    return True


# --------------------------------------------------------------------------- #
# 零弹窗纯后台的 Win32 辅助（窗口位置 / 前台归属 / 坐标转换）
# --------------------------------------------------------------------------- #


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", wt.UINT),
        ("flags", wt.UINT),
        ("showCmd", wt.UINT),
        ("ptMinPosition", wt.POINT),
        ("ptMaxPosition", wt.POINT),
        ("rcNormalPosition", wt.RECT),
    ]


def _setup_win32_prototypes() -> None:
    """为新增的 Win32 调用声明参数类型，避免 64 位下指针/坐标被截断。"""
    if os.name != "nt" or _user32 is None:
        return
    with contextlib.suppress(Exception):
        _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        _user32.SetWindowPos.restype = wt.BOOL
        _user32.GetWindowPlacement.argtypes = [wt.HWND, ctypes.POINTER(_WINDOWPLACEMENT)]
        _user32.GetWindowPlacement.restype = wt.BOOL
        _user32.SetWindowPlacement.argtypes = [wt.HWND, ctypes.POINTER(_WINDOWPLACEMENT)]
        _user32.SetWindowPlacement.restype = wt.BOOL
        _user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
        _user32.ScreenToClient.restype = wt.BOOL
        _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        _user32.PostMessageW.restype = wt.BOOL


_setup_win32_prototypes()


def current_foreground() -> int:
    """当前前台窗口句柄（0=无）。"""
    try:
        return int(_user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def restore_foreground(target: int) -> bool:
    """把前台窗口还原为 target（AttachThreadInput + SetForegroundWindow）。成功返回 True。"""
    if os.name != "nt" or not target:
        return False
    try:
        if current_foreground() == int(target):
            return True
        cur = current_foreground()
        ct = ctypes.windll.kernel32.GetCurrentThreadId()
        attached: list[int] = []
        for h in (cur, int(target)):
            if not h:
                continue
            tid = _user32.GetWindowThreadProcessId(h, None)
            if tid and tid != ct and tid not in attached:
                if _user32.AttachThreadInput(ct, tid, True):
                    attached.append(tid)
        try:
            _user32.BringWindowToTop(int(target))
            _user32.SetForegroundWindow(int(target))
        finally:
            for tid in attached:
                _user32.AttachThreadInput(ct, tid, False)
        time.sleep(0.12)
        return current_foreground() == int(target)
    except Exception:
        return False


def _prompt_matches(val: str, prompt: str) -> bool:
    """比较输入框回读文本与目标提示词（容忍首尾空白/换行归一化差异）。"""
    a = (val or "").replace("\r", "").strip()
    b = (prompt or "").replace("\r", "").strip()
    if a == b:
        return True
    if len(a) < 1 or len(b) < 1:
        return False
    if abs(len(a) - len(b)) <= max(4, int(len(b) * 0.02)) and a[:24] == b[:24] and a[-24:] == b[-24:]:
        return True
    return False


def desktop_locked() -> bool:
    """当前交互桌面是否处于锁屏（锁屏时无法前台输入/鼠标点击，渲染也可能被节流）。"""
    try:
        fg = _user32.GetForegroundWindow()
        if not fg:
            return False
        cls = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(fg, cls, 64)
        title = ctypes.create_unicode_buffer(128)
        _user32.GetWindowTextW(fg, title, 128)
        return cls.value == "Windows.UI.Core.CoreWindow" or ("锁屏" in title.value) or ("Lock Screen" in title.value)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# comtypes / UIA 加载（含缺失时自动安装到状态目录）
# --------------------------------------------------------------------------- #


def _state_dir() -> Path:
    raw = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
    if raw and raw.strip():
        return Path(raw.strip())
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
    return Path.home() / ".local" / "share" / "geminidock-win"


_UIA_CACHE: dict = {}


def _load_uia(log=None):
    """返回 (uia_object, UIA_module)。首次调用会加载（必要时安装）comtypes 并创建 IUIAutomation。"""
    if _UIA_CACHE.get("uia") is not None:
        return _UIA_CACHE["uia"], _UIA_CACHE["mod"]
    if os.name != "nt":
        raise PageNotReady("原生 Gemini 应用后端仅支持 Windows")
    import importlib

    def _try_import():
        import comtypes  # noqa: F401
        import comtypes.client  # noqa: F401

        return comtypes

    try:
        _try_import()
    except ImportError:
        libdir = _state_dir() / "pylibs"
        if libdir.is_dir() and str(libdir) not in sys.path:
            sys.path.insert(0, str(libdir))
            importlib.invalidate_caches()
        try:
            _try_import()
        except ImportError:
            if log:
                log("首次使用原生后端：安装依赖 comtypes 到状态目录 …")
            libdir.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--target", str(libdir), "comtypes"],
                capture_output=True,
                text=True,
                timeout=240,
            )
            if proc.returncode != 0:
                raise PageNotReady("原生后端需要 comtypes，自动安装失败：" + (proc.stderr or proc.stdout or "").strip()[-300:])
            if str(libdir) not in sys.path:
                sys.path.insert(0, str(libdir))
            # pip 刚写入目录，必须清掉 importlib 的目录缓存，否则仍报找不到模块
            importlib.invalidate_caches()
            try:
                _try_import()
            except ImportError as exc:
                raise PageNotReady(f"comtypes 已安装到 {libdir} 但仍无法导入：{exc}") from exc

    import comtypes
    import comtypes.client

    import comtypes
    import comtypes.client

    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as UIA  # type: ignore

    uia = comtypes.client.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=UIA.IUIAutomation)
    _UIA_CACHE["uia"] = uia
    _UIA_CACHE["mod"] = UIA
    return uia, UIA


# --------------------------------------------------------------------------- #
# 应用定位 / 启动 / 配置读取
# --------------------------------------------------------------------------- #


def app_root() -> Path | None:
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return None
    root = Path(base) / "Google" / "Gemini"
    return root if root.is_dir() else None


def app_exe() -> Path | None:
    root = app_root()
    if not root:
        return None
    cands = []
    for d in root.iterdir():
        if d.is_dir() and d.name.startswith("app-"):
            p = d / "Gemini.exe"
            if p.is_file():
                cands.append(p)
    if cands:
        return sorted(cands, key=lambda p: p.parent.name)[-1]
    return None


_PROXY_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")


def launch_env() -> dict[str, str]:
    """启动 Gemini.exe 用的环境变量：剥掉从 agent/MCP/终端继承的 HTTP(S)_PROXY 等代理变量。

    实测（2026-12-31）：在带 HTTP_PROXY/HTTPS_PROXY（如 WorkBuddy 的本地代理）的进程里启动 Gemini.exe，
    应用会继承这些变量导致访问 Google / 刷新 token 失败，冷启动窗口长时间空白（UIA 读不到输入框）；
    剥掉后应用按系统代理（v2rayN 等）正常加载（实测冷启动 5.4s 就绪 vs 之前 36s 或一直空白）。
    """
    env = os.environ.copy()
    for k in list(env):
        if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            env.pop(k, None)
    return env


def app_version() -> str:
    exe = app_exe()
    return exe.parent.name[len("app-"):] if exe else ""


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


if _k32 is not None:
    with contextlib.suppress(Exception):
        _k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        _k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        _k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        _k32.Process32FirstW.restype = wt.BOOL
        _k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        _k32.Process32NextW.restype = wt.BOOL
        _k32.CloseHandle.argtypes = [wt.HANDLE]
        _k32.CloseHandle.restype = wt.BOOL
        _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        _k32.OpenProcess.restype = wt.HANDLE
        _k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        _k32.QueryFullProcessImageNameW.restype = wt.BOOL
        _k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        _k32.TerminateProcess.restype = wt.BOOL


def _process_image_name(pid: int) -> str:
    """PID 对应的可执行文件名（小写，如 gemini.exe）；取不到返回空串。"""
    if os.name != "nt" or _k32 is None or not pid:
        return ""
    h = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wt.DWORD(len(buf))
        if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    except Exception:
        pass
    finally:
        with contextlib.suppress(Exception):
            _k32.CloseHandle(h)
    return ""


def _app_pids() -> set[int]:
    """列出 Gemini.exe 进程 PID。优先 Toolhelp 快照（毫秒级、不依赖本地化）；失败回退 tasklist。"""
    pids: set[int] = set()
    if os.name == "nt" and _k32 is not None:
        try:
            snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
            if snap and snap != ctypes.c_void_p(-1).value:
                try:
                    entry = _PROCESSENTRY32W()
                    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                    ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
                    while ok:
                        if (entry.szExeFile or "").lower() == "gemini.exe":
                            pids.add(int(entry.th32ProcessID))
                        ok = _k32.Process32NextW(snap, ctypes.byref(entry))
                finally:
                    with contextlib.suppress(Exception):
                        _k32.CloseHandle(snap)
                return pids
        except Exception:
            pass
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Gemini.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="mbcs" if os.name == "nt" else "utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        for line in out.splitlines():
            parts = [p.strip().strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].strip().isdigit():
                pids.add(int(parts[1]))
    except Exception:
        pass
    return pids


_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

# 主窗口最小正常尺寸：冷启动时 Electron 会先显示一个小尺寸启动画面（同 class/标题 "Gemini"，约 540x184），
# 必须按尺寸把它过滤掉，否则会附着到启动画面并在它关闭后干等输入框直到超时。
_MAIN_MIN_W = 420
_MAIN_MIN_H = 260
# 冷启动后先静默最小化加载这么久，再贴底显示促 UIA 刷新（太早显示反而会让页面长时间空白）
LAUNCH_GRACE_SEC = 6.0


def _window_normal_size(hwnd: int) -> tuple[int, int]:
    """窗口正常状态下的宽高（最小化窗口 GetWindowRect 只有 300 多像素，必须用 WindowPlacement 的正常位置）。"""
    try:
        wp = _WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
        if _user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            r = wp.rcNormalPosition
            w, h = int(r.right - r.left), int(r.bottom - r.top)
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    r = wt.RECT()
    try:
        if _user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return int(r.right - r.left), int(r.bottom - r.top)
    except Exception:
        pass
    return 0, 0


def minimize_window(hwnd: int) -> None:
    """把窗口压回最小化（SetWindowPlacement，不激活、不切换动画）。"""
    if not hwnd or _user32 is None:
        return
    try:
        wp = _WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
        if _user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            wp.showCmd = 2  # SW_SHOWMINIMIZED
            _user32.SetWindowPlacement(hwnd, ctypes.byref(wp))
    except Exception:
        pass


def find_main_window() -> int | None:
    """找到 Gemini 应用主窗口 HWND（Chrome_WidgetWin_1、标题 Gemini、属于 Gemini.exe、非启动画面）。

    不调用 tasklist（每次约 150-320ms），冷启动轮询时开销可忽略。
    """
    if _user32 is None:
        return None
    cands: list[tuple[int, int]] = []
    fallback_pids: set[int] | None = None

    def _cb(hwnd, _lp):
        nonlocal fallback_pids
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(hwnd, cls, 64)
            if cls.value != "Chrome_WidgetWin_1":
                return True
            title = ctypes.create_unicode_buffer(128)
            _user32.GetWindowTextW(hwnd, title, 128)
            if title.value != "Gemini":
                return True
            pid = wt.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            img = _process_image_name(int(pid.value))
            if img:
                if img != "gemini.exe":
                    return True
            else:
                if fallback_pids is None:
                    fallback_pids = _app_pids()
                if int(pid.value) not in fallback_pids:
                    return True
            w, h = _window_normal_size(hwnd)
            if w < _MAIN_MIN_W or h < _MAIN_MIN_H:
                return True  # 启动画面（splash）不算主窗口
            cands.append((w * h, int(hwnd)))
        except Exception:
            pass
        return True

    _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    if not cands:
        return None
    cands.sort(reverse=True)
    return cands[0][1]


def native_installed() -> bool:
    return app_exe() is not None


def native_available() -> bool:
    """auto 模式下是否优先走原生应用：已安装应用且 comtypes 可导入（或缺省包可装）。"""
    if not native_installed():
        return False
    if os.environ.get("GEMINIDOCK_NATIVE_DISABLE") == "1":
        return False
    return True


def connected_folders_info() -> dict:
    """读取应用自己的「已连接文件夹」注册表（只读）。accounts 含全部账号，active_alias 为当前账号。"""
    base = os.environ.get("LOCALAPPDATA") or ""
    p = Path(base) / "Gemini" / "connected_folders.json"
    out = {"accounts": [], "active_alias": user_alias()}
    if not p.is_file():
        return out
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return out
    for _hash, acc in (data.get("accounts") or {}).items():
        out["accounts"].append(
            {
                "alias": acc.get("userAlias", ""),
                "mounted": acc.get("mounted") or [],
                "chats": list((acc.get("byChat") or {}).keys()),
            }
        )
    return out


def account_alias() -> str:
    """读取 Gemini 应用 account_config 中的当前激活账号别名（清掉 protobuf 残留的控制字符）。"""
    base = os.environ.get("LOCALAPPDATA") or ""
    p = Path(base) / "Google" / "Gemini" / "Config" / "account_config"
    try:
        txt = p.read_text(encoding="utf-8", errors="replace").strip().strip('"')
        lines = [ln.strip() for ln in txt.replace("\\n", "\n").splitlines() if ln.strip()]
        if not lines:
            return ""
        raw = lines[-1]
        # account_config 末尾可能带不可见控制字节（如 user1\x10\x02），只保留可见标识字符
        cleaned = re.sub(r"[^A-Za-z0-9_.-]", "", raw)
        return cleaned
    except OSError:
        return ""


def user_alias() -> str:
    """当前账号：GEMINI_APP_RUN_USER_ALIAS / GEMINIDOCK_USER_ALIAS 显式覆盖优先，否则读 account_config。"""
    for name in ("GEMINI_APP_RUN_USER_ALIAS", "GEMINIDOCK_USER_ALIAS"):
        v = (os.environ.get(name) or "").strip()
        if v:
            return v
    return account_alias()


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _is_root_like(p: str) -> bool:
    """忽略磁盘根目录 / 用户主目录这类过宽挂载（对齐原版安全护栏）。"""
    n = _norm_path(p)
    drive, tail = os.path.splitdrive(n)
    stripped = n.rstrip("\\/")
    if not tail or not stripped or stripped == drive or stripped == drive + os.sep:
        return True
    try:
        home = _norm_path(os.path.expanduser("~"))
        if n == home:
            return True
    except Exception:
        pass
    return False


def connected_mounts() -> list[str]:
    """当前激活账号的已连接目录（严格按账号隔离；account_config 不可读且无覆盖时回退全部账号）。"""
    info = connected_folders_info()
    accounts = info.get("accounts") or []
    active = info.get("active_alias") or ""
    mounts: list[str] = []
    if active:
        matched = [a for a in accounts if (a.get("alias") or "").strip() == active]
        if matched:
            for a in matched:
                mounts.extend(str(m) for m in (a.get("mounted") or []) if m)
        # 显式/激活账号在注册表里没有记录：严格返回空，不串读其他账号
    else:
        for a in accounts:
            mounts.extend(str(m) for m in (a.get("mounted") or []) if m)
    seen: set[str] = set()
    uniq: list[str] = []
    for m in mounts:
        key = _norm_path(m)
        if key in seen or _is_root_like(m):
            continue
        seen.add(key)
        uniq.append(str(Path(m)))
    return uniq


def resolve_mount(project_dir: str) -> dict:
    """解析目录对应的已连接文件夹（最长前缀；精确匹配优先）。返回原版 resolve-mount 兼容的 JSON 结构。"""
    target = os.path.realpath(os.path.abspath(os.path.expanduser(str(project_dir))))
    mounts = connected_mounts()
    exact = ""
    parent = ""
    parent_len = -1
    pn = _norm_path(target)
    for m in mounts:
        mn = _norm_path(m)
        if pn == mn:
            exact = m
            break
        prefix = mn.rstrip("\\/") + os.sep
        if pn.startswith(prefix) and len(mn) > parent_len:
            parent = m
            parent_len = len(mn)
    if exact:
        mode, mount = "exact", exact
    elif parent:
        mode, mount = "parent", parent
    else:
        mode, mount = "unconnected", ""
    return {
        "ok": True,
        "target_dir": target,
        "folder_mode": mode,
        "mount_dir": str(Path(mount)) if mount else "",
        "active_user_alias": user_alias(),
        "connected_folders": mounts,
    }


def backup_draft(text: str) -> str:
    """把未发送草稿落盘备份到状态目录（尽量设 0600），返回备份文件路径。"""
    base = _state_dir() / "draft-backups"
    base.mkdir(parents=True, exist_ok=True)
    name = f"draft-backup-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.txt"
    path = base / name
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return str(path)


# --------------------------------------------------------------------------- #
# 回复文本提取
# --------------------------------------------------------------------------- #

_NOISE_MARKERS = [
    "\n\ufffc\n",
    "\n答得好\n",
    "\n答得不好\n",
    "\n重做\n",
    "\n复制\n",
    "\n显示更多选项",
    "\n上传和工具\n",
    "\n共享屏幕\n",
    "\n语音输入",
    "\n打开模式选择器",
    "\n问问 Gemini\n",
    "\n你想研究什么？\n",
    "\n需要我为你做些什么",
    "\n开启临时对话",
    "\nGemini 是一款 AI 工具",
]


def extract_last_answer(doc_text: str) -> str:
    """从整页 UIA 文本里截出最后一条「Gemini 说」之后的回答正文。"""
    marker = "\nGemini 说\n"
    i = doc_text.rfind(marker)
    if i >= 0:
        start = i + len(marker)
    else:
        i = doc_text.rfind("Gemini 说\n")
        if i < 0:
            return ""
        start = i + len("Gemini 说\n")
    rest = doc_text[start:]
    cut = len(rest)
    for mk in _NOISE_MARKERS:
        j = rest.find(mk)
        if 0 <= j < cut:
            cut = j
    ans = rest[:cut].strip()
    # 去掉嵌入对象占位符（引用角标/图片等）
    ans = ans.replace("\ufffc", "").strip()
    return _strip_code_toolbar_noise(ans)


_LANG_LABEL_RE = None


def _strip_code_toolbar_noise(ans: str) -> str:
    """去掉代码块工具栏在 UIA 文本里留下的行：'Python' / '下载代码' / '复制代码'。"""
    import re

    lines = ans.splitlines()
    out: list[str] = []
    for ln in lines:
        t = ln.strip()
        if t in ("下载代码", "复制代码", "展开代码", "收起代码", "折叠代码"):
            # 仅在「下载代码」前一行是语言标签（如 Python / JSON）时一并去掉，避免误删正文里的单词行
            if t == "下载代码" and out and re.fullmatch(r"[A-Za-z][A-Za-z0-9+#.\-]{0,19}", out[-1].strip()):
                out.pop()
            continue
        out.append(ln)
    return "\n".join(out).strip()


def _reply_after_marker(doc: str, marker: str) -> tuple[bool, str]:
    """在整页文本里取 marker（当前任务 ID）之后的最新回答。返回 (是否已有回答, 回答文本)。"""
    if marker:
        pos = doc.rfind(marker)
        if pos < 0:
            return False, ""
        doc = doc[pos:]
    if "\nGemini 说\n" not in doc and not doc.rstrip().endswith("Gemini 说"):
        return False, ""
    ans = extract_last_answer(doc)
    return bool(ans), ans



# --------------------------------------------------------------------------- #
# 模型（模式选择器）解析
# --------------------------------------------------------------------------- #

_MODEL_ALIASES = {
    "auto": "自动", "自动": "自动", "默认": "自动", "default": "自动",
    "helium": "Helium", "日常": "Helium", "日常帮助": "Helium",
    "neon": "Neon", "深入": "Neon", "更深": "Neon", "更深入的分析": "Neon",
    "carbon": "Carbon", "代码": "Carbon", "代码和复杂工作": "Carbon",
}


def normalize_model(name: str) -> str:
    raw = (name or "").strip()
    low = raw.lower()
    if low in _MODEL_ALIASES:
        return _MODEL_ALIASES[low]
    if raw in _MODEL_ALIASES:
        return _MODEL_ALIASES[raw]
    return raw


def _parse_model_from_radio(raw: str) -> str:
    """把单选名字（如 '已选中 日常帮助 Helium' / '自动 根据需求调整回答'）规整成模型名。"""
    s = (raw or "").replace("已选中", "").replace("已选择", "").strip()
    if not s:
        return ""
    if "自动" in s[:8] or s.lower().startswith("auto"):
        return "自动"
    m = re.search(r"[A-Za-z][A-Za-z0-9]+", s)
    if m:
        return m.group(0)
    return s.split()[-1] if s.split() else s


class NativeGemini:
    def __init__(self, log=None):
        self.log = log or (lambda *_: None)
        if os.name != "nt":
            raise PageNotReady("原生 Gemini 应用后端仅支持 Windows")
        self.uia = None
        self.UIA = None
        self.win = None
        self.hwnd: int = 0
        self.pid: int = 0
        self._bg_depth = 0
        self._bg_state: dict | None = None
        self._wait_state = None

    # ---------------------------- 连接 / 启动 ---------------------------- #

    def connect(self, launch: bool = True, timeout: float = 45.0) -> "NativeGemini":
        self.uia, self.UIA = _load_uia(log=self.log)
        hwnd = find_main_window()
        launched = False
        launch_fg = 0
        launch_t0 = time.monotonic()
        if not hwnd:
            if not launch:
                raise PageNotReady("Gemini 桌面应用未运行")
            exe = app_exe()
            if not exe:
                raise PageNotReady("未安装 Gemini Windows 桌面应用（未找到 %LOCALAPPDATA%\\Google\\Gemini\\app-*\\Gemini.exe）")
            self.log(f"启动 Gemini 应用：{exe}")
            launch_fg = current_foreground()
            kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True, "env": launch_env()}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            subprocess.Popen([str(exe)], **kwargs)
            launched = True
            deadline = time.monotonic() + max(15.0, timeout)
            while time.monotonic() < deadline:
                hwnd = find_main_window()
                if hwnd:
                    break
                time.sleep(0.25)
            if not hwnd:
                raise PageNotReady(f"等待 Gemini 应用窗口超时（{timeout:.0f}s）")
            self.log(f"已检测到 Gemini 主窗口（冷启动 {time.monotonic() - launch_t0:.1f}s），切后台加载…")
            # 冷启动的窗口不要停在用户面前：立刻压回最小化，并把被抢的前台还给用户原窗口
            minimize_window(hwnd)
            with contextlib.suppress(Exception):
                if current_foreground() == int(hwnd) and launch_fg:
                    restore_foreground(launch_fg)
        self.hwnd = int(hwnd)
        try:
            self.win = self.uia.ElementFromHandle(hwnd)
            self.pid = int(self.win.CurrentProcessId)
        except Exception as exc:
            raise PageNotReady(f"无法附着 Gemini 应用窗口：{exc}") from exc

        # 等待 Chromium 把网页无障碍树暴露给 UIA（首次附着/刚重启后可能要数秒到二十秒）。
        # 最小化状态下 Chromium 可能还没渲染出页面（UIA 树只有空壳「Gemini / 主菜单」）：
        # 此时临时贴底显示（不激活、不抢前台）促使它完成渲染，找到输入框后再还原最小化。
        # 冷启动经验：刚拉起就立刻贴底显示反而容易让页面长时间空白（实测 1s 内 nudge 会失败），
        # 先让应用最小化静默加载，过了宽限期（默认 6s）再贴底显示促刷新。
        deadline = time.monotonic() + (max(60.0, min(timeout, 120.0)) if launched else max(8.0, min(timeout, 30.0)))
        nudge_not_before = (launch_t0 + LAUNCH_GRACE_SEC) if launched else 0.0
        orig_wp = None
        nudged = False
        ready = False
        while time.monotonic() < deadline:
            try:
                if self._edit() is not None:
                    ready = True
                    break
                self._doc()
            except Exception:
                pass
            # 冷启动时主窗口句柄若被替换/重建则重新附着
            if launched and not _user32.IsWindow(self.hwnd):
                nh = find_main_window()
                if nh and int(nh) != self.hwnd:
                    self.hwnd = int(nh)
                    with contextlib.suppress(Exception):
                        self.win = self.uia.ElementFromHandle(self.hwnd)
                        self.pid = int(self.win.CurrentProcessId)
            if launched and launch_fg and current_foreground() == self.hwnd:
                with contextlib.suppress(Exception):
                    restore_foreground(launch_fg)
            if (not nudged) and self._is_iconic() and time.monotonic() >= nudge_not_before:
                orig_wp = self._get_placement()
                try:
                    self._show_bottom()
                except Exception:
                    pass
                nudged = True
                time.sleep(1.0)
                continue
            time.sleep(0.4)
        if nudged:
            try:
                if orig_wp is not None:
                    _user32.SetWindowPlacement(self.hwnd, ctypes.byref(orig_wp))
                else:
                    _user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            except Exception:
                pass
            with contextlib.suppress(Exception):
                if launch_fg and current_foreground() == self.hwnd:
                    restore_foreground(launch_fg)
        elif launched:
            minimize_window(self.hwnd)
            with contextlib.suppress(Exception):
                if launch_fg and current_foreground() == self.hwnd:
                    restore_foreground(launch_fg)
        if ready:
            if launched:
                # Electron 在页面加载完成后可能又把自己的窗口显示出来：等 1.2s 稳定，若仍可见就再压回最小化并还前台
                settle_end = time.monotonic() + 3.0
                iconic_since = 0.0
                while time.monotonic() < settle_end:
                    if not _user32.IsWindow(self.hwnd):
                        nh = find_main_window()
                        if nh:
                            self.hwnd = int(nh)
                            with contextlib.suppress(Exception):
                                self.win = self.uia.ElementFromHandle(self.hwnd)
                                self.pid = int(self.win.CurrentProcessId)
                    if self._is_iconic():
                        iconic_since = iconic_since or time.monotonic()
                        if time.monotonic() - iconic_since >= 1.2:
                            break
                    else:
                        iconic_since = 0.0
                        minimize_window(self.hwnd)
                    if launch_fg and current_foreground() == self.hwnd:
                        with contextlib.suppress(Exception):
                            restore_foreground(launch_fg)
                    time.sleep(0.3)
                minimize_window(self.hwnd)
                with contextlib.suppress(Exception):
                    if launch_fg and current_foreground() == self.hwnd:
                        restore_foreground(launch_fg)
                self.log(f"Gemini 应用界面就绪（冷启动总耗时 {time.monotonic() - launch_t0:.1f}s）")
            return self
        doc = self._doc_text()[1]
        if "登录" in doc or "Sign in" in doc:
            raise NotLoggedIn("Gemini 桌面应用未登录，请先打开应用登录 Google 账号")
        raise PageNotReady("Gemini 应用窗口已找到，但未等到输入框（应用可能仍在加载或停留在登录页）")

    # ---------------------------- 低层查询 ---------------------------- #

    def _find_all(self, type_id: int):
        arr = self.win.FindAll(self.UIA.TreeScope_Descendants, self.uia.CreatePropertyCondition(self.UIA.UIA_ControlTypePropertyId, type_id))
        return [arr.GetElement(i) for i in range(arr.Length)]

    def _edit(self):
        try:
            els = self._find_all(50004)  # Edit
            for e in els:
                cl = e.CurrentClassName or ""
                if "ql-editor" in cl or (e.CurrentName or "").startswith("为 Gemini 输入提示"):
                    return e
            return els[0] if els else None
        except Exception:
            return None

    def _buttons(self) -> list[tuple[str, object]]:
        out = []
        try:
            for e in self._find_all(50000):  # Button
                out.append(((e.CurrentName or "").strip(), e))
        except Exception:
            pass
        return out

    def _links(self) -> list[tuple[str, object]]:
        out = []
        try:
            for e in self._find_all(50005):  # Hyperlink
                out.append(((e.CurrentName or "").strip(), e))
        except Exception:
            pass
        return out

    def _doc(self):
        try:
            docs = self._find_all(50030)  # Document
            for d in docs:
                if (d.CurrentAutomationId or "") == "RootWebArea":
                    return d
        except Exception:
            pass
        return None

    def _doc_text(self) -> tuple[str, str]:
        d = self._doc()
        if d is None:
            return "", ""
        try:
            tp = d.GetCurrentPattern(10014).QueryInterface(self.UIA.IUIAutomationTextPattern)
            return (d.CurrentName or ""), (tp.DocumentRange.GetText(-1) or "")
        except Exception:
            return "", ""

    def _value(self) -> tuple[str, bool]:
        """返回 (输入框当前文本, 是否空)。读不到时返回 ("", False)。"""
        e = self._edit()
        if e is None:
            return "", False
        try:
            vp = e.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
            val = vp.CurrentValue or ""
            blank = "ql-blank" in (e.CurrentClassName or "")
            # 空输入框的 Value 是占位提示
            if val.strip() in ("问问 Gemini", "你想研究什么？", "描述任务", "接着提问", "输入提示"):
                blank = True
            return val, blank
        except Exception:
            return "", False

    def _is_iconic(self) -> bool:
        return bool(_user32.IsIconic(self.hwnd))

    def _app_alive(self) -> bool:
        """Gemini 主窗口是否仍存在（应用被关闭/崩溃时返回 False）。"""
        try:
            return find_main_window() is not None
        except Exception:
            return True

    def _detect_needs_attention(self) -> bool:
        """启发式检测：对话是否停在「需要注意」（等待人工确认的卡片/提示）状态。"""
        try:
            doc = self._doc_text()[1]
            if any(k in doc for k in ("需要注意", "要运行吗", "想要运行", "请求运行", "等待你确认", "等待你的确认")):
                return True
            att_buttons = {"允许", "始终允许", "允许一次", "拒绝", "批准", "确认运行", "同意", "继续运行", "Allow", "Always allow", "Deny"}
            for n, _e in self._buttons():
                if (n or "").strip() in att_buttons:
                    return True
        except Exception:
            pass
        return False

    # ---------------------------- 状态快照 ---------------------------- #

    def snapshot(self) -> dict:
        self._guard_fg()
        title, txt = self._doc_text()
        val, blank = self._value()
        btns = [n for n, _ in self._buttons()]
        stop = [n for n in btns if n.startswith(("停止", "Stop"))]
        send = [n for n in btns if n.startswith("发送") or n.lower().startswith("send")]
        return {
            "title": title,
            "doc_len": len(txt),
            "doc": txt,
            "blank": blank,
            "composer": val,
            "stop": bool(stop),
            "send_btn": bool(send),
            "has_reply": "\nGemini 说\n" in txt or txt.endswith("Gemini 说"),
        }

    def _invoke(self, element) -> bool:
        try:
            element.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            return True
        except Exception:
            return False

    def _find_new_chat_element(self):
        for name, e in self._links():
            if name == "发起新对话":
                return e
        for name, e in self._buttons():
            if name in ("发起新对话", "新对话", "开启新对话"):
                return e
        return None

    # ---------------------------- 会话操作 ---------------------------- #

    def wait_idle(self, timeout: float = 30.0) -> None:
        """若应用正在生成别的回答，最多等 timeout 秒。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.snapshot()["stop"]:
                return
            time.sleep(0.8)
        raise PageNotReady("Gemini 应用正在生成其他回答，请稍后再派发（未打断现有生成）")

    def new_chat(self, timeout: float = 30.0) -> None:
        with self._temporarily_visible():
            self.wait_idle(timeout=timeout)
            val, blank = self._value()
            if not blank and val.strip():
                backup = ""
                with contextlib.suppress(Exception):
                    backup = backup_draft(val)
                raise PageNotReady(
                    "Gemini 应用输入框里有未发送草稿，为保护草稿已中止（请先处理草稿再派发）"
                    + (f"；草稿已备份到 {backup}" if backup else "")
                )
            # 冷启动后应用通常已停在新对话零态：免去再点一次「发起新对话」（省时，也避免该操作抢前台）
            st0 = self.snapshot()
            if (not st0["stop"]) and st0["blank"] and st0["title"].strip() in ("Google Gemini", "Google Gemini - Google Gemini"):
                return
            el = self._find_new_chat_element()
            wait_el = time.monotonic() + 8.0
            while el is None and time.monotonic() < wait_el:
                time.sleep(0.3)
                el = self._find_new_chat_element()
            if el is None:
                raise PageNotReady("找不到「发起新对话」入口（应用界面可能已更新）")
            for attempt in range(3):
                if attempt == 0:
                    self._invoke(el)
                else:
                    # 重试时重新找控件（界面可能已刷新）
                    el2 = self._find_new_chat_element()
                    if el2 is not None:
                        self._invoke(el2)
                self._guard_fg()
                deadline = time.monotonic() + 12.0
                while time.monotonic() < deadline:
                    st = self.snapshot()
                    # 零态标题就是 "Google Gemini"；有对话的标题形如 "<标题> - Google Gemini"。
                    # 注意：窗口最小化时旧对话节点可能暂时留在 DOM 里（过渡未完成），所以不能靠 doc 是否残留回答来判断。
                    if (not st["stop"]) and st["blank"] and st["title"].strip() in ("Google Gemini", "Google Gemini - Google Gemini"):
                        time.sleep(0.3)
                        return
                    time.sleep(0.5)
            raise PageNotReady("切换到新对话超时（界面可能不再是经典 Angular 版）")


    def verify_fingerprint(self, fingerprint: str, timeout: float = 15.0) -> None:
        """校验应用当前展示的对话是否包含该指纹（用于 app-<task_id> 续聊）。
        持续找不到 → 抛 ConvLost（退出码 19：会话失联）；应用被关闭/崩溃 → 抛 PageNotReady。"""
        deadline = time.monotonic() + timeout
        missing_since = 0.0
        while time.monotonic() < deadline:
            if not self._app_alive():
                if not missing_since:
                    missing_since = time.monotonic()
                elif time.monotonic() - missing_since >= 1.5:
                    raise PageNotReady("Gemini 应用已关闭或崩溃（主窗口消失），无法续聊；请重新 dispatch 派发。")
            else:
                missing_since = 0.0
            title, txt = self._doc_text()
            pos = txt.rfind(fingerprint)
            if title.strip() != "Google Gemini" and pos >= 0:
                tail = txt[pos:]
                reply_pos = tail.rfind("\nGemini 说\n")
                if reply_pos >= 0 or tail.rstrip().endswith("Gemini 说"):
                    self.wait_idle(timeout=max(5.0, timeout))
                    return
            time.sleep(0.6)
        raise ConvLost(f"Gemini 应用当前对话里找不到标记「{fingerprint}」及其后的回答（可能已切到别的对话、会话被删除或停在未发言的新对话）；请重新 dispatch 派发。")


    # ---------------------------- 零弹窗纯后台（贴底显示 + 无焦点 UIA 输入） ---------------------------- #

    def _bg_enabled(self) -> bool:
        """是否启用零弹窗纯后台通道（默认开）；GEMINIDOCK_NATIVE_FOREGROUND=1 强制旧的前台方案。"""
        v = (os.environ.get("GEMINIDOCK_NATIVE_FOREGROUND") or "").strip().lower()
        return v not in ("1", "true", "yes", "on")

    def _get_placement(self):
        wp = _WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(_WINDOWPLACEMENT)
        try:
            if not _user32.GetWindowPlacement(self.hwnd, ctypes.byref(wp)):
                return None
        except Exception:
            return None
        return wp

    def _show_bottom(self) -> None:
        """显示窗口但不激活，并压到 z 序最底层（不遮挡用户当前工作；Chromium 才会继续渲染并刷新 UIA 树）。"""
        try:
            _user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            time.sleep(0.12)
            _user32.SetWindowPos(self.hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
        except Exception:
            pass

    def _bg_enter(self) -> None:
        """进入后台会话（引用计数；可嵌套）。首次进入时记录最小化/前台状态并把最小化窗口贴底显示。"""
        if self._bg_depth == 0:
            st = {
                "prev_fg": current_foreground(),
                "was_iconic": self._is_iconic(),
                "placement": self._get_placement(),
            }
            self._bg_state = st
            if st["was_iconic"]:
                self._show_bottom()
                time.sleep(0.4)
            with contextlib.suppress(Exception):
                atexit.register(self._emergency_restore)
        self._bg_depth += 1

    def _bg_exit(self) -> None:
        """退出后台会话：引用计数归零时恢复最小化，并把被我们抢到的前台还给用户原窗口。"""
        if self._bg_depth <= 0:
            return
        self._bg_depth -= 1
        if self._bg_depth > 0:
            return
        st = self._bg_state
        self._bg_state = None
        with contextlib.suppress(Exception):
            atexit.unregister(self._emergency_restore)
        if not st:
            return
        try:
            if st.get("was_iconic") and st.get("placement") is not None:
                _user32.SetWindowPlacement(self.hwnd, ctypes.byref(st["placement"]))
            prev = int(st.get("prev_fg") or 0)
            if prev and prev != self.hwnd and current_foreground() in (self.hwnd, 0):
                restore_foreground(prev)
        except Exception:
            pass

    def _emergency_restore(self) -> None:
        """进程退出时的兜底：若还处于后台会话则恢复最小化与前台。"""
        if self._bg_state is None:
            return
        self._bg_depth = 1
        self._bg_exit()

    def _guard_fg(self) -> None:
        """后台会话期间：若前台被我们的操作抢到了 Gemini 窗口，立即还给用户原前台窗口。"""
        st = self._bg_state
        if not st:
            return
        prev = int(st.get("prev_fg") or 0)
        if not prev or prev == self.hwnd:
            return
        try:
            if current_foreground() == self.hwnd:
                restore_foreground(prev)
        except Exception:
            pass

    def _bg_click_screen(self, sx: int, sy: int) -> bool:
        """后台点击屏幕坐标：向 Gemini 窗口 PostMessage 投递鼠标消息（不移动真实光标、不激活窗口、不依赖前台）。"""
        try:
            pt = wt.POINT(int(sx), int(sy))
            if not _user32.ScreenToClient(self.hwnd, ctypes.byref(pt)):
                return False
            lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
            _user32.PostMessageW(self.hwnd, WM_MOUSEMOVE, 0, lp)
            time.sleep(0.12)
            _user32.PostMessageW(self.hwnd, WM_LBUTTONDOWN, 1, lp)
            time.sleep(0.07)
            _user32.PostMessageW(self.hwnd, WM_LBUTTONUP, 0, lp)
            self._guard_fg()
            return True
        except Exception:
            return False

    def _bg_click_element(self, element) -> bool:
        """后台点击元素中心（用元素屏幕矩形换算，不碰真实鼠标）。"""
        try:
            r = element.CurrentBoundingRectangle
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if cx <= 0 and cy <= 0:
                return False
            return self._bg_click_screen(cx, cy)
        except Exception:
            return False

    def _bg_press(self, vk: int) -> None:
        """后台按键（PostMessage WM_KEYDOWN/UP；不抢前台）。"""
        with contextlib.suppress(Exception):
            _user32.PostMessageW(self.hwnd, WM_KEYDOWN, vk, 0)
            time.sleep(0.03)
            _user32.PostMessageW(self.hwnd, WM_KEYUP, vk, 0)

    def _find_send_button(self):
        for n, e in self._buttons():
            if n.startswith("发送") or n.lower().startswith("send"):
                return n, e
        return None, None

    def _set_prompt_value_bg(self, prompt: str, timeout: float | None = None) -> bool:
        """用 UIA ValuePattern.SetValue 写入提示词（无焦点、后台）。Chromium 的 SetValue 是异步的：
        轮询回读输入框，直到与提示词一致且「发送」按钮出现；一直不生效时补发一次 SetValue 重试。"""
        if timeout is None:
            timeout = min(120.0, 12.0 + len(prompt) / 60.0)
        deadline = time.monotonic() + timeout
        for attempt in range(2):
            edit = self._edit()
            if edit is None:
                time.sleep(0.3)
                continue
            try:
                vp = edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
                vp.SetValue(prompt)
            except Exception:
                if attempt == 1:
                    return False
                time.sleep(0.3)
                continue
            self._guard_fg()
            matched_at = 0.0
            # 第一轮至少给 8 秒（或总超时的一半），到点仍未生效则重新取输入框补发一次 SetValue
            attempt_end = min(deadline, time.monotonic() + (max(8.0, timeout / 2.0) if attempt == 0 else timeout))
            while time.monotonic() < attempt_end:
                time.sleep(0.25)
                val, blank = self._value()
                if not blank and _prompt_matches(val, prompt):
                    matched_at = matched_at or time.monotonic()
                    _n, btn = self._find_send_button()
                    if btn is not None:
                        return True
                    if time.monotonic() - matched_at > 6.0:
                        return False
                elif matched_at and time.monotonic() - matched_at > 6.0:
                    return False
            if matched_at:
                return False  # 文本已写入但发送按钮迟迟不出现，重发 SetValue 也无益
        return False

    def _clear_prompt_bg(self, timeout: float = 10.0) -> bool:
        """后台清空输入框（SetValue("")），回读为空才算成功；异步延迟时补发一次。"""
        deadline = time.monotonic() + timeout
        attempt_end = min(deadline, time.monotonic() + max(3.0, timeout / 2.0))
        edit = self._edit()
        if edit is not None:
            with contextlib.suppress(Exception):
                vp = edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
                vp.SetValue("")
        while time.monotonic() < deadline:
            time.sleep(0.25)
            _val, blank = self._value()
            if blank:
                return True
            if time.monotonic() >= attempt_end:
                # 补发一次（重新取输入框，防止元素已重建）
                edit2 = self._edit()
                if edit2 is not None:
                    with contextlib.suppress(Exception):
                        vp2 = edit2.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
                        vp2.SetValue("")
                attempt_end = deadline + 1.0
        return False

    # ---------------------------- 输入与发送 ---------------------------- #

    def _focus_window(self) -> bool:
        """把应用窗口提到前台（必要时从最小化恢复）。成功返回 True。

        Windows 前台锁会拦截普通进程的 SetForegroundWindow：依次尝试 AttachThreadInput、
        轻敲 ALT（并向目标窗口轻敲一次以取得前台资格）、SwitchToThisWindow，多轮确认。
        """
        try:
            # 必须先恢复最小化窗口：窗口最小化时 GetForegroundWindow() 仍可能返回它的句柄，
            # 若先判“已在前台”就会跳过恢复，导致键入的字符全送到最小化窗口而丢失。
            if _user32.IsIconic(self.hwnd):
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(0.3)
            if _user32.GetForegroundWindow() == self.hwnd and not _user32.IsIconic(self.hwnd):
                return True
            cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
            for _attempt in range(3):
                fg = _user32.GetForegroundWindow()
                fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
                if fg_tid:
                    _user32.AttachThreadInput(cur_tid, fg_tid, True)
                _user32.BringWindowToTop(self.hwnd)
                _user32.SetForegroundWindow(self.hwnd)
                if fg_tid:
                    _user32.AttachThreadInput(cur_tid, fg_tid, False)
                time.sleep(0.12)
                if _user32.GetForegroundWindow() == self.hwnd:
                    time.sleep(0.1)
                    return True
                # 解除前台锁：本进程发一次 ALT 轻敲即取得前台资格
                _send_inputs([_key(VK_MENU), _key(VK_MENU, 0, KEYEVENTF_KEYUP)])
                time.sleep(0.08)
                _user32.SetForegroundWindow(self.hwnd)
                time.sleep(0.15)
                if _user32.GetForegroundWindow() == self.hwnd:
                    return True
                with contextlib.suppress(Exception):
                    _user32.SwitchToThisWindow(self.hwnd, True)
                time.sleep(0.2)
                if _user32.GetForegroundWindow() == self.hwnd:
                    return True
            return _user32.GetForegroundWindow() == self.hwnd
        except Exception:
            return False

    def _restore_focus(self, prev_fg: int, was_iconic: bool) -> None:
        try:
            if was_iconic:
                _user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            elif self._bg_state and self._bg_state.get("was_iconic") and not self._is_iconic():
                # 后台会话仍进行中：前台回退方案结束后把窗口重新贴回底层，避免停在其他窗口之上
                self._show_bottom()
            if prev_fg and prev_fg != self.hwnd and current_foreground() != int(prev_fg):
                if not restore_foreground(int(prev_fg)):
                    _user32.SetForegroundWindow(prev_fg)
        except Exception:
            pass

    def _tuck_if_needed(self) -> None:
        """后台会话期间若窗口被前台回退方案显露到最前，重新贴回 z 序底层（不激活）。"""
        st = self._bg_state
        if st and st.get("was_iconic") and not self._is_iconic():
            self._show_bottom()

    def _foreground_is_self(self) -> bool:
        """前台窗口是否真是本应用（且未最小化）。"""
        try:
            return _user32.GetForegroundWindow() == self.hwnd and not _user32.IsIconic(self.hwnd)
        except Exception:
            return False

    @contextlib.contextmanager
    def _temporarily_visible(self, settle: float = 0.6):
        """让窗口保持“可渲染但用户无感”的状态（代码里历史叫 temporarily_visible）。

        默认（零弹窗纯后台）：若窗口当前最小化，用 SW_SHOWNOACTIVATE 贴到 z 序最底层显示——不激活、不抢前台，
        但 Chromium 会正常渲染并刷新 UIA 无障碍树；退出时还原最小化，并把被抢的前台还给用户。
        设 GEMINIDOCK_NATIVE_FOREGROUND=1 则沿用旧行为：SW_RESTORE 显示窗口（可能抢前台）。
        """
        if self._bg_enabled():
            self._bg_enter()
            try:
                yield
            finally:
                self._bg_exit()
            return
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        try:
            if was_iconic:
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(settle)
            yield
        finally:
            self._restore_focus(prev_fg, was_iconic)

    def _type_prompt(self, prompt: str) -> bool:
        """清空输入框并键入提示词，校验“发送”按钮出现。"""
        edit = self._edit()
        if edit is None:
            return False
        try:
            edit.SetFocus()
        except Exception:
            pass
        time.sleep(0.15)
        _ctrl_key(VK_A)
        _tap(VK_DELETE)
        time.sleep(0.1)
        ok = _type_text(prompt, guard=lambda: self._foreground_is_self() or (time.sleep(0.05) or False))
        if not ok:
            return False
        # 校验：发送按钮出现 + 输入框非空（UIA 回读有延迟，轮询等待）
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            st = self.snapshot()
            if st["send_btn"] and not st["blank"]:
                return True
            time.sleep(0.3)
        return self.snapshot()["send_btn"]

    def _submit_bg(self, prompt: str, say) -> bool:
        """纯后台发送：UIA ValuePattern.SetValue 写入 → Invoke「发送」按钮 → 轮询对话文本变长确认送达。

        返回 True=已确认送达；返回 False=后台通道没走通（未按发送，调用方可回退前台方案）；
        如果已经按了发送却等不到对话变长，抛 SendFailed(MAYBE_SENT)。
        """
        say(f"后台键入提示词（{len(prompt)} 字符，无焦点）…")
        if not self._set_prompt_value_bg(prompt):
            if not self._clear_prompt_bg(timeout=12.0):
                raise SendFailed("后台写入未生效且无法确认输入框已清空（未发送；请先检查 Gemini 应用输入框状态后重新派发）")
            say("后台写入未生效，改用旧通道…")
            return False
        self._guard_fg()
        pre = self.snapshot()
        pre_len = pre["doc_len"]
        _nm, btn = self._find_send_button()
        if btn is None:
            self._clear_prompt_bg(timeout=6.0)
            say("找不到「发送」按钮，改用旧通道…")
            return False

        def _fire(attempt_no: int) -> None:
            """点击/Invoke 发送按钮；偶数次用 Invoke，奇数次用 PostMessage 后台点击（互补重试）。"""
            nonlocal btn
            _n2, b2 = self._find_send_button()
            if b2 is not None:
                btn = b2
            if btn is None:
                return
            if attempt_no % 2 == 1:
                try:
                    btn.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                except Exception:
                    self._bg_click_element(btn)
            else:
                if not self._bg_click_element(btn):
                    try:
                        btn.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                    except Exception:
                        pass
            self._guard_fg()

        say("已点击发送（后台），确认消息进入对话…")
        _fire(1)
        last_retry = time.monotonic()
        # 应用处理发送有延迟（实测可达数秒），给足 30 秒再判定是否发出；
        # 若轮询发现输入框里仍是原草稿（且「发送」按钮还在），说明刚才的 Invoke/点击没生效——草稿还在可安全重试，不会重复发送。
        deadline = time.monotonic() + 30.0
        attempts = 1
        cur = pre
        while time.monotonic() < deadline:
            cur = self.snapshot()
            if cur["doc_len"] != pre_len:
                return True
            still_draft = (not cur.get("blank")) and _prompt_matches(cur.get("composer") or "", prompt)
            if still_draft and attempts < 3 and (time.monotonic() - last_retry) >= 2.5:
                attempts += 1
                last_retry = time.monotonic()
                say(f"发送尚未生效（输入框仍是草稿），后台重试第 {attempts - 1} 次…")
                _fire(attempts)
            time.sleep(0.4)
        if (not cur.get("blank")) and _prompt_matches(cur.get("composer") or "", prompt):
            raise SendFailed(
                "后台发送未生效：已重试 3 次，输入框里仍是草稿（未发送、无重复发送风险）；请检查 Gemini 应用界面状态后重新派发。"
            )
        raise SendFailed("已点击发送按钮但未确认消息进入对话（MAYBE_SENT：可能已发送成功，请先检查应用当前对话再决定是否重派）")

    def _submit(self, prompt: str, say, *, keep_visible: bool = False) -> None:
        """发送包装：调用 _submit_dispatch 并把本次 dispatch 的耗时/是否超时记入自愈指标。"""
        t0 = time.monotonic()
        ok_flag = False
        timeout_flag = False
        try:
            self._submit_dispatch(prompt, say, keep_visible=keep_visible)
            ok_flag = True
        except SendFailed:
            timeout_flag = True
            raise
        finally:
            with contextlib.suppress(Exception):
                import gd_heal

                gd_heal.record_metric("dispatch", time.monotonic() - t0, ok=ok_flag, timeout=timeout_flag)

    def _submit_dispatch(self, prompt: str, say, *, keep_visible: bool = False) -> None:
        """把提示词送进 Gemini 并发送。

        默认走零弹窗纯后台通道（UIA ValuePattern.SetValue 写入 + Invoke「发送」按钮，不抢前台、不动键鼠/剪贴板）；
        后台通道没走通时回退旧方案（窗口短暂前置 + SendInput 键入 + Enter）。
        keep_visible=True 时不立即恢复最小化/前台，留给调用方在等待结束后调用 _finish_wait()：
        Chromium 窗口一旦最小化会冻结 UIA 无障碍树刷新，轮询读到的文档文本会停在发送瞬间。
        """
        st = self.snapshot()
        if st["stop"]:
            raise PageNotReady("Gemini 应用正在生成其他回答，请稍后再派发")
        if not st["blank"] and st["composer"].strip():
            backup = ""
            with contextlib.suppress(Exception):
                backup = backup_draft(st["composer"])
            raise PageNotReady(
                "Gemini 应用输入框里有未发送草稿，为保护草稿已中止（请先处理草稿再派发）"
                + (f"；草稿已备份到 {backup}" if backup else "")
            )
        if self._bg_enabled():
            self._bg_enter()
            try:
                handled = self._submit_bg(prompt, say)
            except BaseException:
                self._bg_exit()
                raise
            if handled:
                if keep_visible:
                    self._wait_state = ("bg",)
                else:
                    self._bg_exit()
                return
            self._bg_exit()
        self._submit_fg(prompt, say, keep_visible=keep_visible)

    def _submit_fg(self, prompt: str, say, *, keep_visible: bool = False) -> None:
        """旧通道：把窗口短暂前置 → SendInput 键入提示词 → 回车发送。

        keep_visible=True 时不立即恢复最小化/前台，留给调用方在等待结束后调用 _finish_wait()：
        Chromium 窗口一旦最小化会冻结 UIA 无障碍树刷新，轮询读到的文档文本会停在发送瞬间。
        """
        st = self.snapshot()
        if st["stop"]:
            raise PageNotReady("Gemini 应用正在生成其他回答，请稍后再派发")
        if not st["blank"] and st["composer"].strip():
            backup = ""
            with contextlib.suppress(Exception):
                backup = backup_draft(st["composer"])
            raise PageNotReady(
                "Gemini 应用输入框里有未发送草稿，为保护草稿已中止（请先处理草稿再派发）"
                + (f"；草稿已备份到 {backup}" if backup else "")
            )

        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        sent_started = False
        self._wait_state = None
        pre_len = None
        entered = False
        try:
            for attempt in range(2):
                if attempt == 1:
                    # 上一轮按回车后界面可能延迟数秒才开始生成：重试前先确认是否其实已发出
                    # 判据用「对话文本变长 / 输入框已清空」，不单看 stop 按钮：
                    # 网络失败时应用会短暂显示停止按钮随后把草稿退回输入框，单看 stop 会误判送达。
                    cur = self.snapshot()
                    if pre_len is not None and cur["doc_len"] > pre_len:
                        sent_started = True
                        break
                if not self._focus_window():
                    raise SendFailed("无法把 Gemini 应用窗口切到前台以键入提示词（可能被系统前台锁拦截）")
                say(f"键入提示词（{len(prompt)} 字符）…" if attempt == 0 else "键入校验未通过，重新键入…")
                if not self._type_prompt(prompt):
                    continue
                # 发送前确认焦点仍在应用窗口且窗口不是最小化
                if not self._foreground_is_self():
                    if not self._focus_window():
                        continue
                pre = self.snapshot()
                pre_len = pre["doc_len"]
                _tap(VK_RETURN, 0x1C)
                entered = True
                # 应用处理回车有延迟（实测可达 4 秒以上），这里给足 25 秒再判定是否发出
                probe_end = time.monotonic() + 25.0
                while time.monotonic() < probe_end:
                    cur = self.snapshot()
                    # 以「对话文本变长」（用户消息进入对话）为送达判据：
                    # UIA 在回车瞬间可能瞬时返回空输入框（blank=True），不能只凭 stop 或 blank 判定。
                    if cur["doc_len"] != pre_len:
                        sent_started = True
                        break
                    time.sleep(0.25)
                if sent_started:
                    break
                if entered:
                    # 已按下回车但未确认送达：绝不重新键入（否则可能把同一任务发两遍）→ 标记 MAYBE_SENT
                    break
        finally:
            if keep_visible and sent_started:
                self._wait_state = (prev_fg, was_iconic)
            else:
                self._restore_focus(prev_fg, was_iconic)
        if not sent_started:
            if entered:
                raise SendFailed("按下回车后未确认消息已送达（MAYBE_SENT：可能已发送成功，请先检查应用当前对话再决定是否重派）")
            raise SendFailed("按回车发送后应用没有进入生成状态（可能焦点被抢占或界面已变化）")

    def _finish_wait(self) -> None:
        """等待结束后恢复发送前保存的最小化/前台状态（与 keep_visible=True 配对）。"""
        state = getattr(self, "_wait_state", None)
        self._wait_state = None
        if not state:
            return
        if state == ("bg",):
            self._bg_exit()
        else:
            self._restore_focus(state[0], state[1])

    # ---------------------------- 模型切换（模式选择器） ---------------------------- #

    def current_model(self) -> str:
        """从「打开模式选择器，当前模式为“X”」按钮读出当前模型名。"""
        for nm, _e in self._buttons():
            m = re.search(r"当前模式为[“\"]([^”\"]+)[”\"]", nm or "")
            if m:
                return m.group(1)
        return ""

    def _mode_selector_button(self):
        for nm, e in self._buttons():
            if "模式选择器" in nm or "当前模式为" in nm:
                return nm, e
        return None, None

    def _model_radios(self) -> list[tuple[object, str]]:
        """当前弹出菜单里的模型单选（元素, 原始名字）。"""
        out = []
        try:
            for e in self._find_all(50013):  # RadioButton
                raw = (e.CurrentName or "").strip()
                if raw:
                    out.append((e, raw))
        except Exception:
            pass
        return out

    def _model_menu_expanded(self) -> bool:
        btn = self._mode_selector_button()[1]
        if btn is None:
            return False
        try:
            ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
            return int(ec.CurrentExpandCollapseState) != 0
        except Exception:
            return False

    def _open_model_menu(self, allow_mouse: bool = False) -> list[str]:
        """展开模式选择器，返回可选模型名列表。

        优先 ExpandCollapsePattern.Expand()（纯后台，不抢焦点、不动鼠标）；
        allow_mouse=True 且 Expand 没出菜单时，退回「窗口前置 + 真实点击」。
        """
        btn = self._mode_selector_button()[1]
        if btn is None:
            raise PageNotReady("当前界面找不到「模式选择器」按钮（模型选择入口）")
        if not self._model_radios():
            try:
                ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                if int(ec.CurrentExpandCollapseState) == 0:
                    ec.Expand()
            except Exception:
                pass
        for _ in range(8):
            radios = self._model_radios()
            if radios:
                return [_parse_model_from_radio(r) for _e, r in radios]
            time.sleep(0.2)
        # 最小化/被遮挡时 Chromium 会节流渲染，菜单 DOM 可能不更新：临时恢复窗口再试
        if self._is_iconic():
            try:
                _user32.ShowWindow(self.hwnd, SW_RESTORE)
                time.sleep(0.5)
                btn2 = self._mode_selector_button()[1]
                if btn2 is not None:
                    ec2 = btn2.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                    if int(ec2.CurrentExpandCollapseState) != 0:
                        ec2.Collapse()
                        time.sleep(0.2)
                    ec2.Expand()
                for _ in range(15):
                    radios = self._model_radios()
                    if radios:
                        return [_parse_model_from_radio(r) for _e, r in radios]
                    time.sleep(0.2)
            except Exception:
                pass
        if allow_mouse:
            self._focus_window()
            time.sleep(0.2)
            nm, b2 = self._mode_selector_button()
            if b2 is not None:
                self._mouse_click_element(b2)
                for _ in range(15):
                    radios = self._model_radios()
                    if radios:
                        return [_parse_model_from_radio(r) for _e, r in radios]
                    time.sleep(0.2)
        return []

    def _close_model_menu(self) -> None:
        """收起模型菜单：先用 Collapse()，若仍展开且应用在前台才按 ESC（绝不把 ESC 发到别的窗口）。"""
        try:
            btn = self._mode_selector_button()[1]
            if btn is not None:
                ec = btn.GetCurrentPattern(10005).QueryInterface(self.UIA.IUIAutomationExpandCollapsePattern)
                if int(ec.CurrentExpandCollapseState) != 0:
                    ec.Collapse()
        except Exception:
            pass
        time.sleep(0.15)
        if self._model_radios() and _user32.GetForegroundWindow() == self.hwnd:
            _tap(0x1B)
            time.sleep(0.1)

    def _read_selected_from_menu(self) -> str:
        """打开菜单读“已选中”的模型，然后收起（按钮文案可能滞后时的兜底）。"""
        try:
            options = self._open_model_menu(allow_mouse=False)
            if not options:
                return ""
            selected = ""
            for _e, raw in self._model_radios():
                if "已选中" in raw or "已选择" in raw:
                    selected = _parse_model_from_radio(raw)
                    break
            return selected
        finally:
            self._close_model_menu()

    def list_models(self) -> dict:
        """读取可选模型列表与当前模型（只读：展开读完即收起，不改选择）。"""
        cur = self.current_model()
        options: list[str] = []
        with self._temporarily_visible():
            try:
                options = self._open_model_menu(allow_mouse=False)
                for _e, raw in self._model_radios():
                    if "已选中" in raw or "已选择" in raw:
                        cur = _parse_model_from_radio(raw) or cur
                        break
            finally:
                self._close_model_menu()
        return {"current": cur, "models": options}

    def set_model(self, name: str, log=None) -> str:
        """切换当前对话的模型（模式选择器 → 单选）。返回切换后的模型名；失败抛 PageNotReady。"""
        say = log or self.log
        target = normalize_model(name)
        if not target:
            return self.current_model()
        cur = self.current_model()
        if cur and cur.lower() == target.lower():
            return cur
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        bg = self._bg_enabled()
        if bg:
            self._bg_enter()
        chosen = ""
        try:
            self._close_model_menu()
            options = self._open_model_menu(allow_mouse=True)
            if not options:
                if desktop_locked():
                    raise PageNotReady("桌面处于锁屏状态，Gemini 应用界面被挂起，无法读取模型列表；请先解锁屏幕后重试。")
                raise PageNotReady("打开模式选择器后没有读到可选的模型列表（Gemini 应用界面可能未刷新，请解锁屏幕/点开应用窗口后重试）")
            radios = self._model_radios()
            hit = None
            for el, raw in radios:
                label = _parse_model_from_radio(raw)
                if label.lower() == target.lower():
                    hit, chosen = el, label
                    break
            if hit is None:
                for el, raw in radios:
                    if target.lower() in raw.lower():
                        hit, chosen = el, _parse_model_from_radio(raw)
                        break
            if hit is None:
                avail = " / ".join(options)
                raise PageNotReady(f"模式选择器里没有模型「{name}」。可选：{avail}")

            def _is_active() -> bool:
                now = self.current_model()
                return bool(now) and now.lower() == chosen.lower()

            # 方式一：SelectionItem.Select()（后台可用，最先尝试）
            try:
                hit.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).Select()
            except Exception:
                pass
            self._guard_fg()
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not _is_active():
                time.sleep(0.3)
            if not _is_active():
                # 方式二：真实鼠标点击该单选项（需要前台）
                if self._focus_window():
                    time.sleep(0.2)
                    radios2 = self._model_radios()
                    hit2 = None
                    for el, raw in radios2:
                        if _parse_model_from_radio(raw).lower() == chosen.lower():
                            hit2 = el
                            break
                    if hit2 is None:
                        # 菜单可能被收起，重新展开
                        self._open_model_menu(allow_mouse=True)
                        for el, raw in self._model_radios():
                            if _parse_model_from_radio(raw).lower() == chosen.lower():
                                hit2 = el
                                break
                    if hit2 is not None:
                        self._mouse_click_element(hit2)
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline and not _is_active():
                        time.sleep(0.3)
            if not _is_active():
                # 按钮文案可能滞后：重新展开读“已选中”兜底
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    sel = self._read_selected_from_menu()
                    if sel and sel.lower() == chosen.lower():
                        return chosen
                    time.sleep(0.5)
                extra = "当前桌面处于锁屏状态，界面被系统挂起；" if desktop_locked() else ""
                raise PageNotReady(
                    f"模型切换未生效：目标「{chosen}」，但模式选择器仍显示「{self.current_model() or '未知'}」。"
                    f"{extra}请解锁桌面并保持 Gemini 应用窗口可见后重试。"
                )
        finally:
            self._close_model_menu()
            if bg:
                self._tuck_if_needed()
                self._bg_exit()
            else:
                self._restore_focus(prev_fg, was_iconic)
        say(f"已切换模型 → {chosen}")
        return chosen

    # ---------------------------- 任务模式 + 已连接文件夹 ---------------------------- #

    def toggle_states(self) -> dict:
        """返回 {'对话': bool, '任务': bool} 的 ToggleState（读不到的不在字典里）。"""
        out: dict = {}
        for nm, e in self._buttons():
            if nm in ("对话", "任务"):
                try:
                    tp = e.GetCurrentPattern(10015).QueryInterface(self.UIA.IUIAutomationTogglePattern)
                    out[nm] = bool(tp.CurrentToggleState)
                except Exception:
                    pass
        return out

    def is_task_mode(self) -> bool:
        """是否处于任务模式：优先看 对话/任务 分段按钮的 ToggleState（新对话会记住上次切换的模式，占位符有滞后）。"""
        ts = self.toggle_states()
        if "任务" in ts or "对话" in ts:
            if "对话" in ts and ts.get("对话") is True and ts.get("任务") is not True:
                return False
            if "任务" in ts and ts.get("任务") is True and ts.get("对话") is not True:
                return True
        comp = (self.snapshot().get("composer") or "").strip()
        return comp in ("描述任务", "接着提问")

    def _toggle_segment(self, label: str, timeout: float = 10.0) -> None:
        btn = None
        wait_btn = time.monotonic() + max(6.0, min(timeout, 12.0))
        while True:
            for nm, e in self._buttons():
                if nm == label:
                    btn = e
                    break
            if btn is not None or time.monotonic() >= wait_btn:
                break
            time.sleep(0.3)
        if btn is None:
            raise PageNotReady(f"当前界面找不到「{label}」模式切换按钮")
        try:
            btn.GetCurrentPattern(10015).QueryInterface(self.UIA.IUIAutomationTogglePattern).Toggle()
        except Exception as exc:
            raise PageNotReady(f"切换「{label}」模式失败：{exc}") from exc
        self._guard_fg()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ts = self.toggle_states()
            if label == "任务" and ts.get("任务") is True and ts.get("对话") is not True:
                return
            if label == "对话" and ts.get("对话") is True and ts.get("任务") is not True:
                return
            time.sleep(0.3)
        raise PageNotReady(f"点击「{label}」后界面没有切到{label}模式")

    def enter_task_mode(self, timeout: float = 10.0) -> None:
        """把新对话切到「任务」模式（TogglePattern.Toggle，后台可完成）。"""
        if self.is_task_mode():
            return
        self._toggle_segment("任务", timeout=timeout)

    def enter_chat_mode(self, timeout: float = 10.0) -> None:
        """确保新对话处于「对话」模式（应用会记住上次切到的模式，可能默认开成任务模式）。"""
        if not self.is_task_mode():
            return
        self._toggle_segment("对话", timeout=timeout)

    def _mouse_click_element(self, element) -> bool:
        """真实鼠标点击元素中心（给只有 Legacy 模式、点了才有反应的 folder-chip 用）。会还原光标位置。"""
        try:
            r = element.CurrentBoundingRectangle
            cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
            if cx <= 0 and cy <= 0:
                return False
            pt = wt.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetCursorPos(int(cx), int(cy))
            time.sleep(0.08)
            _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.05)
            _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.05)
            _user32.SetCursorPos(pt.x, pt.y)
            return True
        except Exception:
            return False

    def _find_folder_chip(self):
        for nm, e in self._buttons():
            cl = e.CurrentClassName or ""
            if "folder-chip" in cl:
                return nm, e
        return None, None

    def folder_attached(self, mount_path: str) -> bool:
        doc = self.snapshot()["doc"]
        if "移除附加的文件夹" not in doc:
            return False
        base = os.path.basename(os.path.normpath(mount_path)).lower()
        for nm, _e in self._buttons():
            if nm.strip().lower() == base:
                return True
        return True  # 有"移除附加的文件夹"但没有同名按钮（名称可能被截断），按已附加处理

    def _attach_folder_bg(self, mount_path: str, timeout: float = 15.0) -> bool:
        """后台附加文件夹：PostMessage 点击 folder-chip（它只在悬停/点击后弹出菜单）→ 选中同名文件夹。
        成功返回 True；菜单没弹出/点击无效返回 False（调用方回退前台方案）；找不到目标文件夹则直接抛 PageNotReady。"""
        want = os.path.normcase(os.path.normpath(mount_path))
        # 刚切到任务模式时 folder-chip 可能还没渲染进 UIA 树：轮询等待
        chip = None
        chip_deadline = time.monotonic() + 12.0
        while time.monotonic() < chip_deadline:
            _chip_name, chip = self._find_folder_chip()
            if chip is not None:
                break
            time.sleep(0.3)
        if chip is None:
            return False
        items: list = []
        for _attempt in range(2):
            if not self._bg_click_element(chip):
                return False
            popup_deadline = time.monotonic() + 4.0
            while time.monotonic() < popup_deadline:
                items = []
                for e in self._find_all(50007):  # ListItem
                    try:
                        if "folder-menu-item" in (e.CurrentClassName or ""):
                            items.append(e)
                    except Exception:
                        pass
                if items:
                    break
                time.sleep(0.25)
            if items:
                break
        if not items:
            return False
        target = None
        for e in items:
            nm = (e.CurrentName or "")
            if want in os.path.normcase(nm) or os.path.basename(want) in os.path.normcase(nm):
                target = e
                break
        if target is None:
            self._bg_press(VK_ESCAPE)  # 尽力收起弹层
            names = "、".join((e.CurrentName or "").strip() for e in items)[:200]
            raise PageNotReady(f"已连接文件夹列表里没有找到 {mount_path}（列表：{names}）。请先在 Gemini 应用任务模式里连接该文件夹。")
        selected = False
        try:
            target.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).Select()
            selected = True
        except Exception:
            selected = self._bg_click_element(target)
        self._guard_fg()
        if not selected:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.snapshot()
            if "移除附加的文件夹" in st["doc"]:
                return True
            time.sleep(0.4)
        raise PageNotReady(f"已点击列表里的 {os.path.basename(os.path.normpath(mount_path))}，但界面没有出现已附加的文件夹标记")

    def attach_folder(self, mount_path: str, timeout: float = 15.0) -> None:
        """在任务模式的新对话里附加已连接的文件夹（优先后台 PostMessage 点击；走不通再回退前台鼠标点击）。"""
        if self.folder_attached(mount_path):
            return
        want = os.path.normcase(os.path.normpath(mount_path))
        if self._bg_enabled():
            with self._temporarily_visible():
                if self._attach_folder_bg(mount_path, timeout=timeout):
                    return
                # 后台通道没走通 → 回退旧的前台鼠标点击方案
        prev_fg = int(_user32.GetForegroundWindow())
        was_iconic = self._is_iconic()
        ok = False
        try:
            if not self._focus_window():
                raise PageNotReady("无法把 Gemini 应用窗口切到前台以点击「文件夹」按钮")
            # 刚切到任务模式时 folder-chip 可能还没渲染进 UIA 树：轮询等待最多 10 秒
            chip = None
            chip_name = ""
            chip_deadline = time.monotonic() + 10.0
            while time.monotonic() < chip_deadline:
                chip_name, chip = self._find_folder_chip()
                if chip is not None:
                    break
                time.sleep(0.3)
            if chip is None:
                raise PageNotReady("任务模式下找不到「文件夹」按钮（folder-chip）")
            self._mouse_click_element(chip)
            # 等弹出文件夹选择菜单
            popup_deadline = time.monotonic() + 5.0
            items: list = []
            while time.monotonic() < popup_deadline:
                items = []
                for e in self._find_all(50007):  # ListItem
                    try:
                        if "folder-menu-item" in (e.CurrentClassName or ""):
                            items.append(e)
                    except Exception:
                        pass
                if items:
                    break
                time.sleep(0.25)
            if not items:
                raise PageNotReady("点击「文件夹」后没有弹出文件夹选择菜单")
            target = None
            for e in items:
                nm = (e.CurrentName or "")
                if want in os.path.normcase(nm) or os.path.basename(want) in os.path.normcase(nm):
                    target = e
                    break
            if target is None:
                # 关闭弹层
                _tap(0x1B)
                names = "、".join((e.CurrentName or "").strip() for e in items)[:200]
                raise PageNotReady(f"已连接文件夹列表里没有找到 {mount_path}（列表：{names}）。请先在 Gemini 应用任务模式里连接该文件夹。")
            try:
                target.GetCurrentPattern(10010).QueryInterface(self.UIA.IUIAutomationSelectionItemPattern).Select()
            except Exception:
                # 退回 Invoke / 真实点击
                if not self._invoke(target):
                    r = target.CurrentBoundingRectangle
                    try:
                        _user32.SetCursorPos(int((r.left + r.right) // 2), int((r.top + r.bottom) // 2))
                        _user32.mouse_event(0x0002, 0, 0, 0, 0)
                        _user32.mouse_event(0x0004, 0, 0, 0, 0)
                    except Exception:
                        pass
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                st = self.snapshot()
                if "移除附加的文件夹" in st["doc"]:
                    ok = True
                    break
                time.sleep(0.4)
        finally:
            self._restore_focus(prev_fg, was_iconic)
        if not ok:
            raise PageNotReady(f"已点击列表里的 {os.path.basename(os.path.normpath(mount_path))}，但界面没有出现已附加的文件夹标记")

    # ---------------------------- 会话重命名 / 中途插话 ---------------------------- #

    def _sidebar_conv_menu_buttons(self):
        out = []
        # 侧栏按钮的 x 范围按窗口宽度比例判断（DPI 缩放后是物理像素，固定 340 只在 100% 缩放下成立）
        limit = 340
        with contextlib.suppress(Exception):
            wr = wt.RECT()
            if _user32.GetWindowRect(self.hwnd, ctypes.byref(wr)) and wr.right > wr.left:
                limit = max(340, int((wr.right - wr.left) * 0.33))
        for nm, e in self._buttons():
            if not (nm.startswith("“") and nm.endswith("”的更多选项")):
                continue
            try:
                r = e.CurrentBoundingRectangle
            except Exception:
                continue
            if r.right <= 0 or r.left < 0 or r.right > limit:
                continue
            out.append((r.top, nm, e, r))
        out.sort(key=lambda x: x[0])
        return out

    def sidebar_conversations(self) -> list[str]:
        """返回侧栏会话标题列表（按界面从上到下顺序，通常顶部为最近/当前的对话）。"""
        return [nm[len("“"):-len("”的更多选项")] for _top, nm, _e, _r in self._sidebar_conv_menu_buttons()]

    def _title_stem(self) -> str:
        """当前对话标题（窗口标题形如 '<标题> - Google Gemini'，去掉后缀）。"""
        t = (self.snapshot().get("title") or "").strip()
        suf = " - Google Gemini"
        if t.endswith(suf):
            return t[: -len(suf)].strip()
        return t

    def _switch_conversation_bg(self, title: str, timeout: float = 10.0) -> bool:
        """后台点击侧栏同名对话链接，把该对话切为当前对话（不抢前台）。"""
        if self._title_stem() == title:
            return True
        link = None
        for nm, e in self._links():
            if nm == title:
                link = e
                break
        if link is None or not self._bg_click_element(link):
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.4)
            if self._title_stem() == title:
                return True
        return False

    def _rename_bg(self, title: str, old_title: str = "", timeout: float = 15.0):
        """纯后台重命名：右上角「对话操作菜单」→ 重命名 → 对话框写入新标题 → 确认。

        返回新标题；菜单/对话框没能打开时返回 None（调用方回退旧的前台鼠标方案）。
        """
        if old_title and old_title.strip():
            want = old_title.strip()
            if self._title_stem() != want:
                if not self._switch_conversation_bg(want):
                    return None
        # 1) 点开右上角「对话操作菜单。」按钮（PostMessage 点击，不抢前台）
        menu_item = None
        for _attempt in range(3):
            btn = None
            for nm, e in self._buttons():
                if "对话操作菜单" in nm:
                    btn = e
                    break
            if btn is None:
                time.sleep(0.5)
                continue
            if not self._bg_click_element(btn):
                continue
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and menu_item is None:
                time.sleep(0.25)
                for e in self._find_all(50011):  # MenuItem
                    if (e.CurrentName or "").strip() == "重命名":
                        menu_item = e
                        break
            if menu_item is not None:
                break
        if menu_item is None:
            return None
        # 2) 点「重命名」菜单项（这个菜单的 MenuItem 上 Invoke 不触发，必须后台点击）
        rename_el = None
        for _attempt in range(2):
            if not self._bg_click_element(menu_item):
                break
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and rename_el is None:
                time.sleep(0.25)
                for e in self._find_all(50004):
                    cl = e.CurrentClassName or ""
                    nm = (e.CurrentName or "").strip()
                    if "native-input" in cl or nm == "重命名此对话":
                        rename_el = e
                        break
            if rename_el is not None:
                break
        if rename_el is None:
            return None
        # 3) 写新标题（ValuePattern 异步，回读校验）
        vp = None
        try:
            vp = rename_el.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
            vp.SetValue(title)
        except Exception as exc:
            raise PageNotReady(f"写入新标题失败：{exc}") from exc
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            time.sleep(0.2)
            with contextlib.suppress(Exception):
                if (vp.CurrentValue or "").strip() == title:
                    break
        # 4) 点「重命名」确认
        confirm = None
        with contextlib.suppress(Exception):
            for e in self._find_all(50000):
                if (e.CurrentName or "").strip() == "重命名":
                    confirm = e
                    break
        if confirm is None:
            self._bg_press(VK_ESCAPE)
            raise PageNotReady("重命名对话框缺少「重命名」确认按钮")
        try:
            confirm.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
        except Exception:
            self._bg_click_element(confirm)
        self._guard_fg()
        # 5) 校验：窗口标题或侧栏出现新标题
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.3)
            if self._title_stem() == title or title in self.sidebar_conversations():
                return title
        raise PageNotReady(f"已提交重命名，但侧栏未出现标题「{title}」")

    def rename_conversation(self, new_title: str, *, old_title: str = "", timeout: float = 15.0) -> str:
        """重命名对话。old_title 指定则定位同名对话（会先切到该对话），否则取当前对话。成功返回新标题。

        默认零弹窗纯后台：对话操作菜单 → 重命名 → 对话框写入 → 确认；
        后台通道没走通时回退旧方案（前置窗口后用鼠标点侧栏“更多选项”）。
        """
        title = (new_title or "").strip()[:28]
        if not title:
            raise PageNotReady("重命名标题为空")
        if self._bg_enabled():
            with self._temporarily_visible():
                try:
                    res = self._rename_bg(title, old_title=old_title, timeout=timeout)
                except PageNotReady:
                    raise
            if res:
                return res
            with contextlib.suppress(Exception):
                self._bg_press(VK_ESCAPE)
            time.sleep(0.2)
        # ---- 旧方案（前台鼠标点击侧栏“更多选项”） ----
        with self._temporarily_visible():
            if not self._focus_window():
                raise PageNotReady("无法把 Gemini 应用窗口切到前台以重命名对话")
            convs = self._sidebar_conv_menu_buttons()
            if not convs:
                raise PageNotReady("侧栏里找不到可重命名的对话")
            target = None
            if old_title:
                want = old_title.strip()
                for _top, nm, e, _r in convs:
                    if nm[len("“"):-len("”的更多选项")] == want:
                        target = e
                        break
                if target is None:
                    raise PageNotReady(f"侧栏里找不到原标题「{old_title}」的对话")
            else:
                target = convs[0][2]
            if not self._mouse_click_element(target):
                raise PageNotReady("无法点击会话的「更多选项」")
            rename_el = None
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and rename_el is None:
                time.sleep(0.2)
                with contextlib.suppress(Exception):
                    for e in self._find_all(50011):
                        if (e.CurrentName or "").strip() == "重命名":
                            rename_el = e
                            break
            if rename_el is None:
                _tap(0x1B)
                raise PageNotReady("会话菜单里找不到「重命名」项")
            try:
                rename_el.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            except Exception:
                self._mouse_click_element(rename_el)
            edit = None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and edit is None:
                time.sleep(0.2)
                with contextlib.suppress(Exception):
                    for e in self._find_all(50004):
                        cl = e.CurrentClassName or ""
                        nm = (e.CurrentName or "").strip()
                        if "native-input" in cl or nm == "重命名此对话":
                            edit = e
                            break
            if edit is None:
                _tap(0x1B)
                raise PageNotReady("重命名对话框未出现输入框")
            try:
                edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern).SetValue(title)
            except Exception as exc:
                _tap(0x1B)
                raise PageNotReady(f"写入新标题失败：{exc}") from exc
            time.sleep(0.25)
            confirm = None
            with contextlib.suppress(Exception):
                for e in self._find_all(50000):
                    if (e.CurrentName or "").strip() == "重命名":
                        confirm = e
                        break
            if confirm is None:
                _tap(0x1B)
                raise PageNotReady("重命名对话框缺少「重命名」确认按钮")
            try:
                confirm.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
            except Exception:
                self._mouse_click_element(confirm)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(0.3)
                if title in self.sidebar_conversations():
                    return title
            raise PageNotReady(f"已提交重命名，但侧栏未出现标题「{title}」")

    def _stop_generation(self, timeout: float = 20.0) -> bool:
        """点击「停止回答」并确认「要取消生成回答吗？」弹窗，等待生成停止。"""
        btn = None
        for nm, e in self._buttons():
            if nm.startswith("停止"):
                btn = e
                break
        if btn is None:
            return not self.snapshot().get("stop")
        try:
            btn.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
        except Exception:
            if self._bg_enabled():
                self._bg_click_element(btn)
            else:
                self._mouse_click_element(btn)
        self._guard_fg()
        deadline = time.monotonic() + timeout
        confirmed_at = 0.0
        while time.monotonic() < deadline:
            # 取消生成会弹确认框（按钮：不要 / 是，取消）
            confirm = None
            with contextlib.suppress(Exception):
                for e in self._find_all(50000):
                    if (e.CurrentName or "").strip() in ("是，取消", "停止生成", "确认停止"):
                        confirm = e
                        break
            if confirm is not None:
                try:
                    confirm.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                except Exception:
                    if self._bg_enabled():
                        self._bg_click_element(confirm)
                    else:
                        self._mouse_click_element(confirm)
                confirmed_at = time.monotonic()
                time.sleep(0.5)
                continue
            time.sleep(0.35)
            try:
                if not self.snapshot().get("stop"):
                    if confirmed_at or time.monotonic() > deadline - timeout + 1.5:
                        return True
            except Exception:
                pass
        return False

    def interject(self, prompt: str, say=None) -> None:
        """运行中途插话：停止当前生成，并在同一对话里发送新指令（后台完成；结束后恢复）。"""
        log = say or self.log
        prompt = (prompt or "").strip()
        if not prompt:
            raise PageNotReady("中途插话内容为空")
        with self._temporarily_visible():
            st = self.snapshot()
            if st.get("stop"):
                log("检测到仍在生成，先停止当前回答…")
                if not self._stop_generation():
                    raise SendFailed("停止当前生成超时，无法插入新指令")
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                st = self.snapshot()
                if (not st.get("stop")) and st.get("blank"):
                    break
                time.sleep(0.25)
            else:
                raise SendFailed("等待应用进入可输入状态超时，无法插入新指令")
            # 走统一的后台发送通道（UIA SetValue + Invoke 发送；未走通时自动回退前台键入）
            self._submit(prompt, log, keep_visible=False)
            log("中途指令已发送，对话已进入生成")

    @staticmethod
    def _consume_steer_file(path: str) -> str:
        if not path:
            return ""
        p = Path(path)
        if not p.is_file():
            return ""
        try:
            txt = p.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            return ""
        if not txt:
            return ""
        with contextlib.suppress(OSError):
            p.unlink()
        return txt

    def resume_task_conversation(self, fingerprint: str, mount_path: str, *, title: str = "", timeout: float = 20.0, log=None) -> None:
        """任务模式追问：优先在上一轮任务对话里原地续聊（同一对话上下文连续，无需新开对话）。

        条件：当前（或按标题切回的）对话能校验到上一轮任务指纹、仍处于任务模式、已连接文件夹可附加。
        任一不满足抛异常（ConvLost / PageNotReady），由调用方回退「新开任务对话 + 上一轮 result.md 作为上下文」。
        """
        say = log or (lambda *_: None)
        if title:
            try:
                if self._title_stem() != title and title in self.sidebar_conversations():
                    if self._switch_conversation_bg(title, timeout=min(8.0, timeout)):
                        say(f"已切回上一轮任务对话「{title}」")
            except Exception:
                pass
        # 校验当前对话确实是上一轮任务对话（指纹出现在其提示词里，且其后有 Gemini 回答）
        self.verify_fingerprint(fingerprint, timeout=min(10.0, timeout))
        if not self.is_task_mode():
            say("上一轮任务对话当前不是任务模式，切回任务模式…")
            self.enter_task_mode()
        if not self.folder_attached(mount_path):
            say(f"上一轮任务对话里文件夹已不在附加状态，重新附加 {mount_path} …")
            self.attach_folder(mount_path, timeout=min(15.0, timeout))
        else:
            say("上一轮任务对话仍保持任务模式与文件夹附加，可原地追问")

    @staticmethod
    def _gemini_dialogs() -> set[int]:
        """当前可见的 Gemini 进程顶层对话框（#32770，例如系统「选择文件夹」/提示框）HWND 集合。"""
        out: set[int] = set()
        pids = _app_pids()
        if _user32 is None or not pids:
            return out

        def _cb(hwnd, _lp):
            try:
                if not _user32.IsWindowVisible(hwnd):
                    return True
                pid = wt.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value not in pids:
                    return True
                cls = ctypes.create_unicode_buffer(64)
                _user32.GetClassNameW(hwnd, cls, 64)
                if cls.value == "#32770":
                    out.add(int(hwnd))
            except Exception:
                pass
            return True

        _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
        return out

    def _dialog_elements(self, dlg_hwnd: int):
        """在系统文件对话框里找控件：确认按钮（AutomationId=1）、文件夹名输入框（1152）、取消按钮（2）。"""
        ok_btn = None
        folder_edit = None
        cancel_btn = None
        try:
            root = self.uia.ElementFromHandle(dlg_hwnd)
            arr = root.FindAll(self.UIA.TreeScope_Descendants, self.uia.CreateTrueCondition())
            for i in range(arr.Length):
                e = arr.GetElement(i)
                try:
                    ct = int(e.CurrentControlType)
                    aid = (e.CurrentAutomationId or "").strip()
                    nm = (e.CurrentName or "").strip()
                    if ct == 50000 and (aid == "1" or nm in ("选择文件夹", "Select Folder", "选择文件夹(&S)", "Select Folder(&S)")):
                        ok_btn = e
                    elif ct == 50000 and aid == "2":
                        cancel_btn = e
                    elif ct == 50004 and aid == "1152":
                        folder_edit = e
                except Exception:
                    pass
        except Exception:
            pass
        return ok_btn, folder_edit, cancel_btn

    def _dialog_text(self, dlg_hwnd: int) -> str:
        """读取对话框里的提示文字（用于诊断「文件夹名无效」之类的错误框）。"""
        texts: list[str] = []
        try:
            root = self.uia.ElementFromHandle(dlg_hwnd)
            arr = root.FindAll(self.UIA.TreeScope_Subtree, self.uia.CreateTrueCondition())
            for i in range(arr.Length):
                e = arr.GetElement(i)
                try:
                    nm = (e.CurrentName or "").strip()
                    if nm and int(e.CurrentControlType) in (50020, 50025, 50029, 50030):
                        texts.append(nm)
                except Exception:
                    pass
        except Exception:
            pass
        return " | ".join(list(dict.fromkeys(texts)))[:300]

    def _dismiss_message_box(self, dlg_hwnd: int) -> None:
        """点掉一个提示框（确定 / OK）。"""
        try:
            root = self.uia.ElementFromHandle(dlg_hwnd)
            arr = root.FindAll(self.UIA.TreeScope_Descendants, self.uia.CreateTrueCondition())
            for i in range(arr.Length):
                e = arr.GetElement(i)
                try:
                    nm = (e.CurrentName or "").strip()
                    if int(e.CurrentControlType) == 50000 and nm in ("确定", "OK", "确认"):
                        e.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                        return
                except Exception:
                    pass
        except Exception:
            pass

    def _cancel_dialog(self, dlg_hwnd: int) -> None:
        """尽力关闭对话框（取消按钮 → WM_CLOSE）。"""
        try:
            _ok, _edit, cancel = self._dialog_elements(dlg_hwnd)
            if cancel is not None and cancel.CurrentIsEnabled:
                cancel.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                time.sleep(0.4)
                if not _user32.IsWindow(dlg_hwnd) or not _user32.IsWindowVisible(dlg_hwnd):
                    return
        except Exception:
            pass
        with contextlib.suppress(Exception):
            _user32.PostMessageW(dlg_hwnd, 0x0010, 0, 0)  # WM_CLOSE
            time.sleep(0.3)

    def _drive_folder_dialog(self, dlg_hwnd: int, target_dir: str, *, say=None) -> None:
        """把系统「选择文件夹」对话框导航到 target_dir 并确认。

        该对话框的「文件夹:」输入框不接受完整路径（会提示「文件夹名无效」），
        因此走地址栏：Alt+D → 全选 → 输入路径 → 回车导航 → 点「选择文件夹」。
        """
        say = say or (lambda *_: None)
        path = os.path.normpath(target_dir)
        restore_foreground(dlg_hwnd)
        time.sleep(0.35)
        navigated = False
        for attempt in range(2):
            _send_inputs([_key(VK_MENU), _key(ord("D")), _key(ord("D"), 0, KEYEVENTF_KEYUP), _key(VK_MENU, 0, KEYEVENTF_KEYUP)])
            time.sleep(0.35)
            _ctrl_key(VK_A)
            time.sleep(0.1)
            _type_text(path)
            time.sleep(0.35)
            _tap(VK_RETURN)
            time.sleep(1.3)
            if not _user32.IsWindow(dlg_hwnd) or not _user32.IsWindowVisible(dlg_hwnd):
                raise PageNotReady("选择文件夹对话框在输入路径后意外关闭")
            # 弹出了错误提示框？
            for h in self._gemini_dialogs():
                if h != dlg_hwnd:
                    msg = self._dialog_text(h)
                    self._dismiss_message_box(h)
                    time.sleep(0.5)
                    raise PageNotReady(f"文件夹选择对话框拒绝了路径 {path}：{msg or '未知提示'}")
            _ok, folder_edit, _cancel = self._dialog_elements(dlg_hwnd)
            if folder_edit is None:
                continue
            try:
                vp = folder_edit.GetCurrentPattern(10002).QueryInterface(self.UIA.IUIAutomationValuePattern)
                val = (vp.CurrentValue or "").strip()
            except Exception:
                val = ""
            if os.path.normcase(os.path.basename(os.path.normpath(val or ""))) == os.path.normcase(os.path.basename(path)):
                navigated = True
                break
        if not navigated:
            raise PageNotReady(f"无法在文件夹选择对话框里导航到 {path}（地址栏输入未生效）")
        say(f"对话框已导航到 {path}，点击「选择文件夹」…")
        ok_btn, _edit, _cancel = self._dialog_elements(dlg_hwnd)
        if ok_btn is None or not ok_btn.CurrentIsEnabled:
            raise PageNotReady("文件夹选择对话框里找不到可用的「选择文件夹」按钮")
        try:
            ok_btn.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
        except Exception as exc:
            raise PageNotReady(f"点击「选择文件夹」失败：{exc}") from exc
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            time.sleep(0.3)
            if not _user32.IsWindow(dlg_hwnd) or not _user32.IsWindowVisible(dlg_hwnd):
                return
            for h in self._gemini_dialogs():
                if h != dlg_hwnd:
                    msg = self._dialog_text(h)
                    self._dismiss_message_box(h)
                    raise PageNotReady(f"选择文件夹失败：{msg or '出现未知提示框'}")
        raise PageNotReady("点击「选择文件夹」后对话框仍未关闭")

    def connect_folder_ui(self, target_dir: str, *, timeout: float = 90.0, log=None) -> None:
        """自动化「任务模式 → 文件夹 → 添加新文件夹 → 系统选择文件夹对话框」，把 target_dir 加入已连接文件夹。

        成功后 connected_folders.json 的 mounted 列表会包含该目录（后续任务/派发可直接解析挂载点）。
        失败抛 PageNotReady，调用方保留手动授权指引回退。
        """
        say = log or (lambda *_: None)
        want = os.path.normcase(os.path.normpath(os.path.realpath(target_dir)))
        existing = {os.path.normcase(os.path.normpath(os.path.realpath(m))) for m in connected_mounts()}
        if want in existing:
            return
        deadline = time.monotonic() + max(30.0, timeout)
        with self._temporarily_visible():
            # 1) 需要任务模式的对话（folder-chip 只在任务模式出现）
            chip = None
            for _ in range(10):
                _n, chip = self._find_folder_chip()
                if chip is not None:
                    break
                time.sleep(0.4)
            if chip is None:
                say("切到新对话并进入任务模式（用于打开文件夹选择器）…")
                self.new_chat(timeout=min(30.0, max(8.0, deadline - time.monotonic())))
                self.enter_task_mode()
                wait_end = min(deadline, time.monotonic() + 12.0)
                while time.monotonic() < wait_end:
                    _n, chip = self._find_folder_chip()
                    if chip is not None:
                        break
                    time.sleep(0.3)
            if chip is None:
                raise PageNotReady("任务模式下找不到「文件夹」按钮（folder-chip），无法打开文件夹选择器")
            # 2) 打开文件夹菜单 → 点「添加新文件夹」
            dialogs_before = self._gemini_dialogs()
            add_btn = None
            for attempt in range(2):
                if attempt == 0:
                    self._bg_click_element(chip)
                else:
                    if not self._focus_window():
                        break
                    self._mouse_click_element(chip)
                popup_end = time.monotonic() + 4.0
                while time.monotonic() < popup_end and add_btn is None:
                    time.sleep(0.25)
                    for nm, e in self._buttons():
                        try:
                            cl = e.CurrentClassName or ""
                        except Exception:
                            cl = ""
                        if "add-folder" in cl or nm.strip() in ("添加新文件夹", "添加文件夹", "Add new folder", "Add folder"):
                            add_btn = e
                            break
                if add_btn is not None:
                    break
            if add_btn is None:
                raise PageNotReady("文件夹菜单里找不到「添加新文件夹」入口")
            clicked = False
            try:
                add_btn.GetCurrentPattern(10000).QueryInterface(self.UIA.IUIAutomationInvokePattern).Invoke()
                clicked = True
            except Exception:
                clicked = self._bg_click_element(add_btn)
            if not clicked:
                raise PageNotReady("点击「添加新文件夹」失败")
            self._guard_fg()
            # 3) 等系统「选择文件夹」对话框出现
            dlg = 0
            wait_end = min(deadline, time.monotonic() + 10.0)
            while time.monotonic() < wait_end:
                cands = self._gemini_dialogs() - dialogs_before
                if cands:
                    # 选择真正的文件对话框（含确认按钮/AutomationId=1），跳过可能的提示框
                    for h in cands:
                        ok_btn, folder_edit, _cancel = self._dialog_elements(h)
                        if ok_btn is not None or folder_edit is not None:
                            dlg = h
                            break
                    if dlg:
                        break
                time.sleep(0.3)
            if not dlg:
                raise PageNotReady("点击「添加新文件夹」后没有检测到系统文件夹选择对话框")
            try:
                self._drive_folder_dialog(dlg, os.path.normpath(target_dir), say=say)
            except Exception:
                with contextlib.suppress(Exception):
                    self._cancel_dialog(dlg)
                raise
            # 4) 等 connected_folders.json 记录目标目录
            ok = False
            wait_end = min(deadline, time.monotonic() + 15.0)
            while time.monotonic() < wait_end:
                mounts = {os.path.normcase(os.path.normpath(os.path.realpath(m))) for m in connected_mounts()}
                if want in mounts:
                    ok = True
                    break
                time.sleep(0.4)
            if not ok:
                raise PageNotReady(f"已选择文件夹 {target_dir}，但应用没有把它加入已连接文件夹列表（可能还需在应用里确认）")
            say(f"已连接文件夹：{target_dir}")

    def setup_task_chat(self, mount_path: str) -> None:
        """新对话 → 任务模式 → 附加已连接文件夹（期间临时恢复可见，避免最小化冻结 UIA 状态）。"""
        with self._temporarily_visible():
            self.enter_task_mode()
            self.attach_folder(mount_path)

    def ask_task(self, prompt: str, result_path, *, timeout_sec: float = 900.0, poll_sec: float = 1.0, on_sent=None, log=None, steer_file: str = "") -> dict:
        """任务模式：发送提示词后等待 Gemini 自己把成果写进 result.md（末行 DONE）。

        自愈相关：
          · 等待期间阻止系统休眠（keep_awake）；
          · 应用被关闭/崩溃（主窗口消失）→ 立即抛 PageNotReady，不再空等；
          · 对话提前停顿（不在生成且长时间无任何进展）→ 抛 TaskStalled（退出码 16，可续跑）；
          · 停在「需要注意」（等待人工确认）超阈值 → 抛 NeedsAttention（退出码 17）。
        """
        from pathlib import Path
        import gd_heal

        say = log or self.log
        say(f"任务模式发送任务书指令（{len(prompt)} 字符）…")
        # 后台模式下发送后继续保持窗口“贴底显示”（不抢前台），UIA 才能持续刷新进度与支持中途插话
        bg = self._bg_enabled()
        self._submit(prompt, say, keep_visible=bg)
        try:
            if on_sent is not None:
                try:
                    on_sent(self.snapshot())
                except Exception:
                    pass
            say("指令已送达，等待 Gemini 在已连接文件夹里写出 result.md…")

            rp = Path(result_path)
            sent_at = time.monotonic()
            deadline = sent_at + timeout_sec
            stall_sec = gd_heal.task_idle_stall_sec()
            att_sec = gd_heal.needs_attention_fail_sec()
            last_progress = sent_at
            last_report = 0.0
            last_doc_len = -1
            last_size = -1
            max_bytes = 0
            att_since = 0.0
            last_att_check = 0.0
            missing_since = 0.0
            with gd_heal.keep_awake(log=say):
                while time.monotonic() < deadline:
                    now = time.monotonic()
                    if not self._app_alive():
                        if not missing_since:
                            missing_since = now
                        elif now - missing_since >= 1.5:
                            raise PageNotReady("Gemini 应用已关闭或崩溃（主窗口消失），已中止等待；不会强行重新拉起应用。")
                    else:
                        missing_since = 0.0
                    steer = self._consume_steer_file(steer_file)
                    if steer:
                        say("检测到中途插话文件，停止当前生成并发送新指令…")
                        self.interject(steer, say)
                        say("中途指令已发出，继续等待 result.md…")
                        last_report = 0.0
                        last_progress = time.monotonic()
                        att_since = 0.0
                    # 文件为准（与原版契约一致）
                    raw = ""
                    if rp.is_file():
                        try:
                            raw = rp.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            raw = ""
                        size = len(raw.encode("utf-8", errors="replace"))
                        if size > max_bytes:
                            max_bytes = size
                        if size != last_size:
                            last_size = size
                            last_progress = now
                        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                        if lines and lines[-1].strip("`*_ \t\r") == "DONE":
                            say(f"result.md 已完成（{len(lines)} 行，{size} 字节）")
                            return {"text": raw.strip() + "\n", "conv_id": "", "title": self.snapshot()["title"], "ui": "native-task", "already_written": True}
                    else:
                        last_size = -1
                    try:
                        st = self.snapshot()
                    except Exception:
                        st = None
                    if st is not None:
                        if st["doc_len"] != last_doc_len:
                            last_doc_len = st["doc_len"]
                            last_progress = now
                        stop_now = bool(st["stop"])
                    else:
                        stop_now = True
                    # 「需要注意」(等待人工确认) 检测：每 2 秒扫一次，持续超阈值即交回（退出码 17）
                    if now - last_att_check >= 2.0:
                        last_att_check = now
                        if self._detect_needs_attention():
                            if not att_since:
                                att_since = now
                                say("检测到对话停在「需要注意」（等待人工确认），持续观察中…")
                        else:
                            att_since = 0.0
                    if att_since and (now - att_since) >= att_sec:
                        raise NeedsAttention(
                            f"对话停在「需要注意」（等待人工确认）已超过 {att_sec:.0f}s，自动交回；请检查 Gemini 应用里是否有未确认的卡片（result.md 已写 {max_bytes} 字节）。"
                        )
                    # 提前停顿：不在生成状态且长时间无任何进展（界面与 result.md 都不动）→ 退出码 16
                    if (not stop_now) and (not att_since) and (now - last_progress) >= stall_sec:
                        raise TaskStalled(
                            f"对话提前停顿：已 {stall_sec:.0f}s 无任何进展且 result.md 未出现 DONE（已写 {max_bytes} 字节）。可先读 result.md，再重新派发续跑（同任务目录保留）。"
                        )
                    if now - last_report >= 10.0:
                        last_report = now
                        if st is not None:
                            doc_len = st["doc_len"]
                            tail = st["doc"].replace("\n", " ")[-90:]
                        else:
                            doc_len, tail = last_doc_len, ""
                        say(f"  任务进行中… 已跑 {fmt_elapsed(now - sent_at)} · result.md {max_bytes} 字节 · 界面：{tail}")
                    time.sleep(poll_sec)

                # 超时：保留 Gemini 已写的部分 result.md（不覆盖）
                raise ReplyTimeout(f"等待 Gemini 任务写出 result.md 超时（{timeout_sec:.0f}s，已写 {max_bytes} 字节）", partial="")
        finally:
            if bg:
                self._finish_wait()

    def ask(self, prompt: str, *, timeout_sec: float = 900.0, stable_sec: float = 2.0, poll_sec: float = 0.8, on_sent=None, log=None, marker: str = "", steer_file: str = "") -> dict:
        import gd_heal

        say = log or self.log
        self._submit(prompt, say, keep_visible=True)
        try:
            if on_sent is not None:
                try:
                    on_sent(self.snapshot())
                except Exception:
                    pass
            say("已发送，等待回答生成…")

            sent_at = time.monotonic()
            deadline = sent_at + timeout_sec
            last_sig = ""
            last_change = time.monotonic()
            max_len = 0
            missing_since = 0.0
            with gd_heal.keep_awake(log=say):
                while time.monotonic() < deadline:
                    if not self._app_alive():
                        if not missing_since:
                            missing_since = time.monotonic()
                        elif time.monotonic() - missing_since >= 1.5:
                            raise PageNotReady("Gemini 应用已关闭或崩溃（主窗口消失），已中止等待；不会强行重新拉起应用。")
                    else:
                        missing_since = 0.0
                    steer = self._consume_steer_file(steer_file)
                    if steer:
                        say("检测到中途插话文件，停止当前生成并发送新指令…")
                        self.interject(steer, say)
                        say("中途指令已发出，继续等待回答…")
                        last_sig = ""
                        last_change = time.monotonic()
                        continue
                    cur = self.snapshot()
                    if cur["stop"]:
                        sig = f"{cur['doc_len']}:stop"
                        if sig != last_sig:
                            last_sig = sig
                            last_change = time.monotonic()
                        if cur["doc_len"] > max_len:
                            max_len = cur["doc_len"]
                            say(f"  生成中… 页面文本 {max_len} 字符")
                        time.sleep(poll_sec)
                        continue
                    sig = f"{cur['doc_len']}"
                    if sig != last_sig:
                        last_sig = sig
                        last_change = time.monotonic()
                        if cur["doc_len"] > max_len:
                            max_len = cur["doc_len"]
                        time.sleep(poll_sec)
                        continue
                    elapsed = time.monotonic() - sent_at
                    if elapsed >= 2.2 and (time.monotonic() - last_change) >= stable_sec:
                        has_ans, answer = _reply_after_marker(cur["doc"], marker)
                        if has_ans and answer:
                            return {"text": answer.strip() + "\n", "conv_id": "", "title": cur["title"], "ui": "native"}
                        # 可能刚发出/还在收尾，继续等
                    time.sleep(poll_sec)

                try:
                    _ok, partial = _reply_after_marker(self.snapshot()["doc"], marker)
                except Exception:
                    partial = ""
                raise ReplyTimeout(f"等待 Gemini 应用回答超时（{timeout_sec:.0f}s），已有 {len(partial)} 字符输出", partial=partial)
        finally:
            self._finish_wait()


def fmt_elapsed(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.0f}秒"
    return f"{sec // 60:.0f}分{sec % 60:.0f}秒"
